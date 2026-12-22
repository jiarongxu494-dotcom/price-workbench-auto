"""Local-only automation state and revision-safe price ingestion."""
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from storage import Conflict
from evidence import snapshot_image_path
from sales import normalize_sales, merge_sales, business_today, SITE_INFO
from price_watch import PriceWatch, inspect as inspect_offer
from shared_monitor import (norm_store, expected_store, store_matches, parse_instant, frontend_error,
                            transient_error, scene_for, scene_slots, due_slot, beijing_schedule_times)
from business_dates import erp_instant, site_day, day_range, grouped_days, erp_query_ranges

BEIJING = timezone(timedelta(hours=8))
PRICE_TIMES = ("02:00", "08:00", "20:00")
SALES_TIMES = ("09:00", "20:00")
SITES = {"US": {"domain": "www.amazon.com", "timezone": "America/Los_Angeles", "currency": "USD"}}
ASIN = re.compile(r"^[A-Z0-9]{10}$")


def now():
    return datetime.now(timezone.utc)


def stamp():
    return now().isoformat()


def schedule_times(value):
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= 8 or any(
            not isinstance(t, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in value):
        raise ValueError("每种采集请设置1至8个时间，格式为时:分（00:00–23:59）。")
    return sorted(set(value))


def money(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(re.sub(r"[,$\s]", "", str(value)))
        return round(result, 2) if 0 < result < 10000000 else None
    except (ValueError, TypeError):
        return None


def actual(row):
    return "计划" not in str(row.get("note", "")) and row.get("status") != "plan"


def capture_order(row):
    try:
        value = datetime.fromisoformat(str(row.get('sourceTime') or row['date']).replace('Z', '+00:00'))
        return (value if value.tzinfo else value.replace(tzinfo=BEIJING)).timestamp()
    except (ValueError, TypeError, KeyError):
        return 0


def rows_of(project):
    state = project["state"]
    return [{**r, **state.get("patches", {}).get(r["id"], {})}
            for r in state.get("baseRows", []) + state.get("added", [])
            if not state.get("patches", {}).get(r["id"], {}).get("_deleted")]


def split_ranges(end):
    finish = date.fromisoformat(end)
    first = finish - timedelta(days=89)
    return [((first + timedelta(days=i * 30)).isoformat(),
             (first + timedelta(days=i * 30 + 29)).isoformat()) for i in range(3)]


def default_downloads(settings=None):
    settings = settings or {}
    profile = settings.get('browserProfile')
    if profile:
        directory = Path(profile)
    else:
        local = Path(os.environ.get('LOCALAPPDATA', str(Path.home())))
        directory = local / ('Google/Chrome/User Data' if settings.get('browser') == 'chrome' else 'Microsoft/Edge/User Data')
    for preferences in (directory / 'Preferences', directory / 'Default/Preferences'):
        try:
            download = json.loads(preferences.read_text(encoding='utf-8')).get('download', {}).get('default_directory')
            if download and Path(os.path.expandvars(download)).is_absolute():
                return Path(os.path.expandvars(download))
        except (OSError, ValueError, TypeError):
            pass
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                return Path(os.path.expandvars(winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")[0])).resolve()
        except OSError:
            pass
    return Path.home() / "Downloads"


def parse_reports(files, asin, site, ranges, business_days=None):
    """Read the real ERP schema, including exports with incorrect sheet dimensions."""
    from openpyxl import load_workbook
    captures, missing, issues = [], [], []
    aliases = {"asin": ["asin", "子asin"], "time": ["抓取时间", "采集时间"],
               "price": ["实际成交价", "成交价"], "list": ["实际挂价", "挂价"],
               "eventPrice": ["实际活动价", "活动价"], "type": ["活动类型", "价格类型"],
               "store": ["店铺", "店铺名称"], "site": ["站点"], "name": ["型号", "产品名称"],
               "offerPrice": ["推荐报价", "前台推荐报价"], "listPrice": ["list price", "listprice", "划线价"]}
    for index, filename in enumerate(files):
        if not filename:
            missing.append(ranges[index])
            continue
        workbook = load_workbook(filename, read_only=True, data_only=True)
        count = 0
        try:
            sheet = workbook.active
            sheet.reset_dimensions()
            source = iter(sheet.values)
            mapping = None
            for line in range(1, 11):
                values = next(source, None)
                if values is None:
                    break
                normalized = [str(v or "").strip().lower() for v in values]
                candidate = {key: next((normalized.index(a) for a in names if a in normalized), -1)
                             for key, names in aliases.items()}
                if candidate["asin"] >= 0 and candidate["time"] >= 0 and candidate["price"] >= 0:
                    mapping = candidate
                    break
            if mapping is None:
                raise ValueError("中台导出表未找到 ASIN、抓取时间和实际成交价列，请检查报表类型。")
            for offset, cells in enumerate(source, line + 1):
                def get(key):
                    pos = mapping[key]
                    return cells[pos] if 0 <= pos < len(cells) else None
                row_asin = str(get("asin") or "").strip().upper()
                if row_asin != asin:
                    continue
                row_site = str(get("site") or site).strip().upper()
                if row_site != site:
                    issues.append(f"第{offset}行站点{row_site}不匹配，已跳过")
                    continue
                value = get("time")
                try:
                    capture_time = erp_instant(value)
                except (ValueError, TypeError):
                    issues.append(f"第{offset}行抓取时间无效，已跳过")
                    continue
                query_day = capture_time.astimezone(BEIJING).date().isoformat()
                day = site_day(capture_time, site)
                if not ranges[index][0] <= query_day <= ranges[index][1] or business_days is not None and day not in business_days:
                    continue
                price = money(get("price"))
                if price is None:
                    issues.append(f"{day} 无有效成交价，未补零")
                    continue
                event = str(get("type") or "平销").strip()
                captures.append({"asin": asin, "date": day, "price": price, "list": money(get("list")),
                                 "type": event, "event": "" if event == "平销" else event,
                                 "eventPrice": money(get("eventPrice")), "store": str(get("store") or "").strip(),
                                 "offerPrice": money(get("offerPrice")), "listPrice": money(get("listPrice")),
                                 "sourceTime": capture_time.isoformat(timespec="seconds"),
                                 "sourceTimezone": "Asia/Shanghai", "sourceTimeRaw": str(value), "businessDate": day,
                                 "businessTimezone": SITE_INFO[site][0], "site": site,
                                 "name": str(get("name") or asin).strip(), "source": "中台导出", "note": ""})
                count += 1
        finally:
            workbook.close()
        if not count:
            missing.append(ranges[index])
    by_time = {}
    for capture in captures:
        key = (capture["asin"], capture_order(capture))
        if key in by_time and by_time[key]["price"] != capture["price"]:
            raise ValueError("同一抓取时间出现不同价格，请手动上传原始表核对。")
        by_time[key] = capture
    if business_days is not None:
        missing = grouped_days(set(business_days)-{r['date'] for r in by_time.values()})
    return sorted(by_time.values(), key=capture_order), missing, issues


def build_preview(project, captures):
    existing = rows_of(project)
    latest = {}
    for row in captures:
        key = row["asin"] + "|" + row["date"]
        if key not in latest or capture_order(row) > capture_order(latest[key]):
            latest[key] = row
    preview = []
    for key, incoming in sorted(latest.items()):
        matches = [r for r in existing if r.get("asin") == incoming["asin"] and r["date"] == incoming["date"]
                   and r.get('site', incoming.get('site', 'US')) == incoming.get('site', 'US')]
        current = max(matches, key=lambda r: (actual(r), capture_order(r)), default=None)
        conflict = bool(current and actual(current) and any(
            current.get(k) != incoming.get(k) for k in ("price", "list", "type")))
        preview.append({"key": key, "incoming": incoming, "current": current, "conflict": conflict,
                        "defaultChoice": "current" if conflict else "incoming",
                        "preserveType": bool(current and actual(current) and current.get("type") not in ("", "平销", "7DD", None)
                                             and incoming.get("type") in ("平销", "7DD"))})
    return preview


def merge_prices(project, prices, capture=False):
    result = copy.deepcopy(project)
    state = result["state"]
    state.setdefault("patches", {})
    state.setdefault("added", [])
    state.setdefault("products", {})
    state.setdefault("productSettings", {})
    state["sample"] = False
    for price in prices:
        asin, day = price["asin"], price["date"]
        matches = [r for r in rows_of(result) if r.get("asin") == asin and r["date"] == day
                   and r.get('site', price.get('site', 'US')) == price.get('site', 'US')]
        before = max(matches, key=lambda r: (actual(r), r.get("sourceTime", "")), default=None)
        incoming = {k: v for k, v in price.items() if k not in ("name", "id")}
        incoming.update(note="", month=day[:7])
        if before and capture:
            if capture_order(before) > capture_order(incoming):
                continue
            if before.get("type") not in (None, "", "平销", "7DD") and incoming.get("type") in ("平销", "7DD", "待确认"):
                incoming["type"] = before["type"]
                incoming["event"] = before.get("event", before["type"])
                incoming["activityNeedsReview"] = True
            # Keep an explicit major-event tag when the storefront confirms its
            # matching base activity; don't relabel a new LD as an old BD.
            previous_type = str(before.get("type") or "")
            detected_type = str(incoming.get("type") or "")
            if re.search(r"黑五|会员日|秋促", previous_type) and detected_type in ("BD", "LD", "PED") and previous_type.upper().endswith(detected_type):
                incoming["type"] = previous_type
                incoming["event"] = previous_type
            planned = before if not actual(before) else before.get('plannedBefore')
            if planned:
                incoming["plannedBefore"] = planned
                incoming["planMismatch"] = money(planned.get("price")) != money(incoming.get("price"))
        if before:
            if not incoming.get("store"):
                incoming["store"] = before.get("store", "")
            state["patches"].setdefault(before["id"], {}).update(incoming)
            for duplicate in matches:
                if duplicate["id"] != before["id"]:
                    state["patches"].setdefault(duplicate["id"], {})["_deleted"] = True
        else:
            state["added"].append({**incoming, "id": "auto-" + uuid.uuid4().hex})
        product = state["products"].setdefault(asin, {"asin": asin, "name": price.get("name") or asin,
                                                      "site": "US", "currency": "USD", "timezone": SITES["US"]["timezone"], "archived": False})
        if incoming.get("store") and not product.get('store'):
            product["store"] = incoming["store"]
        state["productSettings"].setdefault(asin, {"listPrice": None, "overrides": {}, "labels": {}, "formulas": {}})
        state["removedAsins"] = [a for a in state.get("removedAsins", []) if a != asin]
    return result


class Automation:
    def __init__(self, database, root):
        self.db, self.root = database, Path(root).resolve()
        self.directory = database.directory
        self.jobs_dir = self.directory / "jobs"
        self.jobs_dir.mkdir(exist_ok=True)
        self.worker_lock = threading.Lock()
        with self.db.connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS auto_config(id TEXT PRIMARY KEY,payload TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS auto_tasks(id TEXT PRIMARY KEY,payload TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS auto_jobs(id TEXT PRIMARY KEY,payload TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS auto_snapshots(id TEXT PRIMARY KEY,asin TEXT,day TEXT,time TEXT,payload TEXT NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS auto_snapshots_asin_time ON auto_snapshots(asin,time DESC)")
            conn.execute("CREATE TABLE IF NOT EXISTS auto_sales_snapshots(id TEXT PRIMARY KEY,asin TEXT,site TEXT,store TEXT,day TEXT,time TEXT,payload TEXT NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS auto_sales_day ON auto_sales_snapshots(asin,site,day,time DESC)")
            conn.execute("CREATE TABLE IF NOT EXISTS auto_slots(id TEXT PRIMARY KEY,time TEXT NOT NULL)")
        for job in self.list_json("auto_jobs"):
            if job["status"] in ("queued", "running"):
                self.update_job(job["id"], status="failed", stage="上次执行被中断，请重试", finishedAt=stamp())
            elif job.get('kind')=='import' and job['status']=='preview' and job.get('dateRuleVersion')!='site-beijing-v1':
                self.update_job(job['id'],status='outdated',stage='日期已改为站点日期，请重新导入生成预览')
        settings = self.config()
        if settings.get('scheduleVersion') != 2:
            settings.update(scheduleVersion=2, priceEffectiveAt=stamp(), salesEffectiveAt=stamp())
            self.put('auto_config', 'settings', settings)
        self.watch = PriceWatch(self)
        self.migrate_task_stores()
        self.write_schedule_times(settings)

    def list_json(self, table):
        assert table in ("auto_tasks", "auto_jobs")
        with self.db.connect() as conn:
            return [json.loads(r[0]) for r in conn.execute(f"SELECT payload FROM {table}")]

    def put(self, table, key, value):
        assert table in ("auto_tasks", "auto_jobs", "auto_config")
        with self.db.lock, self.db.connect() as conn:
            conn.execute(f"INSERT INTO {table} VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload", (key, json.dumps(value, ensure_ascii=False)))

    def config(self):
        with self.db.connect() as conn:
            row = conn.execute("SELECT payload FROM auto_config WHERE id='settings'").fetchone()
        traffic_profile = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'TOPDON-TrafficSync' / 'EdgeProfile'
        defaults = {"downloadDir": "", "browser": "msedge", "loginUrl": "https://erp.topdon.com.cn/erp/#/wel/index",
                    "browserProfile": str(traffic_profile) if traffic_profile.is_dir() else "", "browserExecutable": "",
                    "priceTimes": list(PRICE_TIMES), "salesTimes": list(SALES_TIMES)}
        return {**defaults, **(json.loads(row[0]) if row else {})}

    def write_schedule_times(self, settings):
        payload = {key: schedule_times(settings[key]) for key in ('priceTimes', 'salesTimes')}
        payload['watchTimes'] = []  # replaced by the combined adaptive price task
        payload['adaptiveTimes'] = beijing_schedule_times()
        payload['times'] = sorted(set(payload['priceTimes'] + payload['salesTimes'] + payload['adaptiveTimes']))
        payload['adaptiveVersion'] = 1
        target = self.directory / 'schedule-times.json'
        temporary = target.with_suffix('.tmp')
        temporary.write_text(json.dumps(payload), encoding='utf-8')
        temporary.replace(target)

    def register_schedule(self):
        result = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                                 str(self.root / 'register_schedule.ps1'), '-Root', str(self.root),
                                 '-DataDir', str(self.directory)], capture_output=True, text=True, timeout=45,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            raise ValueError('Windows定时任务更新失败：' + (result.stderr or result.stdout)[-400:])

    def save_schedule(self, previous, settings):
        changed = False
        for source in ('price', 'sales'):
            key = source + 'Times'
            settings[key] = schedule_times(settings[key])
            if settings[key] != previous[key]:
                settings[source + 'EffectiveAt'] = stamp()
                changed = True
        if changed:
            self.write_schedule_times(settings)
            try:
                schedule_file = self.directory / 'schedule-status.json'
                installed = json.loads(schedule_file.read_text(encoding='utf-8-sig')).get('installed') if schedule_file.exists() else False
                if installed:
                    self.register_schedule()
            except Exception:
                self.write_schedule_times(previous)
                raise
        self.put('auto_config', 'settings', settings)

    def get_job(self, job_id):
        if not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{32}", job_id):
            raise ValueError("任务记录不存在。")
        with self.db.connect() as conn:
            row = conn.execute("SELECT payload FROM auto_jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise ValueError("任务记录不存在。")
        return json.loads(row[0])

    def update_job(self, job_id, **changes):
        with self.db.lock:
            job = self.get_job(job_id)
            job.update(changes)
            self.put("auto_jobs", job_id, job)
        return job

    def task(self, task_id):
        result = next((t for t in self.list_json("auto_tasks") if t["id"] == task_id and not t.get("deleted")), None)
        if not result:
            raise ValueError("抓取任务不存在或已删除。")
        return result

    def task_for_target(self, target):
        """Resolve a task by the selected store/ASIN/site identity."""
        asin = str(target.get('asin') or '').strip().upper()
        site = str(target.get('site') or 'US').strip().upper()
        store = norm_store(target.get('store'))
        return next((t for t in self.list_json('auto_tasks')
                     if not t.get('deleted') and str(t.get('asin') or '').upper() == asin
                     and str(t.get('site') or 'US').upper() == site
                     and norm_store(t.get('store')) == store), None)

    def validate_target(self, data):
        asin = str(data.get("asin", "")).strip().upper()
        site = str(data.get("site", "US")).upper()
        if not ASIN.fullmatch(asin):
            raise ValueError("请输入10位 ASIN。")
        if site not in SITES:
            raise ValueError("自动抓取首版仅启用美国站。其他站点请手动导入。")
        postal = str(data.get("postalCode", "10001")).strip()
        if not re.fullmatch(r"\d{5}", postal):
            raise ValueError("请输入5位美国收货邮编。")
        target = {"asin": asin, "site": site, "postalCode": postal,
                  "store": ' '.join(str(data.get('store') or '').split())[:160]}
        # A row-level sales repair may request one historical marketplace day.
        # Keep the normal daily sync unchanged when this field is absent.
        requested = str(data.get('requestedDate') or data.get('date') or '').strip()
        if requested:
            try:
                requested = date.fromisoformat(requested).isoformat()
            except ValueError:
                raise ValueError('销量补录日期格式无效。')
            if requested > business_today(site):
                raise ValueError('不能补录未来日期的销量。')
            target['requestedDate'] = requested
        return target

    def migrate_task_stores(self):
        """Fill a legacy task's store in place; preserve ID and pause state."""
        state = (self.db.load().get('project') or {}).get('state', {})
        for task in self.list_json('auto_tasks'):
            if task.get('store') or task.get('deleted'):
                continue
            store = expected_store(state, {**task, 'date': business_today(task.get('site', 'US'))})
            if store:
                self.put('auto_tasks', task['id'], {**task, 'store': store})

    def save_task(self, data):
        target = self.validate_target(data)
        task_id = data.get("id")
        previous = self.task(task_id) if task_id else {}
        if not target['store']:
            state = (self.db.load().get('project') or {}).get('state', {})
            target['store'] = previous.get('store') or expected_store(state, target, business_today(target['site']))
        if any(t.get('id') != previous.get('id') and t["asin"] == target["asin"] and t["site"] == target["site"]
                                and norm_store(t.get('store')) == norm_store(target['store'])
                                and not t.get("deleted") for t in self.list_json("auto_tasks")):
            raise ValueError("此店铺与 ASIN 已有抓取任务，请编辑现有任务。")
        task_id = task_id or uuid.uuid4().hex
        task = {**previous, **target, "id": task_id, "enabled": bool(data.get("enabled", True)),
                "createdAt": previous.get("createdAt", stamp()), "updatedAt": stamp(),
                "startDate": previous.get("startDate", business_today(target['site']))}
        task['salesEnabled'] = bool(data.get('salesEnabled', previous.get('salesEnabled', False)))
        if previous and any(previous.get(k)!=target[k] for k in ('asin','site','store')):
            for key in ('salesInitialImported','storeId','sourceStore','salesLastStatus','salesLastRunAt','salesLastMessage'):task.pop(key,None)
            task['salesEnabled']=False
        self.put("auto_tasks", task_id, task)
        return task

    def ensure_daily_task(self, target):
        """Idempotent activation after a confirmed history import."""
        with self.db.lock:
            previous = next((t for t in self.list_json("auto_tasks")
                             if not t.get("deleted") and t["asin"] == target["asin"] and t["site"] == target["site"]
                             and norm_store(t.get('store')) == norm_store(target.get('store') or expected_store(
                                 (self.db.load().get('project') or {}).get('state', {}), target, business_today(target['site'])))), {})
            return self.save_task({**target, **({"id": previous["id"]} if previous else {}),
                                   "enabled": True, "salesEnabled": True})

    def import_target(self, data):
        target = self.validate_target(data)
        if "dates" not in data:
            return target
        days = data["dates"]
        if not isinstance(days, list) or not 1 <= len(days) <= 90:
            raise ValueError("每次补录请选择1至90个日期。")
        try:
            days = sorted({date.fromisoformat(day).isoformat() for day in days})
        except (ValueError, TypeError):
            raise ValueError("补录日期格式无效。")
        if days[-1] > business_today(target['site']):
            raise ValueError("未来日期不能从中台补录实际价格。")
        target["dates"] = days
        return target

    def import_ranges(self, target):
        return erp_query_ranges(self.import_days(target), target['site'], now().astimezone(BEIJING).date().isoformat())

    def import_days(self, target):
        last = business_today(target['site'])
        return target.get('dates') or day_range((date.fromisoformat(last)-timedelta(days=89)).isoformat(), last)

    def snapshots(self, asin, day):
        with self.db.connect() as conn:
            rows = [(r[0], json.loads(r[1])) for r in conn.execute("SELECT id,payload FROM auto_snapshots WHERE asin=? AND day=? ORDER BY time DESC", (asin, day))]
            jobs = {r[0]: json.loads(r[1]) for r in conn.execute('SELECT id,payload FROM auto_jobs')}
            sales = [(r[0], json.loads(r[1])) for r in conn.execute("SELECT id,payload FROM auto_sales_snapshots WHERE asin=? AND day=? ORDER BY time DESC", (asin, day))]
        result = []
        for identity, row in rows:
            job = jobs.get(row.get('captureId') or row.get('snapshotJobId'), {})
            # Execution is when this attempt ran; sourceTime can be an older
            # ERP observation. Do not turn that old price into a new capture.
            executed = row.get('executedAt') or row.get('capturedAt') or row.get('fallbackAt') or job.get('finishedAt') or job.get('createdAt')
            result.append({**row, 'executedAt': executed, 'originalPriceTime': row.get('sourceTime'),
                           'snapshotId': identity, 'hasImage': bool(snapshot_image_path(self, identity))})
        sales_result = [{**row, 'snapshotId': identity, 'executedAt': row.get('executedAt') or row.get('sourceTime'), 'kind': 'sales'} for identity,row in sales]
        return {'priceItems': sorted(result, key=lambda r: parse_instant(r.get('executedAt') or r.get('sourceTime')) or datetime.min.replace(tzinfo=timezone.utc), reverse=True),
                'salesItems': sorted(sales_result, key=lambda r: parse_instant(r.get('executedAt') or r.get('sourceTime')) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)}

    def reference_evidence(self, data):
        asin = str(data.get('asin') or '').strip().upper()
        site = str(data.get('site') or 'US').upper()
        if asin and not ASIN.fullmatch(asin):
            raise ValueError('ASIN格式无效。')
        start, end = str(data.get('start') or ''), str(data.get('end') or '')
        if start: date.fromisoformat(start)
        if end: date.fromisoformat(end)
        fields = ('sourceTime','businessDate','date','source','captureStatus','price','offerPrice','list','listPrice',
                  'type','detectedActivities','listPriceDisplay','error','errorDetail','referenceFresh',
                  'sellerObservation','activityEvidence','activityWarnings','needsReview','activityNeedsReview',
                  'planMismatch','plannedBefore','captureId','snapshotJobId','store','managementStore','coupon','code')
        with self.db.connect() as conn:
            query = 'SELECT id,payload FROM auto_snapshots' + (' WHERE asin=?' if asin else '') + ' ORDER BY time'
            raw = [(r[0], json.loads(r[1])) for r in conn.execute(query, (asin,) if asin else ())]
        filtered = [(identity, row) for identity, row in raw
                    if (not asin or row.get('asin') == asin) and row.get('site', 'US') == site
                    and (not start or str(row.get('businessDate') or row.get('date') or '') >= start)
                    and (not end or str(row.get('businessDate') or row.get('date') or '') <= end)]
        return {'version': self.evidence_version(), 'observations': [{**{k: row.get(k) for k in fields}, 'snapshotId':identity} for identity, row in filtered]}

    def evidence_version(self):
        with self.db.connect() as conn:
            value = conn.execute('SELECT COUNT(*),MAX(rowid),MAX(time) FROM auto_snapshots').fetchone()
        return hashlib.sha256(json.dumps(list(value)).encode()).hexdigest()[:20]

    def latest_front(self, asin, site='US'):
        with self.db.connect() as conn:
            row = conn.execute("SELECT payload FROM auto_snapshots WHERE asin=? AND COALESCE(json_extract(payload,'$.site'),'US')=? AND json_extract(payload,'$.captureStatus')='success' AND json_extract(payload,'$.source')='Amazon前台' ORDER BY time DESC LIMIT 1", (asin,site)).fetchone()
        return json.loads(row[0]) if row else None

    def current_price_context(self, target, instant=None):
        instant = instant or now()
        site, asin = target.get('site', 'US'), target['asin']
        day = instant.astimezone(ZoneInfo(SITES[site]['timezone'])).date().isoformat()
        project = self.db.load().get('project') or {'state': {}}
        state = project['state']
        matches = [r for r in rows_of(project) if r.get('asin') == asin and r.get('date') == day
                   and r.get('site', site) == site]
        row = max(matches, key=capture_order, default={})
        plan = row.get('plannedBefore') if row and actual(row) else row
        label = str((plan or {}).get('type') or '').upper()
        planned_overlay = bool(re.search(r'COUPON|CODE', label))
        reference = '刷参考价' in label
        latest = self.latest_front(asin, site)
        activities = (latest or {}).get('detectedActivities') or []
        # Failure/ERP fallback does not prove an actual overlay ended.
        if not latest and row and actual(row) and row.get('source') == 'Amazon前台':
            activities = row.get('detectedActivities') or re.findall(r'COUPON|CODE', str(row.get('type','')).upper())
        ref = state.get('productSettings', {}).get(asin, {}).get('listPrice')
        if ref is None and state.get('activeAsin') == asin: ref = state.get('listPrice')
        offer = money((latest or {}).get('offerPrice'))
        if (latest or {}).get('businessDate', (latest or {}).get('date')) == day and offer and money(ref) == offer:
            reference = True
        scene = scene_for(reference, planned_overlay, activities)
        manage = expected_store(state, {**target, **row, 'asin': asin, 'site': site, 'date': day}, day)
        return {'scene': scene, 'day': day, 'plan': plan or None, 'row': row,
                'store': manage, 'slots': list(scene_slots(scene) or self.config()['priceTimes']),
                'timezone': SITES[site]['timezone'] if scene != 'normal' else 'Asia/Shanghai',
                'reference': ref}

    def link_store(self, data):
        target = self.validate_target(data)
        if not target['store']:
            raise ValueError('请选择管理店铺。')
        effective = str(data.get('effectiveDate') or data.get('start') or '')
        if effective:
            date.fromisoformat(effective)
        with self.db.lock:
            self.migrate_task_stores()
            previous = next((t for t in self.list_json('auto_tasks') if not t.get('deleted')
                             and t['asin'] == target['asin'] and t['site'] == target['site']
                             and norm_store(t.get('store')) == norm_store(target['store'])), None)
            # Repeated confirmation never resumes a task the user paused.
            task = previous or self.save_task({**target, 'enabled': not effective or effective <= business_today(target['site']), 'salesEnabled': True})
            if effective:
                with self.db.connect() as conn:
                    found = conn.execute("SELECT payload FROM auto_config WHERE id='storeSwitches'").fetchone()
                switches = json.loads(found[0]) if found else {}
                identity = '|'.join((target['site'],target['asin'],effective,norm_store(target['store'])))
                if identity not in switches:
                    switches[identity] = {**target, 'effectiveDate':effective, 'taskId':task['id'], 'completed':False}
                    self.put('auto_config','storeSwitches',switches)
                self.apply_store_switches()
                task = self.task(task['id'])
        return {'task': task, 'created': previous is None, 'status': self.status()}

    def apply_store_switches(self):
        """Apply each explicitly confirmed switch once; later manual pause/start wins."""
        with self.db.connect() as conn:
            found = conn.execute("SELECT payload FROM auto_config WHERE id='storeSwitches'").fetchone()
        switches = json.loads(found[0]) if found else {}
        changed = False
        for item in sorted(switches.values(), key=lambda x:x.get('effectiveDate','')):
            if item.get('completed') or item['effectiveDate'] > business_today(item['site']):
                continue
            for task in self.list_json('auto_tasks'):
                if task.get('deleted') or task['site'] != item['site'] or task['asin'] != item['asin']:
                    continue
                task.update(enabled=task['id']==item['taskId'], updatedAt=stamp())
                self.put('auto_tasks',task['id'],task)
            item.update(completed=True, completedAt=stamp())
            changed = True
        if changed:
            self.put('auto_config','storeSwitches',switches)

    def record_snapshot(self, row, status="success", error=None, slot=None):
        identity = hashlib.sha256((row.get('site','US') + row["asin"] + row["sourceTime"] + row.get("source", "") + str(row.get('captureId') or '')).encode()).hexdigest()
        payload = {**row, "captureStatus": status, "error": error, "slot": slot,
                   "executedAt": row.get('executedAt') or stamp()}
        with self.db.connect() as conn:
            conn.execute("INSERT OR IGNORE INTO auto_snapshots VALUES(?,?,?,?,?)", (identity, row["asin"], row["date"], row["sourceTime"], json.dumps(payload, ensure_ascii=False)))

    def record_sales(self, row, job, status='success', error=None):
        payload = {**row, 'kind': 'sales', 'captureStatus': status, 'error': error,
                   'captureId': job['id'], 'executedAt': stamp(), 'source': row.get('source') or '领星销量'}
        identity = hashlib.sha256('|'.join((job['id'], row['site'], row['store'], row['asin'], row['date'])).encode()).hexdigest()
        with self.db.connect() as conn:
            conn.execute('INSERT OR REPLACE INTO auto_sales_snapshots VALUES(?,?,?,?,?,?,?)',
                         (identity,row['asin'],row['site'],row['store'],row['date'],payload['executedAt'],json.dumps(payload,ensure_ascii=False)))

    def sales_history(self, asin, day, site, store):
        with self.db.connect() as conn:
            saved = [json.loads(r[0]) for r in conn.execute('SELECT payload FROM auto_sales_snapshots WHERE asin=? AND site=? AND day=? ORDER BY time DESC',(asin,site,day))]
        rows = list(saved)
        current = (self.db.load().get('project') or {}).get('state',{}).get('salesDaily',[])
        rows.extend({**r,'kind':'sales','captureStatus':'success','executedAt':r.get('sourceTime')} for r in current)
        # Older versions kept real worker outputs, but no independent history table.
        # Read those actual observations; never invent an earlier daily total.
        for job in self.list_json('auto_jobs'):
            target=job.get('target',{})
            if job.get('kind') not in ('sales-import','sales-daily') or target.get('asin')!=asin or target.get('site','US')!=site or norm_store(target.get('store'))!=norm_store(store):
                continue
            if not re.fullmatch(r'[a-f0-9]{32}',job['id']):continue
            try:
                result=json.loads((self.jobs_dir/job['id']/'result.json').read_text('utf8'))
                if not result.get('ok'):continue
                actual_rows=normalize_sales(result.get('rows',[]),{**target,**result.get('selection',{})})
                rows.extend({**r,'kind':'sales','captureStatus':'success','executedAt':job.get('finishedAt') or r.get('sourceTime'),'captureId':job['id']} for r in actual_rows)
            except (OSError,ValueError,TypeError,KeyError):
                continue
        unique={}
        for row in rows:
            if row.get('asin')!=asin or row.get('site')!=site or row.get('date')!=day or norm_store(row.get('store'))!=norm_store(store):continue
            key=(row.get('captureStatus','success'),row.get('sourceTime'),row.get('units'),row.get('sales'))
            unique.setdefault(key,row)
        return sorted(unique.values(),key=lambda r:parse_instant(r.get('executedAt') or r.get('sourceTime')) or datetime.min.replace(tzinfo=timezone.utc),reverse=True)

    def start(self, kind, target, task_id=None, slot=None):
        if kind not in ('capture','watch','import','login','sales-login','sales-import','sales-daily'):
            raise ValueError('自动化任务类型无效。')
        self.validate_target(target)
        if not self.db.load()["project"]:
            raise ValueError("请先连接电脑数据库并保存项目，再执行导入或抓价。")
        job_id = uuid.uuid4().hex
        job = {"id": job_id, "kind": kind, "target": target, "taskId": task_id, "slot": slot,
               "status": "queued", "stage": "排队中", "createdAt": stamp(), "progress": 0}
        with self.db.lock:
            if any(j["status"] in ("queued", "running") for j in self.list_json("auto_jobs")):
                raise ValueError("有任务正在执行，请完成后再试。")
            self.put("auto_jobs", job_id, job)
        threading.Thread(target=self.execute, args=(job_id,), daemon=True).start()
        return job

    def node_runtime(self):
        bundled = self.root / "runtime" / "node.exe"
        if bundled.is_file():
            return str(bundled)
        import shutil
        node = shutil.which("node")
        if not node:
            raise ValueError("缺少自动版 Node 组件，请完整解压启动包。")
        return node

    def run_worker(self, config, folder, job_id):
        folder.mkdir(parents=True, exist_ok=True)
        config = {**config, 'output': str(folder / 'result.json'), 'pauseControl': str(folder / 'pause.flag')}
        (folder / 'input.json').write_text(json.dumps(config), encoding='utf-8')
        worker = 'lingxing_worker.mjs' if config['kind'].startswith('sales-') else 'browser_worker.mjs'
        command = [self.node_runtime(), str(self.root / worker), str(folder / 'input.json')]
        with (folder / 'worker.log').open('w', encoding='utf-8') as log:
            child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log, text=True, encoding='utf-8',
                                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), cwd=self.root)
            def terminate_worker():
                if child.poll() is not None:
                    return
                if os.name == 'nt':
                    subprocess.run(['taskkill', '/PID', str(child.pid), '/T', '/F'], capture_output=True,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                else:
                    child.kill()
            stop_timer = threading.Event()
            def watchdog():
                active_seconds = 0
                while not stop_timer.wait(1):
                    # Manual pauses are not browser timeouts.
                    if not self.get_job(job_id).get('pauseRequested'):
                        active_seconds += 1
                    if active_seconds >= 900:
                        terminate_worker()
                        return
            timer = threading.Thread(target=watchdog, daemon=True)
            timer.start()
            try:
                for line in child.stdout:
                    try:
                        item = json.loads(line)
                        if item.get('stage'):
                            pending = self.get_job(job_id).get('pauseRequested')
                            self.update_job(job_id, stage='暂停中，当前步骤完成后暂停' if pending and not item.get('paused') else str(item['stage'])[:300],
                                            paused=bool(item.get('paused')), progress=int(item.get('progress', 5)))
                    except (ValueError, TypeError):
                        pass
                code = child.wait(timeout=10)
            finally:
                stop_timer.set()
        output = folder / 'result.json'
        result = json.loads(output.read_text(encoding='utf-8')) if output.is_file() else {}
        if code or not result.get('ok'):
            raise ValueError(result.get('error', '浏览器执行器未完成，请重试。'))
        return result

    def set_job_pause(self, job_id, paused):
        with self.db.lock:
            job = self.get_job(job_id)
            if job['kind'] != 'import' or job['status'] not in ('queued', 'running'):
                raise ValueError('只有正在执行的中台导入可以暂停或继续。')
            flag = self.jobs_dir / job_id / 'pause.flag'
            flag.parent.mkdir(parents=True, exist_ok=True)
            if paused:
                flag.write_text('pause', encoding='utf8')
            elif flag.exists():
                flag.unlink()
            return self.update_job(job_id, pauseRequested=bool(paused), paused=False,
                                   stage='暂停中，当前步骤完成后暂停' if paused else '正在继续执行')

    def import_checkpoint(self, job_id):
        while self.get_job(job_id).get('pauseRequested'):
            self.update_job(job_id, paused=True, stage='已暂停')
            time.sleep(0.2)
        self.update_job(job_id, paused=False)

    def apply_fallback(self, job, files, day, reason):
        query_ranges = erp_query_ranges([day], job['target']['site'], now().astimezone(BEIJING).date().isoformat())
        captures, missing, issues = parse_reports(files, job['target']['asin'], job['target']['site'], query_ranges, {day})
        if not captures:
            raise ValueError('中台今日无有效数据，请手动上传价格。')
        observation = max(captures, key=capture_order)
        captured_at = parse_instant(observation.get('sourceTime'))
        age = (now() - captured_at.astimezone(timezone.utc)).total_seconds() if captured_at else float('inf')
        business_day = captured_at.astimezone(ZoneInfo(SITES[job['target']['site']]['timezone'])).date().isoformat() if captured_at else day
        observation.update(source='中台补取', fallbackReason=reason, fallbackAt=stamp(), captureId=job['id'],
                           businessDate=business_day, date=business_day, referenceFresh=False,
                           frontendUnverified=True, fallbackAgeMinutes=round(age/60, 1),
                           priceBasis='前台抓取失败，中台原始时间价格（不作为前台状态确认）')
        observation['store'] = self.current_price_context(job['target'])['store'] or observation.get('store', '')
        if age < -300 or age > 30 * 60:
            self.record_snapshot(observation, status='stale', error='中台数据超过30分钟，仅保留证据，未覆盖当前价格。', slot=job.get('slot'))
            raise ValueError('中台最新价格超过30分钟，未覆盖当前价格。请稍后重试或手动补录。')
        self.apply_capture(observation, job)
        self.update_job(job['id'], status='success', stage='前台抓取失败，已从中台补取今日价格',
                        progress=100, finishedAt=stamp(), observation=observation, fallback=True,
                        frontError=reason, issues=issues, frontendUnverified=True)
        return observation

    def execute(self, job_id):
        with self.worker_lock:
            job = self.update_job(job_id, status="running", stage="启动独立浏览器", progress=2)
            target = job["target"]
            folder = self.jobs_dir / job_id
            folder.mkdir(exist_ok=True)
            config = {**self.config(), **target, "kind": 'capture' if job['kind']=='watch' else job["kind"], "directory": str(self.directory),
                      "downloadDir": self.config().get("downloadDir") or str(default_downloads(self.config())),
                      "output": str(folder / "result.json"),
                      "ranges": self.import_ranges(target)}
            config['salesBrowserProfile'] = config.get('browserProfile') or str(self.directory / 'ErpEdgeProfile')
            workspace = self.db.load()["project"]["state"]
            if job['kind'].startswith('sales-'):
                product=workspace.get('products',{}).get(target['asin'],{})
                config.update(store=target.get('store') or product.get('store',''))
                if not config['store'] and job['kind']!='sales-login':
                    self.update_job(job_id,status='failed',stage='请先在 ASIN 管理中填写店铺，再同步销量。',finishedAt=stamp());return
            settings = workspace.get("productSettings", {}).get(target["asin"], {})
            config["referenceListPrice"] = settings.get("listPrice")
            if config["referenceListPrice"] is None and workspace.get("activeAsin") == target["asin"]:
                config["referenceListPrice"] = workspace.get("listPrice")
            front_returned = False
            try:
                try:
                    result = self.run_worker(config, folder, job_id)
                except Exception as first_error:
                    if job['kind'] not in ('capture','watch') or not transient_error(first_error):
                        raise
                    self.update_job(job_id, stage='页面连接中断，正在重试一次', progress=8)
                    result = self.run_worker(config, folder, job_id)
                front_returned = True
                if job['kind'].startswith('sales-'):
                    self.put('auto_config','salesLoginStatus',{'status':'connected','checkedAt':stamp(),'message':'领星已连接'})
                    if job['kind']=='sales-login':
                        self.update_job(job_id,status='success',stage='领星已连接，可导入近90天销量',progress=100,finishedAt=stamp())
                    else:
                        rows=normalize_sales(result.get('rows',[]),{**target,'store':config['store'],**result.get('selection',{})})
                        if not rows:raise ValueError('领星未返回有效日销量，原有数据保留。')
                        with self.db.lock:
                            if job.get('taskId') and not self.task(job['taskId'])['enabled']:raise ValueError('任务已暂停，未写入销量。')
                            current=self.db.load();self.db.create_backup()
                            self.db.save(merge_sales(current['project'],rows),current['revision'],'sales-'+job_id)
                            for row in rows:
                                self.record_sales(row, job)
                            if job.get('taskId'):
                                task=self.task(job['taskId']);task.update(salesEnabled=True,**result.get('selection',{}))
                                if job['kind']=='sales-import':task['salesInitialImported']=True
                                self.put('auto_tasks',task['id'],task)
                            elif job['kind']=='sales-import' and target.get('id'):
                                task=self.task(target['id'])
                                task['salesInitialImported']=True
                                self.put('auto_tasks',task['id'],task)
                        self.update_job(job_id,status='success',stage=f'已同步 {len(rows)} 天销量与销售额',progress=100,finishedAt=stamp(),salesDays=len(rows),businessDate=result.get('businessDate'))
                elif job["kind"] == "login":
                    self.put('auto_config', 'loginStatus', {'status': 'connected', 'checkedAt': stamp(), 'message': '中台已连接'})
                    self.update_job(job_id, status="success", stage="中台登录成功，可以导入近90天价格", progress=100, finishedAt=stamp())
                elif job["kind"] == "import":
                    self.import_checkpoint(job_id)
                    requested_days = set(self.import_days(target))
                    captures, missing, issues = parse_reports(result["files"], target["asin"], target["site"], config["ranges"], requested_days)
                    if not captures:
                        confirmed_empty = bool(result.get('queries')) and all(q.get('total') == 0 for q in result['queries'])
                        if not confirmed_empty and not captures and not target.get('dates'):
                            raise ValueError('中台查询有记录，但导出文件未解析到有效价格，请检查导出文件后重试。')
                        self.update_job(job_id, status="no_data", stage="所选日期中台无数据，请手动上传价格数据", progress=100, finishedAt=stamp(), missing=missing,
                                        queries=result.get('queries', []), queryEvidence=result.get('queryEvidence', []), issues=issues)
                        return
                    current = self.db.load()
                    preview = build_preview(current["project"], captures)
                    represented = {item['incoming']['date'] for item in preview}
                    all_dates = sorted(requested_days)
                    # Pause and publication of the preview are serialized. A late
                    # pause never lets this import silently advance to completion.
                    while True:
                        self.import_checkpoint(job_id)
                        with self.db.lock:
                            if self.get_job(job_id).get('pauseRequested'):
                                continue
                            self.update_job(job_id, status="preview", stage="导出完成，请确认取数", progress=100,
                                            dateRuleVersion='site-beijing-v1',
                                            expectedRevision=current["revision"], preview=preview, captures=captures,
                                            missing=missing, issues=issues, missingDays=[d for d in all_dates if d not in represented], files=result["files"],
                                            queries=result.get('queries', []), queryEvidence=result.get('queryEvidence', []), finishedAt=stamp())
                            break
                else:
                    observation = result["observation"]
                    context = self.current_price_context(target)
                    observation['captureDate'] = observation['date']
                    observation['date'] = observation.get('businessDate') or context['day']
                    observation.update(store=context['store'], referenceFresh=True, captureId=job['id'],
                                       capturePurpose='每日价格与防叠加合并采集', monitoringScene=context['scene'])
                    workspace = self.db.load()['project']['state']
                    observation['watchIssues'] = inspect_offer(observation, config.get('referenceListPrice'), observation['store'], self.watch.expectation(target), workspace)
                    self.apply_capture(observation, job)
                    self.watch.observe(observation)
                    self.update_job(job_id, status="success", stage="已抓取并保存实际价格与快照", progress=100, finishedAt=stamp(), observation=observation)
            except Exception as exc:
                message = frontend_error(exc)
                self.update_job(job_id, status="failed", stage=message, errorDetail=str(exc)[:1500], finishedAt=stamp())
                if job['kind'] in ('capture','watch'):
                    failed = {'asin': target['asin'], 'site':target['site'], 'sourceTime':stamp(), 'captureId':job['id'],
                              'date':business_today(target['site']), 'businessDate':business_today(target['site']),
                              'source':'Amazon前台','snapshotJobId':job['id'], 'errorDetail':str(exc)[:1500]}
                    self.watch.observe(failed, failure=message)
                    self.record_snapshot(failed, status='failed', error=message, slot=job.get('slot'))
                if job['kind'] == 'login':
                    self.put('auto_config', 'loginStatus', {'status': 'failed', 'checkedAt': stamp(), 'message': '未连接，请检查钉钉登录'})
                if job['kind'].startswith('sales-'):
                    self.put('auto_config','salesLoginStatus',{'status':'failed','checkedAt':stamp(),'message':message})
                    if job['kind']=='sales-daily':
                        today=business_today(target['site'])
                        for day in day_range((date.fromisoformat(today)-timedelta(days=1)).isoformat(),today):
                            self.record_sales({**target,'store':config['store'],'date':day,'units':None,'sales':None,'sourceTime':stamp(),'source':'领星每日同步'},job,'failed',message)
                if job["kind"] in ('capture', 'watch'):
                    day = now().astimezone(BEIJING).date().isoformat()
                    if not front_returned:
                        try:
                            if job.get('taskId') and not self.task(job['taskId'])['enabled']:
                                raise ValueError('任务已暂停，未补取价格。')
                            self.update_job(job_id, status='running', stage='前台抓取失败，正在中台补取今日价格', progress=35)
                            business_day = business_today(target['site'])
                            query_ranges = erp_query_ranges([business_day], target['site'], now().astimezone(BEIJING).date().isoformat())
                            fallback = self.run_worker({**config, 'kind': 'import', 'ranges': query_ranges}, folder / 'erp-fallback', job_id)
                            self.apply_fallback(job, fallback['files'], business_day, message)
                        except Exception as fallback_error:
                            self.update_job(job_id, status='failed', stage='前台抓取失败；中台补取未完成：' + str(fallback_error)[:240],
                                            frontError=message, finishedAt=stamp())
            finally:
                if job.get("taskId"):
                    with self.db.lock:
                        try:
                            task = self.task(job["taskId"])
                            latest = self.get_job(job_id)
                            if job['kind']=='watch':
                                task.update(watchLastRunAt=latest.get('finishedAt'),watchLastStatus=latest['status'],watchLastMessage=latest['stage'])
                            elif job['kind'].startswith('sales-'):
                                task.update(salesLastRunAt=latest.get('finishedAt'),salesLastStatus=latest['status'],salesLastMessage=latest['stage'])
                            else:task.update(lastRunAt=latest.get("finishedAt"), lastStatus=latest["status"], lastMessage=latest["stage"])
                            if latest["status"] == "success" and job['kind']=='capture':
                                task["lastSuccessAt"] = latest["finishedAt"]
                            self.put("auto_tasks", task["id"], task)
                        except ValueError:
                            pass

    def apply_capture(self, observation, job):
        if observation.get('source') == 'Amazon前台':
            observation['snapshotJobId'] = job['id']
        if money(observation.get("price")) is None or money(observation.get("list")) is None:
            raise ValueError("未取得有效推荐报价，本次未覆盖每日记录。")
        if job.get("taskId"):
            task = self.task(job["taskId"])
            if not task["enabled"]:
                raise ValueError("任务已暂停，未写入抓取结果。")
            if observation["date"] < task["startDate"]:
                raise ValueError("抓取日期早于任务开始日，未倒填历史价格。")
        with self.db.lock:
            current = self.db.load()
            self.record_snapshot(observation, slot=job.get("slot"))
            updated = merge_prices(current["project"], [observation], capture=True)
            self.db.create_backup()
            saved = self.db.save(updated, current["revision"], "capture-" + job["id"])
        return saved

    def commit_import(self, data):
        with self.db.lock:
            job = self.get_job(data.get("jobId"))
            if job["kind"] != "import" or job["status"] != "preview":
                raise ValueError("此导入已处理或尚未完成。")
            if job.get('dateRuleVersion')!='site-beijing-v1':
                raise ValueError('日期规则已更新，请重新导入生成站点日期预览，再确认取数。')
            current = self.db.load()
            if data.get("expectedRevision") != current["revision"] or job["expectedRevision"] != current["revision"]:
                raise Conflict("项目在预览后有更新，请重新生成取数预览，再确认导入。")
            choices = data.get("choices", {})
            selected = []
            for item in job["preview"]:
                choice = choices.get(item["key"], {})
                mode = choice.get("choice", item["defaultChoice"])
                if mode == "current":
                    continue
                if mode not in ("incoming", "manual"):
                    raise ValueError("取数选项无效。")
                row = copy.deepcopy(item["incoming"])
                if item["preserveType"] and not choice.get("useIncomingType"):
                    row["type"] = item["current"]["type"]
                    row["event"] = item["current"].get("event", row["type"])
                if mode == "manual":
                    price = money(choice.get("price"))
                    if price is None:
                        raise ValueError(row["date"] + " 手动成交价无效。")
                    row["price"] = price
                    if "type" in choice:
                        row["type"] = str(choice["type"]).strip()[:60] or "平销"
                        row["event"] = "" if row["type"] == "平销" else row["type"]
                selected.append(row)
            self.db.create_backup()
            for row in job["captures"]:
                self.record_snapshot(row)
            saved = self.db.save(merge_prices(current["project"], selected), current["revision"], "import-" + job["id"])
            self.update_job(job["id"], status="success", stage=f"已导入{len(selected)}天实际价格", applied=len(selected), finishedAt=stamp())
            # Keep activation under the same application lock as the import.
            # A repair imports only the requested dates and does not change tasks.
            task = self.ensure_daily_task(job['target']) if not job['target'].get('dates') else None
        return {**saved, "applied": len(selected), "dailyTask": task}

    def status(self):
        self.migrate_task_stores()
        self.apply_store_switches()
        tasks = [t for t in self.list_json("auto_tasks") if not t.get("deleted")]
        instant = now().astimezone(BEIJING)
        settings = self.config()
        def next_time(times):
            return min(datetime.combine(instant.date() + timedelta(days=d), datetime.strptime(t, '%H:%M').time(), BEIJING)
                       for d in (0, 1) for t in times
                       if datetime.combine(instant.date() + timedelta(days=d), datetime.strptime(t, '%H:%M').time(), BEIJING) > instant).isoformat()
        for task in tasks:
            context = self.current_price_context(task, instant)
            task.update(monitoringScene=context['scene'], monitoringTimes=context['slots'], monitoringTimezone=context['timezone'])
            if context['scene'] == 'normal':
                next_price = next_time(settings['priceTimes'])
            else:
                local = instant.astimezone(ZoneInfo(SITES[task['site']]['timezone']))
                next_price = min(datetime.combine(local.date() + timedelta(days=d), datetime.strptime(t, '%H:%M').time(), local.tzinfo)
                                 for d in (0,1) for t in context['slots']
                                 if datetime.combine(local.date() + timedelta(days=d), datetime.strptime(t, '%H:%M').time(), local.tzinfo) > local).astimezone(BEIJING).isoformat()
            task['nextPriceRunAt'] = next_price if task['enabled'] else None
            task['nextSalesRunAt'] = next_time(settings['salesTimes']) if task['enabled'] and task.get('salesEnabled') else None
            task['nextRunAt'] = min(filter(None, (task['nextPriceRunAt'], task['nextSalesRunAt'])), default=None)
            task["url"] = "https://" + SITES[task["site"]]["domain"] + "/dp/" + task["asin"]
        jobs = sorted(self.list_json("auto_jobs"), key=lambda j: j["createdAt"], reverse=True)[:20]
        jobs = [{k: v for k, v in j.items() if k not in ("captures", "preview")} for j in jobs]
        for job in jobs:
            if job.get('kind')=='import' and job.get('status')=='preview' and job.get('dateRuleVersion')!='site-beijing-v1':
                job.update(status='outdated',stage='日期已改为站点日期，请重新导入生成预览')
        schedule_file = self.directory / "schedule-status.json"
        try:
            schedule = json.loads(schedule_file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            schedule = {"installed": False}
        with self.db.connect() as conn:
            login = conn.execute("SELECT payload FROM auto_config WHERE id='loginStatus'").fetchone()
            sales_login=conn.execute("SELECT payload FROM auto_config WHERE id='salesLoginStatus'").fetchone()
        return {"tasks": tasks, "jobs": jobs, "settings": self.config(), 'loginStatus': json.loads(login[0]) if login else None,
                'features':['daily-sales','snapshot-thumbnails','compact-daily-sync','separate-schedules','private-dingtalk-alerts','shared-store-history','adaptive-monitoring','reference-evidence'],
                'referenceEvidenceVersion':self.evidence_version(),
                'watch':self.watch.status(),
                'salesLoginStatus':json.loads(sales_login[0]) if sales_login else None,
                'defaultDownloadPath': str(default_downloads(self.config())), "downloadPath": self.config().get("downloadDir") or str(default_downloads(self.config())),
                "schedule": schedule, "timezone": "Asia/Shanghai", "times": sorted(set(settings['priceTimes'] + settings['salesTimes'])),
                "priceTimes": settings['priceTimes'], "salesTimes": settings['salesTimes'], "databaseRevision": self.db.load()["revision"]}

    def run_due(self):
        """One catch-up per target; never fabricate missed-slot captures."""
        instant = now().astimezone(BEIJING)
        settings = self.config()
        with self.db.lock:
            self.migrate_task_stores()
            self.apply_store_switches()
            self.watch.flush()
            if any(j['status'] in ('queued', 'running') for j in self.list_json('auto_jobs')):
                return []
            for source, kind, prefix in [('price', 'capture', ''), ('sales', 'sales-daily', 'sales:')]:
                for task in self.list_json('auto_tasks'):
                    if task.get('deleted') or not task.get('enabled') or source == 'sales' and not task.get('salesEnabled'):
                        continue
                    context = self.current_price_context(task, instant) if source == 'price' else {'scene':'normal'}
                    if context['scene'] != 'normal':
                        adaptive = due_slot(instant, context['scene'], ZoneInfo(SITES[task['site']]['timezone']))
                        if not adaptive:
                            continue
                        slot, due = adaptive['clock'], adaptive['instant']
                    else:
                        available = [s for s in settings[source + 'Times'] if s <= instant.strftime('%H:%M')]
                        if not available:
                            continue
                        slot = available[-1]
                        due = datetime.fromisoformat(instant.date().isoformat() + 'T' + slot + ':00+08:00')
                        if (parse_instant(settings.get(source + 'EffectiveAt')) or due) > due:
                            continue
                    if (parse_instant(task.get('createdAt')) or due) > due:
                        continue
                    # Sales retains its established slot identity across upgrades.
                    # Only the shared price runner needs a new site/ASIN identity.
                    key = ('price:' + task['site'] + ':' + task['asin'] + ':' + due.astimezone(timezone.utc).isoformat()
                           if source == 'price' else prefix + task['id'] + ':' + instant.date().isoformat() + ':' + slot)
                    with self.db.connect() as conn:
                        if conn.execute('SELECT 1 FROM auto_slots WHERE id=?', (key,)).fetchone():
                            continue
                    if source == 'price':
                        latest = self.latest_front(task['asin'], task['site'])
                        checked = parse_instant((latest or {}).get('sourceTime'))
                        if checked and due <= checked <= instant:
                            # Upgrade/manual capture may already cover this slot.
                            # Consume it without fabricating a new observation.
                            with self.db.connect() as conn:
                                conn.execute('INSERT OR IGNORE INTO auto_slots VALUES(?,?)',(key,stamp()))
                            continue
                    job = self.start(kind, task, task['id'], slot)
                    with self.db.connect() as conn:
                        conn.execute('INSERT OR IGNORE INTO auto_slots VALUES(?,?)', (key, stamp()))
                    return [job['id']]
        return []

    def dispatch(self, route, data):
        if route == "status":
            return self.status()
        if route == "settings":
            previous = self.config()
            settings = {**self.config(), **{k: str(data[k]).strip() for k in ('downloadDir', 'browser', 'loginUrl', 'browserProfile', 'browserExecutable') if k in data}}
            for key in ('priceTimes', 'salesTimes'):
                if key in data:
                    settings[key] = schedule_times(data[key])
            path = settings.get("downloadDir", "")
            if path and (not Path(path).is_absolute() or len(path) > 240):
                raise ValueError("请填写完整的本机下载目录，或留空使用下载文件夹。")
            if path:
                Path(path).mkdir(parents=True, exist_ok=True)
            if settings.get('browser', 'msedge') not in ('msedge', 'chrome', 'custom'):
                raise ValueError('请选择 Edge、Chrome 或自定义浏览器。')
            login_url = urlsplit(settings.get('loginUrl') or 'https://erp.topdon.com.cn/erp/#/wel/index')
            if login_url.scheme != 'https' or not login_url.hostname or login_url.username or login_url.password:
                raise ValueError('中台登录网址须为有效HTTPS网址，不能带账号密码。')
            settings['loginUrl'] = login_url.geturl()
            for key in ('browserProfile', 'browserExecutable'):
                value = settings.get(key, '')
                if value and not Path(value).is_absolute():
                    raise ValueError('浏览器或配置目录请填写完整本机路径。')
            if settings.get('browserProfile') and not Path(settings['browserProfile']).is_dir():
                raise ValueError('未找到该浏览器配置目录，请检查路径。')
            if settings.get('browser') == 'custom' and not Path(settings.get('browserExecutable', '')).is_file():
                raise ValueError('未找到自定义浏览器程序，请选择浏览器exe完整路径。')
            self.save_schedule(previous, settings)
            if any(previous.get(k) != settings.get(k) for k in ('browser', 'browserProfile', 'loginUrl', 'browserExecutable')):
                self.put('auto_config', 'loginStatus', {'status': 'unknown', 'checkedAt': stamp(), 'message': '设置已更改，请重新检查'})
                self.put('auto_config', 'salesLoginStatus', {'status': 'unknown', 'checkedAt': stamp(), 'message': '设置已更改，请重新检查'})
            return self.status()
        if route == "task-save":
            return self.save_task(data)
        if route == 'link-store':
            return self.link_store(data)
        if route == 'reference-evidence':
            return self.reference_evidence(data)
        if route in ('sales-sync','sales-enable','sales-login'):
            if route == 'sales-login':
                requested = self.validate_target(data) if data.get('asin') else None
                target = self.task_for_target(requested) if requested else None
                target = target or (self.task(data['id']) if data.get('id') and not requested else requested)
                if not target:
                    raise ValueError('请选择店铺和 ASIN。')
                return self.start('sales-login', target)
            requested = self.validate_target(data) if data.get('asin') else None
            task = self.task_for_target(requested) if requested else None
            # A legacy id is accepted only when it belongs to the selected store/ASIN.
            if task is None and data.get('id') and requested is None:
                task = self.task(data['id'])
            if route=='sales-enable':
                if task is None: raise ValueError('请选择采集任务。')
                task.update(salesEnabled=bool(data.get('enabled')),updatedAt=stamp());self.put('auto_tasks',task['id'],task);return self.status()
            kind='sales-import' if data.get('initial') else 'sales-daily'
            target = task or requested or self.validate_target(data)
            if requested and task is None and data.get('initial'):
                task = self.save_task({**requested, 'enabled': True, 'salesEnabled': True})
                target = task
            # A manual import/login does not resume a paused scheduled task.
            return self.start(kind, target, task['id'] if task and task['enabled'] else None)
        if route in ("task-pause", "task-delete"):
            task = self.task(data.get("id"))
            task.update(enabled=bool(data.get("enabled", False)) if route == "task-pause" else False, updatedAt=stamp())
            if route == "task-delete":
                task["deleted"] = True
            self.put("auto_tasks", task["id"], task)
            return self.status()
        if route in ("import", "login"):
            return self.start(route, self.import_target(data) if route == 'import' else self.validate_target(data))
        if route == "run":
            task = self.task(data.get("id"))
            if not task["enabled"]:
                raise ValueError("任务已暂停，请先恢复。")
            return self.start("capture", task, task["id"])
        if route == "job":
            job = self.get_job(data.get("id"))
            if data.get("refreshPreview") and job["status"] == "preview":
                current = self.db.load()
                job = self.update_job(job["id"], expectedRevision=current["revision"], preview=build_preview(current["project"], job["captures"]))
            return {k: v for k, v in job.items() if k != "captures"}
        if route in ('job-pause', 'job-resume'):
            return self.set_job_pause(data.get('id'), route == 'job-pause')
        if route == "import-commit":
            return self.commit_import(data)
        if route == "snapshots":
            asin,day=str(data.get("asin", "")),str(data.get("date", ""))
            result = self.snapshots(asin, day)
            store=str(data.get('store') or '')
            return {"items": result['priceItems'], "salesItems": self.sales_history(asin,day,str(data.get('site') or 'US'),store) if store else result['salesItems']}
        if route == "run-due":
            return {"started": self.run_due()}
        raise ValueError("自动化操作不存在。")
