"""Native, offline, per-user deployment. Contains no developer-machine paths."""
import argparse
import base64
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import traceback
import uuid
from contextlib import closing
import webbrowser
import winreg
from urllib.request import build_opener, ProxyHandler, Request
from zipfile import ZipFile
if getattr(sys, '_MEIPASS', None):
    sys.path.insert(0, str(Path(sys._MEIPASS)))
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent / 'app'))
from handover import SEED_NAME, inspect_seed, known_seed, restore_seed, remember_seed

VERSION = '2026.12.18-handover-r1'
CLIENT = 'price-desktop-workbench'
HTTP = build_opener(ProxyHandler({}))
HIDDEN = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def filesystem_path(file):
    """Handle deep extraction paths even when Windows long-path policy is disabled."""
    value = str(Path(file).absolute())
    if os.name == 'nt' and not value.startswith('\\\\?\\'):
        value = '\\\\?\\UNC\\' + value[2:] if value.startswith('\\\\') else '\\\\?\\' + value
    return Path(value)


def api(port, route, data=None):
    request = Request(f'http://127.0.0.1:{port}/{route}',
                      data=None if data is None else json.dumps({'space': 'main', **data}).encode(),
                      headers={'Content-Type': 'application/json', 'X-Price-Client': CLIENT})
    with HTTP.open(request, timeout=3) as response:
        result = json.load(response)
    return result.get('result', result)


def health(port):
    try:
        return api(port, 'health')
    except (OSError, ValueError):
        with socket.socket() as probe:
            if probe.connect_ex(('127.0.0.1', port)) == 0:
                raise RuntimeError(f'端口 {port} 已被其他程序占用，请关闭占用程序后重试。')
        return None


def install_payload(bundle, app_base):
    metadata = json.loads((bundle / 'release.json').read_text(encoding='utf-8'))
    if metadata.get('version') != VERSION:
        raise RuntimeError('启动程序和安装文件版本不一致，请重新下载。')
    archive = bundle / 'payload.zip'
    if hashlib.sha256(archive.read_bytes()).hexdigest() != metadata['payloadSha256']:
        raise RuntimeError('安装文件不完整，请重新下载完整启动程序。')
    destination = app_base / 'versions' / VERSION
    pointer = app_base / 'current-version.json'
    try:
        active = Path(json.loads(pointer.read_text(encoding='utf-8'))['root']).resolve()
        if active.parent == (app_base / 'versions').resolve() and active.name.startswith(VERSION):
            destination = active
    except (OSError, ValueError, KeyError):
        pass
    if destination.is_dir() and all(filesystem_path(destination / name).is_file() and
            hashlib.sha256(filesystem_path(destination / name).read_bytes()).hexdigest() == digest
            for name, digest in metadata['files'].items()):
        return destination
    # A damaged installed version gets a fresh directory; never overwrite a running EXE.
    if destination.exists():
        destination = destination.with_name(VERSION + '-' + uuid.uuid4().hex[:8])
    stage = app_base / 'versions' / ('staging-' + uuid.uuid4().hex)
    stage.mkdir(parents=True)
    try:
        with ZipFile(archive) as package:
            if set(package.namelist()) != set(metadata['files']):
                raise RuntimeError('安装文件目录校验失败。')
            for name, digest in metadata['files'].items():
                relative = PurePosixPath(name)
                if relative.is_absolute() or '..' in relative.parts or '\\' in name or ':' in name:
                    raise RuntimeError('安装文件路径无效。')
                data = package.read(name)
                if hashlib.sha256(data).hexdigest() != digest:
                    raise RuntimeError('安装文件校验失败：' + name)
                target = stage.joinpath(*relative.parts)
                filesystem_path(target.parent).mkdir(parents=True, exist_ok=True)
                filesystem_path(target).write_bytes(data)
        for attempt in range(20):
            try:
                stage.rename(destination)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(.25)
        pointer.write_text(json.dumps({'root': str(destination)}), encoding='utf-8')
    except Exception:
        # Only remove the newly created staging directory under our installation root.
        if stage.resolve().parent == (app_base / 'versions').resolve():
            shutil.rmtree(filesystem_path(stage), ignore_errors=True)
        raise
    return destination


