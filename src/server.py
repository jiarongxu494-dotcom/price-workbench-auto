"""Independent automatic edition. Serves only on loopback port 8770."""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
import tempfile
from handover import create_package
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen, Request
from storage import Database, Handler, CLIENT, MAX_BYTES, Conflict
from automation import Automation
from evidence import snapshot_image, query_image

BUILD = '2026.12.18-handover-r3'


class AutoHandler(Handler):
    def do_GET(self):
        if urlsplit(self.path).path == '/alerts' and self.allowed():
            page = self.server.root / 'alert-setup.html'
            raw = page.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'self' https://jiarongxu494-dotcom.github.io http://127.0.0.1:* http://localhost:*; form-action 'self'")
            self.end_headers()
            self.wfile.write(raw)
            return
        if urlsplit(self.path).path == '/health' and self.allowed():
            return self.reply(200, {'ok': True, 'service': 'price-workbench-auto', 'version': 1,
                                    'build': BUILD, 'root': str(self.server.root), 'pid': os.getpid()})
        return super().do_GET()

    def do_POST(self):
        route = urlsplit(self.path).path
        if route == '/api/handover/export':
            try:
                if not self.allowed() or self.headers.get('X-Price-Client') != CLIENT:
                    return self.reply(403, {'ok': False, 'message': '工作台请求校验失败。'})
                database = self.server.databases['main']
                with tempfile.NamedTemporaryFile(prefix='price-handover-', suffix='.zip', delete=False) as handle:
                    destination = Path(handle.name)
                try:
                    summary = create_package(database, self.server.root, destination)
                    data = destination.read_bytes()
                finally:
                    destination.unlink(missing_ok=True)
                self.send_response(200)
                self.send_header('Content-Type', 'application/zip')
                self.send_header('Content-Disposition', 'attachment; filename="price-workbench-handover.zip"')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            except (ValueError, OSError) as exc:
                return self.reply(400, {'ok': False, 'message': str(exc)})
            except Exception:
                return self.reply(500, {'ok': False, 'message': '交接包生成失败，请稍后重试。'})
        if route.startswith('/api/watch/'):
            try:
                port = self.server.server_address[1]
                if (not self.allowed() or self.headers.get('X-Price-Client') != CLIENT
                        or self.headers.get('Origin') not in (None, f'http://127.0.0.1:{port}', f'http://localhost:{port}')
                        or self.headers.get('Sec-Fetch-Site') not in (None, 'same-origin')):
                    return self.reply(403, {'ok':False, 'message':'机器人配置仅可在本机通知页面操作。'})
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size < 16384:
                    raise ValueError('通知请求大小无效。')
                data = json.loads(self.rfile.read(size))
                value = self.server.automation.watch.dispatch(route.removeprefix('/api/watch/'), data)
                if route == '/api/watch/configure':
                    self.server.automation.write_schedule_times(self.server.automation.config())
                    saved = self.server.automation.directory / 'schedule-status.json'
                    if saved.exists() and json.loads(saved.read_text('utf-8-sig')).get('installed'):
                        self.server.automation.register_schedule()
                return self.reply(200, {'ok':True,'result':value})
            except (ValueError, KeyError, TypeError) as exc:
                return self.reply(400, {'ok':False,'message':str(exc)})
            except Exception:
                return self.reply(500, {'ok':False,'message':'本机通知配置失败，请稍后重试。'})
        if not route.startswith('/api/auto/'):
            return super().do_POST()
        try:
            if not self.allowed() or self.headers.get('X-Price-Client') != CLIENT:
                return self.reply(403, {'ok': False, 'message': '自动版请求校验失败。'})
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= MAX_BYTES:
                raise ValueError('请求大小无效。')
            data = json.loads(self.rfile.read(size))
            if data.get('space', 'main') != 'main':
                raise ValueError('示例和分享空间不执行自动任务。')
            action = route.removeprefix('/api/auto/')
            with self.server.lifecycle_lock:
                if self.server.stopping.is_set():
                    raise ValueError('组件正在更新，请稍后重试。')
                if action == 'shutdown':
                    if data.get('pid') != os.getpid():
                        raise ValueError('组件进程已经变化，请重新检查。')
                    if any(job.get('status') in ('queued', 'running') for job in self.server.automation.list_json('auto_jobs')):
                        raise ValueError('正在导入或抓价，请等待任务完成后重试。')
                    self.server.stopping.set()
                    value = {'stopping': True}
                elif action in ('snapshot-image', 'query-image'):
                    if action == 'query-image':
                        image, mime = query_image(self.server.automation, data.get('id'), data.get('index'), data.get('thumbnail', True) is not False)
                    else:
                        image, mime = snapshot_image(self.server.automation, data.get('id'), data.get('thumbnail', True) is not False)
                    self.send_response(200)
                    self.send_header('Content-Type', mime)
                    self.send_header('Content-Length', str(len(image)))
                    self.end_headers()
                    self.wfile.write(image)
                    return
                elif action == 'register':
                    self.server.automation.register_schedule()
                    value = self.server.automation.status()
                else:
                    value = self.server.automation.dispatch(action, data)
            self.reply(200, {'ok': True, 'result': value})
            if action == 'shutdown':
                threading.Thread(target=self.server.shutdown, daemon=True).start()
        except Conflict as exc:
            self.reply(409, {'ok': False, 'message': str(exc), 'conflict': True})
        except (ValueError, KeyError, TypeError) as exc:
            self.reply(400, {'ok': False, 'message': str(exc)})
        except Exception as exc:
            self.reply(500, {'ok': False, 'message': '自动化操作失败：' + str(exc)})


class AutoServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, root, directory):
        self.root = Path(root).resolve()
        self.lifecycle_lock = threading.RLock()
        self.stopping = threading.Event()
        self.databases = {'main': Database(directory), 'demo': Database(Path(directory) / 'demo')}
        self.automation = Automation(self.databases['main'], root)
        self.automation.write_schedule_times(self.automation.config())
        super().__init__(address, AutoHandler)

    def background(self):
        while not self.stopping.is_set():
            try:
                with self.lifecycle_lock:
                    if self.stopping.is_set():
                        return
                    self.databases['main'].daily()
                    self.automation.run_due()
            except Exception as exc:
                (self.databases['main'].directory / 'background-error.txt').write_text(str(exc), encoding='utf-8')
            self.stopping.wait(30)


def migrate_once(directory):
    """Copy an existing personal tool using SQLite backup, never modify its files."""
    target = directory / 'price_workbench.sqlite'
    if target.exists():
        return
    source = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'TOPDON' / 'PriceWorkbench' / 'price_workbench.sqlite'
    if not source.is_file():
        return
    directory.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as old, sqlite3.connect(target) as new:
        old.backup(new)
    (directory / 'copied-from-tool.txt').write_text('首次启动时从工具版复制项目；原数据库未修改。\n' + str(source), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8770)
    parser.add_argument('--root')
    parser.add_argument('--data-dir')
    parser.add_argument('--run-due', action='store_true')
    parser.add_argument('--open', action='store_true')
    args = parser.parse_args()
    root = Path(args.root) if args.root else Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).parent
    directory = Path(args.data_dir) if args.data_dir else Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'TOPDON' / 'PriceWorkbenchAuto'
    if not args.data_dir:
        migrate_once(directory)
    try:
        with urlopen(f'http://127.0.0.1:{args.port}/health', timeout=1) as response:
            health = json.load(response)
        if health.get('service') != 'price-workbench-auto':
            raise RuntimeError('自动版端口被其他程序占用。')
        if args.run_due:
            payload = json.dumps({'space': 'main'}).encode()
            request = Request(f'http://127.0.0.1:{args.port}/api/auto/run-due', data=payload,
                              headers={'Content-Type': 'application/json', 'X-Price-Client': CLIENT})
            with urlopen(request, timeout=10) as response:
                response.read()
        if args.open:
            webbrowser.open(f'http://127.0.0.1:{args.port}/')
        return
    except OSError:
        pass
    server = AutoServer(('127.0.0.1', args.port), root, directory)
    threading.Thread(target=server.background, daemon=True).start()
    if args.open:
        webbrowser.open(f'http://127.0.0.1:{args.port}/')
    server.serve_forever()
    server.server_close()


if __name__ == '__main__':
    main()



