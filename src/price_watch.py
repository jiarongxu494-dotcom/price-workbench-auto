"""Private DingTalk alerts for combined adaptive captures; no credentials in SQLite."""
import base64
import ctypes
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo
from shared_monitor import expected_store, store_matches, map_issues, norm_store

BJ = timezone(timedelta(hours=8))
GROUP = '当前钉钉机器人'


def utcnow():
    return datetime.now(timezone.utc)


def number(value):
    try:
        value = float(value)
        return round(value, 2) if math.isfinite(value) and value >= 0 else None
    except (ValueError, TypeError):
        return None


def seal(raw, decrypt=False):
    if os.name != 'nt':
        raise ValueError('机器人凭据仅支持 Windows 当前用户加密保存。')
    class Blob(ctypes.Structure):
        _fields_ = [('size', ctypes.c_ulong), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    dll = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    dll.CryptProtectData.argtypes = [ctypes.POINTER(Blob), ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(Blob)]
    dll.CryptUnprotectData.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(Blob)]
    if decrypt:
        ok = dll.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target))
    else:
        ok = dll.CryptProtectData(ctypes.byref(source), 'PriceWorkbench DingTalk', None, None, None, 1, ctypes.byref(target))
    if not ok:
        raise ValueError('Windows 当前用户凭据加密失败。')
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel.LocalFree(target.data)


def validate_credentials(webhook, secret):
    parsed = urlsplit(str(webhook).strip())
    values = parse_qs(parsed.query)
    if (parsed.scheme != 'https' or parsed.netloc != 'oapi.dingtalk.com'
            or parsed.path != '/robot/send' or parsed.fragment
            or set(values) != {'access_token'} or len(values['access_token']) != 1
            or not re.fullmatch(r'[A-Za-z0-9_-]{20,256}', values['access_token'][0])):
        raise ValueError('请粘贴钉钉生成的完整机器人 Webhook。')
    secret = str(secret).strip()
    if secret and not re.fullmatch(r'SEC[A-Za-z0-9]{20,256}', secret):
        raise ValueError('加签密钥应为空，或填写 SEC 开头的密钥。')
    return {'webhook': parsed.geturl(), 'secret': secret}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('钉钉接口发生重定向，已停止发送。')


def send_signed(credentials, title, text):
    keyword = str(credentials.get('keyword') or '').strip()
    if keyword:
        text = keyword + '\n\n' + text
    milliseconds = str(int(time.time() * 1000))
    secret = credentials.get('secret', '')
    if secret:
        signature = base64.b64encode(hmac.new(secret.encode(), (milliseconds + '\n' + secret).encode(), hashlib.sha256).digest()).decode()
        url = credentials['webhook'] + '&' + urlencode({'timestamp': milliseconds, 'sign': signature})
    else:
        url = credentials['webhook']
    payload = {'msgtype': 'markdown', 'markdown': {'title': title, 'text': text}}
    request = Request(url, data=json.dumps(payload, ensure_ascii=False).encode(), headers={'Content-Type': 'application/json'})
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            result = json.load(response)
    except HTTPError as exc:
        raise ValueError(f'钉钉通知 HTTP {exc.code}，请核对机器人设置。') from None
    except (URLError, TimeoutError, OSError):
        raise ValueError('连接钉钉通知接口失败，请检查网络后重试。') from None
    except (ValueError, TypeError):
        raise ValueError('钉钉未返回可确认的发送结果。') from None
    code = result.get('errcode')
    if type(code) is not int or code != 0:
        reasons = {310000: '安全验证未通过，请检查加签密钥或安全关键词', 300001: '机器人 access_token 无效', 130101: '机器人已停用或被移除'}
        detail = str(result.get('errmsg') or '')
        if code == 310000:
            if '关键词' in detail or 'keyword' in detail.lower():
                reasons[code] = '机器人安全关键词不匹配，请在设置中填写与机器人相同的安全关键词'
            elif '签名' in detail or 'sign' in detail.lower():
                reasons[code] = '机器人加签验证失败，请核对加签密钥和电脑时间'
        raise ValueError(f'钉钉拒绝发送（{code}）：' + reasons.get(code, '请核对机器人的 Webhook、加签密钥与群设置'))
    return {'accepted': True, 'at': utcnow().isoformat()}