def process_path(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise RuntimeError('无法检查旧版本程序，请关闭旧价格工作台后重试。')
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return Path(buffer.value).resolve()
    finally:
        kernel.CloseHandle(handle)


def backup_data(directory):
    source = directory / 'price_workbench.sqlite'
    if not source.is_file():
        return
    folder = directory / 'backups'
    folder.mkdir(parents=True, exist_ok=True)
    day = time.strftime('%Y-%m-%d', time.gmtime(time.time() + 8 * 3600))
    backup = folder / f'price_{day}_manual_{uuid.uuid4().hex[:8]}.sqlite'
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as old, closing(sqlite3.connect(backup)) as new:
        old.backup(new)


def handover_choice(directory, policy='ask'):
    folders = [Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).parent]
    if getattr(sys, '_MEIPASS', None):
        folders.append(Path(sys._MEIPASS))
    seed = next((folder / SEED_NAME for folder in folders if (folder / SEED_NAME).is_file()), None)
    if seed is None:
        return None
    metadata = inspect_seed(seed)
    if known_seed(directory, metadata['id']):
        return None
    target = directory / 'price_workbench.sqlite'
    has_data = False
    if target.exists():
        with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as db:
            has_data = db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace'").fetchone() and db.execute('SELECT 1 FROM workspace WHERE id=1').fetchone()
    if has_data:
        if policy == 'ask':
            answer = ctypes.windll.user32.MessageBoxW(None,
                '此电脑已有工作台数据。\n\n是：使用交接包数据（先自动备份本机数据）\n否：保留本机数据\n取消：退出',
                '价格工作台 · 交接数据', 0x23)
            policy = {6: 'replace', 7: 'keep', 2: 'cancel'}[answer]
        if policy == 'cancel':
            return {'cancelled': True}
        if policy == 'keep':
            remember_seed(directory, {'id': metadata['id'], 'decision': 'kept-local'})
            return None
    return {'seed': seed, 'metadata': metadata}


def replace_running(current, app_base, directory, port):
    if current.get('service') != 'price-workbench-auto':
        raise RuntimeError(f'端口 {port} 已被其他程序占用，请关闭占用程序后重试。')
    loaded = api(port, 'api/load', {})
    if Path(loaded['databasePath']).resolve() != (directory / 'price_workbench.sqlite').resolve():
        raise RuntimeError('当前端口运行着另一个价格数据库，请先关闭该工作台后重试。')
    status = api(port, 'api/auto/status', {})
    if any(job.get('status') in ('queued', 'running') for job in status['jobs']):
        raise RuntimeError('旧版本正在导入或抓价，请等待任务完成后再次双击启动。')
    pid = int(current['pid'])
    image = process_path(pid)
    if image.name.lower() != 'priceworkbenchauto.exe' or not image.is_relative_to(app_base.resolve()):
        raise RuntimeError('旧组件不在本应用安装目录内，请先关闭旧价格工作台后重试。')
    backup_data(directory)
    if current.get('build'):
        api(port, 'api/auto/shutdown', {'pid': pid})
    else:
        # Legacy releases lack graceful shutdown. Only stop the verified service image.
        subprocess.run(['taskkill.exe', '/PID', str(pid), '/T', '/F'], check=True,
                       capture_output=True, creationflags=HIDDEN)
    for _ in range(80):
        with socket.socket() as probe:
            stopped = probe.connect_ex(('127.0.0.1', port)) != 0
        if stopped:
            return
        time.sleep(.1)
    raise RuntimeError('旧组件尚未退出，请稍后再次启动。')


def optional_setup(root, app_base, directory, warnings, skip):
    if skip:
        return
    try:
        protocol_args = subprocess.list2cmdline([str(root / 'PriceWorkbenchAuto.exe'), '--root', str(root),
                                                '--data-dir', str(directory), '--open'])
        for path, name, value in (
            (r'Software\Classes\topdon-price', '', 'URL:TOPDON Price Workbench'),
            (r'Software\Classes\topdon-price', 'URL Protocol', ''),
            (r'Software\Classes\topdon-price\shell\open\command', '', protocol_args),
        ):
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    except OSError as error:
        warnings.append('网页快捷启动未注册，仍可双击桌面图标。' + str(error))
    try:
        outcome = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
            '-File', str(root / 'register_schedule.ps1'), '-Root', str(root), '-DataDir', str(directory)],
            capture_output=True, timeout=45, creationflags=HIDDEN)
        if outcome.returncode:
            raise RuntimeError(outcome.stderr.decode('utf-8', errors='replace')[-800:])
    except Exception as error:
        warnings.append('自动任务未注册；工作台仍可使用。可在“中台导入 / 自动抓价”中重试启用。' + str(error))
        # Remove stale success status so the UI cannot claim the old scheduled task is valid.
        (directory / 'schedule-status.json').unlink(missing_ok=True)
    try:
        # Desktop and Start Menu resolve through Windows known folders, including OneDrive.
        script = "$w=New-Object -ComObject WScript.Shell;"
        exe = str(root / 'PriceWorkbenchAuto.exe').replace("'", "''")
        args = subprocess.list2cmdline(['--root', str(root), '--data-dir', str(directory), '--open'])
        for folder in ("$w.SpecialFolders('Desktop')", "[Environment]::GetFolderPath('StartMenu')"):
            script += f"$s=$w.CreateShortcut((Join-Path ({folder}) 'TOPDON 价格工作台.lnk'));"
            script += f"$s.TargetPath='{exe}';$s.Arguments='{args.replace(chr(39), chr(39)*2)}';$s.WorkingDirectory='{str(root).replace(chr(39), chr(39)*2)}';$s.Save();"
        encoded = base64.b64encode(script.encode('utf-16le')).decode()
        subprocess.run(['powershell.exe', '-NoProfile', '-EncodedCommand', encoded],
                       capture_output=True, timeout=15, check=True, creationflags=HIDDEN)
    except Exception as error:
        warnings.append('桌面快捷方式未创建，仍可双击启动程序。' + str(error))


