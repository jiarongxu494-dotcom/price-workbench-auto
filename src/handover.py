"""Portable business data: no accounts, robot credentials or browser profiles."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from zipfile import ZipFile, ZIP_DEFLATED
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
import time
import uuid

FORMAT = 'price-workbench-handover'
SEED_NAME = 'handover-data.zip'
SECRET_KEYS = {'webhook', 'secret', 'token', 'accesstoken', 'access_token', 'password',
               'cookies', 'cookie', 'authorization', 'clientsecret', 'client_secret'}
TABLES = {'workspace', 'requests', 'auto_config', 'auto_tasks', 'auto_jobs', 'auto_snapshots',
          'auto_sales_snapshots', 'auto_slots', 'watch_state', 'watch_events'}
README = '''价格工作台 · 完整交接包

1. 请先将整个 ZIP 解压到文件夹，再双击 Start.exe。
2. 第一次启动自动恢复随包数据，无需手动导入。电脑已有数据时可选择保留或替换；替换前自动备份。
3. 价格、销量、活动、ASIN、店铺、设置和历史截图均保存在本机，各人的修改相互独立。
4. 数据位置：%LOCALAPPDATA%\\TOPDON\\PriceWorkbenchAuto\\；工作台左下角也可查看。
5. 采集任务随包保留并暂停。需要自动采集时，在“导入 / 每日采集”登录自己的中台与领星账号，再开始任务。
6. 钉钉机器人需填写接收人自己的 Webhook 和加签密钥。交接包不带发送者账号登录态及机器人凭据。

支持 Windows 10/11 64 位。查看、编辑及计算无需安装 Python、Node 或 GitHub。
自动采集需要网络、Edge 和相应业务权限；定时执行时电脑须开机并登录 Windows。
'''


def digest(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def clean(value):
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items() if key.lower() not in SECRET_KEYS}
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, str):
        if re.match(r'^(?:[a-zA-Z]:[\\/]|\\\\)', value):
            return ''
        value = re.sub(r'https://oapi\.dingtalk\.com/robot/send\?[^\s"<>]+', '[机器人凭据已移除]', value)
        value = re.sub(r'SEC[a-fA-F0-9]{32,}', '[加签密钥已移除]', value)
        return re.sub(r'[a-zA-Z]:\\[^\s"<>\r\n]+', '[原电脑路径]', value)
    return value


def sanitize_database(path):
    """Work only on an SQLite backup; wipe execution queues and machine settings."""
    with closing(sqlite3.connect(path)) as conn:
        available = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in available - TABLES:
            if table.startswith('sqlite_'):
                continue
            raise ValueError('发现未识别的数据表，请更新交接导出程序：' + table)
        for table in ('requests', 'auto_slots', 'watch_events'):
            if table in available:
                conn.execute('DELETE FROM ' + table)
        for table in ('auto_tasks', 'auto_jobs', 'auto_snapshots', 'auto_sales_snapshots', 'auto_config', 'watch_state'):
            if table not in available:
                continue
            for key, raw in list(conn.execute('SELECT id,payload FROM ' + table)):
                value = clean(json.loads(raw))
                if table == 'auto_config':
                    if key == 'settings':
                        value = {k: value[k] for k in ('priceTimes', 'salesTimes', 'loginUrl', 'scheduleVersion') if k in value}
                        value.update(downloadDir='', browser='msedge', browserProfile='', browserExecutable='')
                    elif key != 'storeSwitches':
                        conn.execute('DELETE FROM auto_config WHERE id=?', (key,))
                        continue
                elif table == 'auto_tasks':
                    value['handoverWasEnabled'] = bool(value.get('enabled'))
                    value['enabled'] = False
                elif table == 'auto_jobs' and value.get('status') in ('queued', 'running', 'preview', 'paused', 'pausing'):
                    value.update(status='outdated', stage='交接历史，请重新执行', progress=100)
                elif table == 'watch_state':
                    if key == 'settings':
                        value = {'tested': False, 'enabled': False}
                    elif key != 'monitors':
                        conn.execute('DELETE FROM watch_state WHERE id=?', (key,))
                        continue
                conn.execute('UPDATE ' + table + ' SET payload=? WHERE id=?', (json.dumps(value, ensure_ascii=False), key))
        row = conn.execute('SELECT project FROM workspace WHERE id=1').fetchone()
        if not row:
            raise ValueError('当前工作台没有业务数据可交接。')
        project = clean(json.loads(row[0]))
        conn.execute('UPDATE workspace SET project=? WHERE id=1', (json.dumps(project, ensure_ascii=False),))
        conn.commit()
        # Physically remove wiped rows from the exported database pages.
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('VACUUM')
        if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('交接数据校验失败。')
        counts = {table: conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                  for table in ('auto_tasks', 'auto_snapshots', 'auto_jobs', 'auto_sales_snapshots') if table in available}
        revision = conn.execute('SELECT revision FROM workspace WHERE id=1').fetchone()[0]
    return {'revision': revision, 'counts': counts,
            'projectSha256': hashlib.sha256(json.dumps(project, ensure_ascii=False, sort_keys=True).encode()).hexdigest()}


def create_seed(database, destination):
    """Use SQLite online backup so WAL writes are included consistently."""
    with tempfile.TemporaryDirectory(prefix='price-handover-') as temporary:
        stage = Path(temporary)
        target = stage / 'price_workbench.sqlite'
        with database.lock, database.connect() as source, closing(sqlite3.connect(target)) as saved:
            source.backup(saved)
        summary = sanitize_database(target)
        with closing(sqlite3.connect(target)) as conn:
            job_ids = [row[0] for row in conn.execute('SELECT id FROM auto_jobs')]
        files = {'price_workbench.sqlite': digest(target)}
        with ZipFile(destination, 'w', ZIP_DEFLATED) as package:
            package.write(target, 'price_workbench.sqlite')
            image_count = result_count = 0
            for job_id in job_ids:
                if not re.fullmatch(r'[a-f0-9]{32}', job_id):
                    continue
                folder = database.directory / 'jobs' / job_id
                if not folder.is_dir() or folder.is_symlink():
                    continue
                for source in sorted(folder.iterdir()):
                    if source.is_symlink() or not source.is_file():
                        continue
                    if not re.fullmatch(r'(?:amazon|failed|lingxing-failed|lingxing-sales|erp-range-\d{3})\.png|result\.json', source.name):
                        continue
                    name = 'jobs/' + job_id + '/' + source.name
                    if source.name == 'result.json':
                        try:
                            data = json.dumps(clean(json.loads(source.read_text('utf8'))), ensure_ascii=False).encode()
                        except (ValueError, OSError):
                            continue
                        result_count += 1
                    else:
                        data = source.read_bytes()
                        image_count += 1
                    files[name] = hashlib.sha256(data).hexdigest()
                    package.writestr(name, data)
            metadata = {'format': FORMAT, 'version': 1, 'id': uuid.uuid4().hex,
                        'exportedAt': datetime.now(timezone.utc).isoformat(), **summary,
                        'images': image_count, 'results': result_count, 'files': files,
                        'tasksPaused': True, 'credentialsIncluded': False}
            package.writestr('handover.json', json.dumps(metadata, ensure_ascii=False, indent=2))
    return metadata


def find_installer(root, directory):
    candidates = [Path(root).parent.parent / 'Start.exe',
                  Path(directory) / 'handover-template' / 'Start.exe', Path(root) / 'Start.exe']
    for path in candidates:
        if path.is_file() and path.stat().st_size > 1024 * 1024:
            return path
    raise ValueError('请先双击本版 Start.exe 更新本机程序，再导出交接包。')


def create_package(database, root, destination, installer=None):
    installer = Path(installer) if installer else find_installer(root, database.directory)
    with tempfile.TemporaryDirectory(prefix='price-package-') as temporary:
        seed = Path(temporary) / SEED_NAME
        metadata = create_seed(database, seed)
        with ZipFile(destination, 'w', ZIP_DEFLATED) as package:
            package.write(installer, 'Start.exe')
            package.write(seed, SEED_NAME)
            package.writestr('使用说明.txt', README.encode('utf-8-sig'))
    return metadata


def inspect_seed(path):
    with ZipFile(path) as package:
        names = package.namelist()
        if len(names) != len(set(names)) or 'handover.json' not in names or len(names) > 20000:
            raise ValueError('交接数据目录无效。')
        metadata = json.loads(package.read('handover.json'))
        if metadata.get('format') != FORMAT or metadata.get('version') != 1 or not re.fullmatch(r'[a-f0-9]{32}', metadata.get('id', '')):
            raise ValueError('交接数据版本无效。')
        if set(names) != {'handover.json', *metadata['files']} or 'price_workbench.sqlite' not in names:
            raise ValueError('交接数据缺失或包含未知文件。')
        if sum(item.file_size for item in package.infolist()) > 2 * 1024**3:
            raise ValueError('交接数据超过支持的大小。')
        for name, expected in metadata['files'].items():
            relative = PurePosixPath(name)
            if relative.is_absolute() or '..' in relative.parts or '\\' in name or ':' in name:
                raise ValueError('交接数据文件路径无效。')
            if name != 'price_workbench.sqlite' and not re.fullmatch(r'jobs/[a-f0-9]{32}/(?:amazon\.png|failed\.png|lingxing-failed\.png|lingxing-sales\.png|erp-range-\d{3}\.png|result\.json)', name):
                raise ValueError('交接数据包含不支持的文件。')
            if hashlib.sha256(package.read(name)).hexdigest() != expected:
                raise ValueError('交接数据校验失败：' + name)
    return metadata


def restore_seed(seed, directory, metadata):
    """Caller stops the service first. Existing DB is backed up before replacement."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / 'price_workbench.sqlite'
    with tempfile.TemporaryDirectory(prefix='.handover-', dir=directory) as temporary:
        stage = Path(temporary)
        with ZipFile(seed) as package:
            for name in metadata['files']:
                path = stage.joinpath(*PurePosixPath(name).parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(package.read(name))
        candidate = stage / 'price_workbench.sqlite'
        with closing(sqlite3.connect(candidate)) as conn, conn:
            if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok' or not conn.execute('SELECT 1 FROM workspace WHERE id=1').fetchone():
                raise ValueError('交接数据库校验失败。')
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'auto_config' in tables:
                row = conn.execute("SELECT payload FROM auto_config WHERE id='settings'").fetchone()
                if row:
                    settings = json.loads(row[0]); now = datetime.now(timezone.utc).isoformat()
                    settings.update(priceEffectiveAt=now, salesEffectiveAt=now)
                    conn.execute("UPDATE auto_config SET payload=? WHERE id='settings'", (json.dumps(settings),))
        if target.exists():
            backup = directory / 'backups' / ('price_' + datetime.now(timezone.utc).strftime('%Y-%m-%d') + '_before-restore_' + uuid.uuid4().hex[:8] + '.sqlite')
            backup.parent.mkdir(exist_ok=True)
            copied = False
            for _ in range(60):
                try:
                    with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as old, closing(sqlite3.connect(backup)) as saved:
                        old.backup(saved)
                    copied = True
                    break
                except (OSError, sqlite3.Error):
                    time.sleep(.25)
            if not copied:
                raise RuntimeError('原电脑数据库仍在释放中，请稍后重试交接。')
        # Stage and copy evidence before switching the DB. Existing evidence is kept.
        jobs = stage / 'jobs'
        if jobs.exists():
            shutil.copytree(jobs, directory / 'jobs', dirs_exist_ok=True)
        for suffix in ('-wal', '-shm'):
            for attempt in range(60):
                try:
                    Path(str(target) + suffix).unlink(missing_ok=True)
                    break
                except PermissionError:
                    if attempt == 59:
                        raise RuntimeError('原电脑数据库仍在释放中，请稍后重新启动。')
                    time.sleep(.25)
        replaced = False
        for _ in range(60):
            try:
                candidate.replace(target)
                replaced = True
                break
            except OSError:
                time.sleep(.25)
        if not replaced:
            raise RuntimeError('原电脑数据库仍在释放中，请稍后重试交接。')
    receipt = {'id': metadata['id'], 'decision': 'imported', 'importedAt': datetime.now(timezone.utc).isoformat()}
    remember_seed(directory, receipt)
    return receipt


def remember_seed(directory, receipt):
    path = Path(directory) / 'handover-receipts.json'
    try:
        receipts = json.loads(path.read_text('utf8'))
    except (ValueError, OSError):
        receipts = {}
    receipts[receipt['id']] = receipt
    path.write_text(json.dumps(receipts, ensure_ascii=False, indent=2), encoding='utf8')


def known_seed(directory, bundle_id):
    try:
        return bundle_id in json.loads((Path(directory) / 'handover-receipts.json').read_text('utf8'))
    except (ValueError, OSError):
        return False