def inspect(observation, reference=None, store='', expected=None, state=None):
    """Use visible offer, never a hidden list/strike as the current offer."""
    offer = number(observation.get('offerPrice'))
    reference = number(reference)
    coupon = observation.get('coupon') or {}
    coupon_present = bool(coupon.get('raw') or 'COUPON' in observation.get('detectedActivities', []))
    primary = any(t in ('BD', 'LD', 'PED') for t in observation.get('detectedActivities', []))
    maintenance = bool(reference and offer and abs(reference - offer) < .01 and not primary)
    crossed = number(observation.get('listPriceDisplay', {}).get('value')) or number(observation.get('list'))
    issues = []
    def add(code, text):
        issues.append({'code': code, 'text': text})
    if offer is None or offer <= 0:
        add('offer-unconfirmed', '推荐报价未确认')
    if coupon_present and (primary or not maintenance and offer is not None and
                           (reference and offer < reference - .01 or crossed and crossed > offer + .01)):
        add('discount-coupon', f'折扣价叠加 Coupon：挂价 {offer:.2f}' if offer is not None else '活动价格叠加 Coupon')
    elif coupon_present and not reference and not primary:
        add('reference-unconfirmed', '参考价未设置，无法确认是否折扣叠券')
    if coupon_present and coupon.get('status') != 'public_coupon':
        add('coupon-unconfirmed', 'Coupon 金额或适用条件待确认')
    code_present = bool((observation.get('code') or {}).get('raw') or (observation.get('activityEvidence') or {}).get('codeText') or 'CODE' in observation.get('detectedActivities', []))
    if code_present and (primary or not maintenance and offer is not None and
                         ((reference and offer < reference - .01) or (crossed and crossed > offer + .01))):
        add('discount-code', f'折扣价叠加 CODE：挂价 {offer:.2f}' if offer is not None else '活动价格叠加 CODE')
    if observation.get('listPriceDisplay', {}).get('status') == 'missing' and not maintenance:
        add('list-price-missing', 'List Price 丢失')
    seller = observation.get('sellerObservation') or {}
    name = str(seller.get('name') or '').strip()
    seller_id = str(seller.get('sellerId') or seller.get('id') or '').strip()
    if store and (name or seller_id) and not store_matches(state or {}, observation.get('site','US'), store, seller):
        add('buybox-mismatch', f'请确认购物车：售卖店铺 {name or seller_id}；管理店铺 {store}')
    elif store and not (name or seller_id):
        add('buybox-unconfirmed', '购物车卖家未识别，请核对')
    if expected:
        if number(expected.get('offer')) is not None and offer != number(expected['offer']):
            add('offer-changed', f'挂价变化：预期 {expected["offer"]:.2f}，实际 ' + (f'{offer:.2f}' if offer is not None else '未确认'))
        wanted = set(expected.get('activities') or (['COUPON'] if expected.get('coupon') is not None else []))
        if 'COUPON' in wanted and not coupon_present:
            add('coupon-missing', '预期 Coupon 未显示')
        elif 'COUPON' in wanted and coupon.get('status') == 'public_coupon':
            amount = round(offer - number(coupon.get('price')), 2) if offer is not None and number(coupon.get('price')) is not None else None
            if number(expected.get('coupon')) is not None and amount != number(expected['coupon']):
                add('coupon-changed', f'Coupon 变化：预期 {expected["coupon"]:.2f}，实际 ' + (f'{amount:.2f}' if amount is not None else '未确认'))
        if 'CODE' in wanted and not code_present:
            add('code-missing', '预期 CODE 未显示')
    issues.extend(map_issues(state or {}, observation, store or None))
    return issues