def launch(args):
    directory_base = Path(args.base_dir or os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'TOPDON'
    app_base = directory_base / 'PriceWorkbenchAutoApp'
    directory = directory_base / 'PriceWorkbenchAuto'
    app_base.mkdir(parents=True, exist_ok=True)
    directory.mkdir(parents=True, exist_ok=True)
    # Serialize simultaneous double-clicks within this Windows session and install directory.
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    mutex = kernel.CreateMutexW(None, False, 'Local\\TOPDON-Price-' + hashlib.sha256(str(app_base).encode()).hexdigest()[:24])
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:
        kernel.CloseHandle(mutex)
        return {'ok': True, 'launchInProgress': True}
    try:
        handover = handover_choice(directory, args.handover_policy)
        if handover and handover.get('cancelled'):
            return {'ok': True, 'cancelled': True}
        current = health(args.port)
        if current and current.get('service') != 'price-workbench-auto':
            raise RuntimeError(f'端口 {args.port} 已被其他程序占用，请关闭占用程序后重试。')
        bundle = Path(getattr(sys, '_MEIPASS', Path(__file__).parent))
        root = install_payload(bundle, app_base)
        if current:
            loaded = api(args.port, 'api/load', {})
            same_data = Path(loaded['databasePath']).resolve() == (directory / 'price_workbench.sqlite').resolve()
            if handover or current.get('build') != VERSION or Path(current.get('root', '.')).resolve() != root or not same_data:
                replace_running(current, app_base, directory, args.port)
                current = None
        if not current:
            if handover:
                restore_seed(handover['seed'], directory, handover['metadata'])
            source_db = directory_base / 'PriceWorkbench/price_workbench.sqlite'
            target_db = directory / 'price_workbench.sqlite'
            if not target_db.exists() and source_db.is_file():
                with closing(sqlite3.connect(source_db.as_uri() + '?mode=ro', uri=True)) as old, closing(sqlite3.connect(target_db)) as new:
                    old.backup(new)
            log = directory / 'service.log'
            with log.open('ab') as output:
                child = subprocess.Popen([str(root / 'PriceWorkbenchAuto.exe'), '--port', str(args.port),
                    '--root', str(root), '--data-dir', str(directory)], cwd=root,
                    stdin=subprocess.DEVNULL, stdout=output, stderr=output, creationflags=HIDDEN)
            for _ in range(120):
                # The server can bind between our request and the TCP probe; wait for
                # its health response rather than mistaking our own startup for a conflict.
                try:
                    current = health(args.port)
                except RuntimeError:
                    current = None
                if current and current.get('build') == VERSION:
                    break
                if child.poll() is not None:
                    raise RuntimeError('本地组件启动失败，请查看 ' + str(log))
                time.sleep(.25)
            else:
                raise RuntimeError('本地组件启动超时，请查看 ' + str(log))
        # Keep the data-free installer for later handover exports.
        if getattr(sys, 'frozen', False):
            launcher_copy = app_base / 'Start.exe'
            if Path(sys.executable).resolve() != launcher_copy.resolve():
                launcher_stage = app_base / ('Start-' + uuid.uuid4().hex + '.tmp')
                shutil.copy2(sys.executable, launcher_stage)
                launcher_stage.replace(launcher_copy)
        # Includes the install port in test pages without changing production data/config.
        url = f'http://127.0.0.1:{args.port}/'
        warnings = []
        if not args.no_open:
            if not webbrowser.open(url):
                warnings.append('浏览器未自动打开，请在浏览器输入：' + url)
        optional_setup(root, app_base, directory, warnings, args.skip_integrations)
        report = {'ok': True, 'version': VERSION, 'url': url, 'root': str(root),
                  'handoverImported': bool(handover),
                  'databasePath': str(directory / 'price_workbench.sqlite'), 'pid': current['pid'], 'warnings': warnings}
        (directory / 'installation.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        return report
    finally:
        kernel.CloseHandle(mutex)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-dir')
    parser.add_argument('--port', type=int, default=8770)
    parser.add_argument('--no-open', action='store_true')
    parser.add_argument('--skip-integrations', action='store_true')
    parser.add_argument('--result')
    parser.add_argument('--handover-policy', choices=('ask', 'keep', 'replace', 'cancel'), default='ask')
    args = parser.parse_args()
    try:
        report = launch(args)
        code = 0
    except Exception as error:
        base = Path(args.base_dir or os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'TOPDON/PriceWorkbenchAuto'
        base.mkdir(parents=True, exist_ok=True)
        diagnostic = base / 'launch-error.txt'
        diagnostic.write_text(traceback.format_exc(), encoding='utf-8')
        report = {'ok': False, 'message': str(error), 'log': str(diagnostic)}
        if not args.no_open:
            ctypes.windll.user32.MessageBoxW(None, str(error) + '\n\n诊断文件：' + str(diagnostic), '价格工作台启动失败', 0x10)
        code = 1
    if args.result:
        Path(args.result).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return code


if __name__ == '__main__':
    sys.exit(main())