class PriceWatch:
    def __init__(self, automation, credentials_path=None):
        self.auto, self.db = automation, automation.db
        private = Path(os.environ.get('LOCALAPPDATA', str(self.db.directory.parent))) / 'TOPDON' / 'PriceWorkbenchPrivate'
        self.credentials_path = Path(credentials_path) if credentials_path else private / (hashlib.sha256(str(self.db.directory).encode()).hexdigest()[:16] + '.dpapi')
        self.lock = self.db.lock
        self.sending = False
        with self.db.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS watch_state(id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS watch_events(id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
            for identity, payload in c.execute('SELECT id,payload FROM watch_events').fetchall():
                event = json.loads(payload)
                if event.get('recovery') and event.get('status') in ('pending','failed'):
                    event['status'] = 'superseded'
                    c.execute('UPDATE watch_events SET payload=? WHERE id=?', (json.dumps(event, ensure_ascii=False), identity))

    def get(self, key, default=None):
        with self.db.connect() as c:
            row = c.execute('SELECT payload FROM watch_state WHERE id=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        with self.db.lock, self.db.connect() as c:
            c.execute('INSERT INTO watch_state VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload', (key, json.dumps(value, ensure_ascii=False)))

    def credentials(self):
        try:
            return json.loads(seal(self.credentials_path.read_bytes(), decrypt=True))
        except (OSError, ValueError):
            raise ValueError('请在工作台重新填写机器人 Webhook 和加签密钥。') from None

    def configure(self, data):
        with self.lock:
            settings = self.get('settings', {})
            if data.get('webhook') or data.get('secret'):
                cred = validate_credentials(data.get('webhook', ''), data.get('secret', ''))
                cred['keyword'] = str(data.get('keyword') or '').strip()[:100]
                encrypted = seal(json.dumps(cred).encode())
                self.credentials_path.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.credentials_path.with_suffix('.tmp')
                temporary.write_bytes(encrypted)
                temporary.replace(self.credentials_path)
                settings.update(tested=False, enabled=False)
                self.put('settings', settings)
            elif 'keyword' in data and self.credentials_path.exists():
                cred = self.credentials()
                cred['keyword'] = str(data.get('keyword') or '').strip()[:100]
                self.credentials_path.write_bytes(seal(json.dumps(cred).encode()))
                settings.update(tested=False, enabled=False)
            settings['group'] = GROUP
            if 'enabled' in data:
                if data['enabled'] and not settings.get('tested'):
                    raise ValueError('请先发送连接测试，再启用自动提醒。')
                settings['enabled'] = bool(data['enabled'])
                if settings['enabled'] and not self.get('settings', {}).get('enabled'):
                    settings['enabledAt'] = utcnow().isoformat()
            self.put('settings', settings)
        return self.status()

    def test(self):
        result = send_signed(self.credentials(), '价格工作台 · 连接测试', '### 价格工作台 · 连接测试\n\n通知通道连接成功。\n\n这是一条测试消息，不代表已发现价格异常。')
        with self.lock:
            settings = self.get('settings', {})
            settings.update(tested=True, testedAt=result['at'], group=GROUP)
            self.put('settings', settings)
        return result

    def local_day(self, task, instant=None):
        state = (self.db.load().get('project') or {}).get('state', {})
        product = state.get('products', {}).get(task['asin'], {})
        zone = product.get('timezone') or 'America/Los_Angeles'
        return (instant or utcnow()).astimezone(ZoneInfo(zone)).date().isoformat()

    def plans(self):
        project = self.db.load().get('project')
        if not project:
            return []
        from automation import rows_of, actual
        state = project['state']
        out = []
        for row in rows_of(project):
            plan = row if not actual(row) else row.get('plannedBefore')
            label = str((plan or {}).get('type') or '').upper()
            if not plan or not ('刷参考价' in label or re.search(r'COUPON|CODE', label)):
                continue
            asin = row.get('asin')
            product = state.get('products', {}).get(asin, {})
            offer = number(plan.get('offerPrice')) or number(plan.get('list'))
            price = number(plan.get('price'))
            if not asin or not offer or price is None:
                continue
            key = f'plan:{asin}:{row["date"]}'
            out.append({'id': key, 'asin': asin, 'site': product.get('site', 'US'), 'start': row['date'], 'end': row['date'],
                        'offer': offer, 'coupon': round(offer-price, 2) if 'COUPON' in label else None,
                        'activities':re.findall(r'COUPON|CODE', label), 'type':plan.get('type'),
                        'enabled': True, 'source': '价格计划'})
        return out

    def monitors(self):
        manual = self.get('monitors', [])
        muted = self.get('mutedPlans', [])
        return manual + [{**m, 'enabled': m['id'] not in muted} for m in self.plans()]

    def save_monitor(self, data):
        tasks = [t for t in self.auto.list_json('auto_tasks') if not t.get('deleted')]
        target = next((t for t in tasks if t['id'] == data.get('taskId')), None)
        if not target:
            raise ValueError('请先在每日采集中添加此 ASIN 任务。')
        start, end = str(data.get('start', '')), str(data.get('end', ''))
        try:
            a, b = datetime.strptime(start, '%Y-%m-%d'), datetime.strptime(end, '%Y-%m-%d')
        except ValueError:
            raise ValueError('请选择巡检开始和结束日期。') from None
        offer, coupon = number(data.get('offer')), number(data.get('coupon'))
        if b < a or (b-a).days > 365 or offer is None or coupon is None or not 0 < coupon < offer:
            raise ValueError('请检查日期和价格：Coupon 应大于0且小于参考挂价，日期区间最多366天。')
        monitors = self.get('monitors', [])
        item = {'id': data.get('id') or uuid.uuid4().hex, 'asin': target['asin'], 'site': target['site'], 'start': start, 'end': end,
                'offer': offer, 'coupon': coupon, 'enabled': True, 'source': '手动设置', 'updatedAt': utcnow().isoformat()}
        monitors = [m for m in monitors if m['id'] != item['id']]
        monitors.append(item)
        self.put('monitors', monitors)
        return self.status()

    def active(self, task):
        day = self.local_day(task)
        return [m for m in self.monitors() if m['enabled'] and m['asin'] == task['asin'] and m['site'] == task['site'] and m['start'] <= day <= m['end']]

    def expectation(self, task):
        context = self.auto.current_price_context(task)
        plan = context.get('plan')
        # Old manual Coupon monitors remain stored, but a changed CODE plan must
        # never inherit their Coupon-only expectation.
        if not plan:
            return None
        label = str(plan.get('type') or '').upper()
        activities = re.findall(r'COUPON|CODE', label)
        offer = number(plan.get('offerPrice')) or number(plan.get('list'))
        price = number(plan.get('price'))
        if not activities and '刷参考价' not in label:
            return None
        return {'offer':offer, 'coupon':round(offer-price,2) if 'COUPON' in activities and offer and price else None,
                'activities':activities, 'type':plan.get('type')}

    def status(self):
        settings = self.get('settings', {})
        monitors = self.monitors()
        tasks = [t for t in self.auto.list_json('auto_tasks') if not t.get('deleted')]
        with self.db.connect() as c:
            events = [json.loads(r[0]) for r in c.execute('SELECT payload FROM watch_events ORDER BY rowid DESC')]
            health = [json.loads(r[0]) for r in c.execute("SELECT payload FROM watch_state WHERE id LIKE 'health:%'")]
        task_items = []
        for t in tasks:
            context = self.auto.current_price_context(t)
            task_items.append({**{k:t.get(k) for k in ('id','asin','site','store','enabled')},
                               'scene':context['scene'], 'times':context['slots'], 'timezone':context['timezone']})
        return {'configured': self.credentials_path.exists(), 'tested': settings.get('tested', False), 'testedAt': settings.get('testedAt'),
                'enabled': settings.get('enabled', False), 'group': GROUP, 'times': [], 'monitors': monitors,
                'tasks':task_items, 'adaptive':True,
                'activeCount': len({(t['site'],t['asin']) for t in task_items if t.get('enabled') and t['scene'] != 'normal'}), 'health': health,
                'events': events, 'credentialStorage': 'Windows 当前用户加密文件（不随业务备份导出）'}

    def observe(self, observation, failure=None):
        if not self.get('settings', {}).get('enabled'):
            return
        asin, site = observation['asin'], observation.get('site', 'US')
        selected_store = observation.get('managementStore') or observation.get('store') or ''
        task = next((t for t in self.auto.list_json('auto_tasks')
                     if not t.get('deleted') and t['asin'] == asin and t['site'] == site
                     and (not selected_store or norm_store(t.get('store')) == norm_store(selected_store))),
                    {'asin': asin, 'site': site, 'store': selected_store})
        state = (self.db.load().get('project') or {}).get('state', {})
        reference = state.get('productSettings', {}).get(asin, {}).get('listPrice')
        if reference is None and state.get('activeAsin') == asin:
            reference = state.get('listPrice')
        day = str(observation.get('businessDate') or observation.get('date') or self.local_day(task))
        context = self.auto.current_price_context(task)
        store = selected_store or context.get('store') or expected_store(state, observation, day)
        observation.setdefault('store', store)
        kind = 'capture' if failure else 'price'
        issues = [{'code': 'capture-failed', 'text': str(failure)[:300]}] if failure else inspect(observation, reference, store, self.expectation(task), state)
        if not failure:
            planned = self.planned_for(observation)
            planned_price = number((planned or {}).get('price'))
            actual_price = number(observation.get('price'))
            if planned_price is not None and actual_price is not None and abs(planned_price-actual_price) > .005:
                issues.append({'code':'plan-mismatch','text':f'价格偏离计划：原计划 {planned.get("type", "平销")} {planned_price:.2f}，实际 {actual_price:.2f}',
                               'planned':{k:planned.get(k) for k in ('date','price','list','offerPrice','type')}})
        self.transition(asin, site, kind, issues, observation)
        if not failure:
            self.transition(asin, site, 'capture', [], observation)

    def planned_for(self, observation):
        from automation import rows_of, actual
        project = self.db.load().get('project')
        day = str(observation.get('businessDate') or observation.get('date') or '')
        if not project or not day:
            return None
        for row in rows_of(project):
            if row.get('asin') != observation.get('asin') or row.get('date') != day:
                continue
            if row.get('site', observation.get('site', 'US')) != observation.get('site', 'US'):
                continue
            planned = row.get('plannedBefore') if actual(row) else row
            if planned:
                return planned
        return None

    def transition(self, asin, site, kind, issues, row):
        store = str(row.get('managementStore') or row.get('store') or '').strip()
        key = 'health:' + site + ':' + asin + ':' + norm_store(store) + ':' + kind
        prior = self.get(key, {})
        checked = row.get('sourceTime') or utcnow().isoformat()
        capture_key = str(row.get('captureId') or row.get('snapshotJobId') or (checked + ':' + str(row.get('source') or '')))
        details = {'issues': issues, 'offer': number(row.get('offerPrice')), 'price': number(row.get('price')),
                   'coupon': {k: (row.get('coupon') or {}).get(k) for k in ('status', 'discount', 'price')},
                   'activities': sorted(row.get('detectedActivities', [])),
                   'seller': (row.get('sellerObservation') or {}).get('name')}
        fingerprint = hashlib.sha256(json.dumps(details, sort_keys=True, ensure_ascii=False).encode()).hexdigest() if issues else 'normal'
        event_id = hashlib.sha256((key + ':' + capture_key).encode()).hexdigest()
        # Each capture is reportable, even after acknowledgement; callbacks and
        # retries for the same capture are idempotent.
        event = {'id': event_id, 'captureKey':capture_key, 'asin': asin, 'site': site, 'store': store, 'kind': kind, 'issues': issues,
                 'recovery':False, 'observation':{k:row.get(k) for k in ('sourceTime','businessDate','date','offerPrice','price','type','store')},
                 'createdAt':utcnow().isoformat(), 'status':'pending', 'attempts':0, 'nextTry':0} if issues else None
        current = {'asin':asin, 'site':site, 'store':store, 'kind':kind, 'issues':issues, 'fingerprint':fingerprint,
                   'checkedAt':checked, 'captureKey':capture_key, 'businessDate':row.get('businessDate') or row.get('date'),
                   'lastEventId':event_id if event else prior.get('lastEventId')}
        with self.db.lock, self.db.connect() as c:
            already = c.execute('SELECT 1 FROM watch_events WHERE id=?',(event_id,)).fetchone()
            if event and already:
                return
            # Recovery clears live health without sending a recovery message.
            # Older failed events also stop retrying after a newer check.
            for identity, payload in c.execute('SELECT id,payload FROM watch_events').fetchall():
                old=json.loads(payload)
                if old['asin']==asin and old['site']==site and norm_store(old.get('store') or old.get('observation',{}).get('store'))==norm_store(store) and old['kind']==kind and old['status'] in ('pending','failed'):
                    old['status']='superseded'
                    c.execute('UPDATE watch_events SET payload=? WHERE id=?',(json.dumps(old,ensure_ascii=False),identity))
            if event:
                c.execute('INSERT INTO watch_events VALUES(?,?)',(event_id,json.dumps(event,ensure_ascii=False)))
            c.execute('INSERT INTO watch_state VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',(key,json.dumps(current,ensure_ascii=False)))
        self.flush()

    def flush(self):
        with self.lock:
            if self.sending or not self.get('settings', {}).get('enabled'):
                return
            self.sending = True
        def run():
            try:
                with self.db.connect() as c:
                    items = [json.loads(r[0]) for r in c.execute('SELECT payload FROM watch_events ORDER BY rowid')]
                for event in items:
                    if event['status'] not in ('pending', 'failed') or event.get('nextTry', 0) > time.time():
                        continue
                    with self.db.connect() as c:
                        fresh = json.loads(c.execute('SELECT payload FROM watch_events WHERE id=?', (event['id'],)).fetchone()[0])
                    if fresh['status'] not in ('pending', 'failed'):
                        continue
                    if event.get('recovery'):
                        continue
                    title = '价格采集失败' if event['kind'] == 'capture' else '价格异常提醒'
                    row = event['observation']
                    lines = ['### ' + title, f'**{event["asin"]} · {event["site"]}**']
                    lines.extend(f'{i+1}. {issue["text"]}' for i, issue in enumerate(event['issues']))
                    if row.get('offerPrice') is not None:
                        lines.append(f'挂价：{row["offerPrice"]}；券后估算：{row.get("price", "待确认")}')
                    try:
                        instant = datetime.fromisoformat(row['sourceTime'].replace('Z', '+00:00'))
                        lines.append('检查时间：' + instant.astimezone(BJ).strftime('%m/%d %H:%M') + ' 北京时间')
                        task = {'asin': event['asin'], 'site': event['site']}
                        lines.append('站点日期：' + self.local_day(task, instant))
                    except (ValueError, TypeError, KeyError):
                        pass
                    try:
                        send_signed(self.credentials(), title, '\n\n'.join(lines))
                        event.update(status='sent', sentAt=utcnow().isoformat(), error=None)
                    except Exception as exc:
                        event.update(status='failed', error=str(exc)[:300], nextTry=time.time()+min(3600, 60 * 2 ** min(event['attempts'], 6)))
                    event['attempts'] += 1
                    with self.db.lock, self.db.connect() as c:
                        latest = json.loads(c.execute('SELECT payload FROM watch_events WHERE id=?', (event['id'],)).fetchone()[0])
                        if latest['status'] != 'superseded':
                            c.execute('UPDATE watch_events SET payload=? WHERE id=?', (json.dumps(event, ensure_ascii=False), event['id']))
                    if event['status'] == 'failed':
                        break
            finally:
                self.sending = False
        threading.Thread(target=run, daemon=True).start()

    def run_due(self):
        # Price monitoring is performed by Automation.run_due's shared capture.
        self.flush()
        return []

    def dispatch(self, action, data):
        with self.lock:
            if action == 'status':
                return self.status()
            if action == 'configure':
                return self.configure(data)
            if action == 'test':
                return self.test()
            if action == 'monitor-save':
                return self.save_monitor(data)
            if action == 'monitor-toggle':
                key = str(data.get('id', ''))
                if key.startswith('plan:'):
                    muted = set(self.get('mutedPlans', []))
                    muted.discard(key) if data.get('enabled') else muted.add(key)
                    self.put('mutedPlans', sorted(muted))
                else:
                    items = self.get('monitors', [])
                    for m in items:
                        if m['id'] == key:
                            m['enabled'] = bool(data.get('enabled'))
                    self.put('monitors', items)
                return self.status()
            if action == 'run':
                task = self.auto.task(data.get('id'))
                if not task['enabled']:
                    raise ValueError('任务已暂停，请先恢复每日采集任务。')
                return self.auto.start('capture', task, task['id'])
        raise ValueError('通知操作不存在。')
