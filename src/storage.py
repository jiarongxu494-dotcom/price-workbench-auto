"""Loopback-only durable price workbench. No third-party runtime dependencies."""
import argparse, json, os, re, sqlite3, sys, threading, time, uuid, webbrowser
from contextlib import contextmanager, closing
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

MAX_BYTES=10*1024*1024
CLIENT='price-desktop-workbench'
STAMP=lambda:datetime.now(timezone.utc).isoformat()
DAY=lambda:datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d')
BACKUP_NAME=re.compile(r'^price_\d{4}-\d{2}-\d{2}_(daily|manual|before-restore)_[a-f0-9]{8}\.sqlite$')

class Conflict(Exception):pass

def validate_project(project):
    if not isinstance(project,dict) or project.get('format')!='price-local-project' or project.get('version')!=1:
        raise ValueError('项目格式不正确。')
    state=project.get('state')
    if not isinstance(state,dict) or state.get('version')!=1:raise ValueError('数据版本不正确。')
    if not isinstance(state.get('added',[]),list) or not isinstance(state.get('patches',{}),dict):raise ValueError('数据结构不正确。')
    if not isinstance(project.get('proposals',[]),list):raise ValueError('活动方案格式不正确。')
    if 'salesDaily' in state:
        from sales import validate_sales
        validate_sales(state['salesDaily'])
    if len(json.dumps(project,ensure_ascii=False).encode('utf-8'))>MAX_BYTES:raise ValueError('项目超过10MB。')
    def visit(value):
        if isinstance(value,dict):
            if any(key in value for key in ('__proto__','constructor','prototype')):raise ValueError('项目包含不支持的字段。')
            for child in value.values():visit(child)
        elif isinstance(value,list):
            for child in value:visit(child)
    visit(project)

class Database:
    def __init__(self,directory):
        self.directory=Path(directory).resolve();self.directory.mkdir(parents=True,exist_ok=True)
        self.filename=self.directory/'price_workbench.sqlite'
        self.backup_dir=self.directory/'backups';self.backup_dir.mkdir(exist_ok=True)
        self.lock=threading.RLock();self.warning=''
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL');db.execute('CREATE TABLE IF NOT EXISTS workspace(id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL,project TEXT NOT NULL,updated_at TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY,result TEXT NOT NULL)')
            if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise RuntimeError('电脑数据库校验失败，请从备份恢复。')
    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.filename,timeout=10)
        try:
            db.execute('PRAGMA synchronous=FULL')
            with db:yield db
        finally:db.close()
    def load(self):
        with self.lock,self.connect() as db:
            row=db.execute('SELECT revision,project,updated_at FROM workspace WHERE id=1').fetchone()
        return {'revision':row[0] if row else 0,'project':json.loads(row[1]) if row else None,'savedAt':row[2] if row else None}
    def status(self):
        return {'databasePath':str(self.filename),'backupPath':str(self.backup_dir),'warning':self.warning,'revision':self.load()['revision']}
    def create_backup(self,kind='manual'):
        with self.lock:
            if not self.load()['project']:return None
            name=f'price_{DAY()}_{kind}_{uuid.uuid4().hex[:8]}.sqlite'
            target=self.backup_dir/name;temp=target.with_suffix('.tmp')
            try:
                with self.connect() as db,closing(sqlite3.connect(temp)) as dest:db.backup(dest)
                temp.replace(target);self.warning='';return {'name':name,'savedAt':STAMP()}
            finally:
                if temp.exists():temp.unlink()
    def daily(self):
        with self.lock:
            if not self.load()['project']:return
            if not list(self.backup_dir.glob(f'price_{DAY()}_daily_*.sqlite')):
                try:self.create_backup('daily')
                except Exception as exc:self.warning='数据库已保存，但每日备份失败：'+str(exc)
    def save(self,project,expected,request_id):
        validate_project(project)
        if not isinstance(expected,int) or not isinstance(request_id,str) or not request_id or len(request_id)>80:raise ValueError('保存版本信息不正确。')
        with self.lock,self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old_request=db.execute('SELECT result FROM requests WHERE id=?',(request_id,)).fetchone()
            if old_request:return json.loads(old_request[0])
            row=db.execute('SELECT revision FROM workspace WHERE id=1').fetchone();revision=row[0] if row else 0
            if revision!=expected:raise Conflict('另一窗口已经保存了更新。当前修改已保留，请先导出备份并重新读取电脑数据。')
            saved_at=STAMP();project={**project,'savedAt':saved_at}
            db.execute('INSERT INTO workspace VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,project=excluded.project,updated_at=excluded.updated_at',(revision+1,json.dumps(project,ensure_ascii=False),saved_at))
            result={'revision':revision+1,'savedAt':saved_at}
            db.execute('INSERT INTO requests VALUES(?,?)',(request_id,json.dumps(result)));db.commit()
        self.daily();return {**self.status(),**result}
    def backups(self):
        return sorted([{'name':p.name,'bytes':p.stat().st_size,'savedAt':datetime.fromtimestamp(p.stat().st_mtime,timezone.utc).isoformat()} for p in self.backup_dir.glob('*.sqlite') if BACKUP_NAME.fullmatch(p.name)],key=lambda x:x['savedAt'],reverse=True)
    def restore(self,name,expected):
        if not isinstance(name,str) or not BACKUP_NAME.fullmatch(name):raise ValueError('备份名称不正确。')
        backup=self.backup_dir/name
        if not backup.is_file():raise ValueError('没有找到备份。')
        with self.lock:
            if expected!=self.load()['revision']:raise Conflict('数据已经变化，请重新打开备份列表。')
            with closing(sqlite3.connect(f'{backup.as_uri()}?mode=ro',uri=True)) as db:
                if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('备份校验失败。')
                row=db.execute('SELECT project FROM workspace WHERE id=1').fetchone()
                if not row:raise ValueError('备份没有项目数据。')
                project=json.loads(row[0]);validate_project(project)
            self.create_backup('before-restore')
            return self.save(project,expected,'restore-'+uuid.uuid4().hex)

class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,root,directory):
        self.root=Path(root).resolve();self.databases={'main':Database(directory),'demo':Database(Path(directory)/'demo')}
        super().__init__(address,Handler)
    def daily_loop(self):
        while True:
            for db in self.databases.values():
                try:db.daily()
                except Exception:pass
            time.sleep(60)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def allowed(self):
        port=self.server.server_address[1]
        if self.headers.get('Host') not in (f'127.0.0.1:{port}',f'localhost:{port}'):return False
        origin=self.headers.get('Origin')
        return not origin or origin=='null' or origin=='https://jiarongxu494-dotcom.github.io' or re.fullmatch(r'http://(127\.0\.0\.1|localhost):\d+',origin)
    def end_headers(self):
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
        if self.allowed():
            self.send_header('Access-Control-Allow-Origin',self.headers.get('Origin') or '*')
            self.send_header('Vary','Origin');self.send_header('Access-Control-Allow-Methods','GET, POST, OPTIONS')
            self.send_header('Access-Control-Allow-Headers','Content-Type, X-Price-Client');self.send_header('Access-Control-Allow-Private-Network','true')
        super().end_headers()
    def reply(self,status,payload):
        data=json.dumps(payload,ensure_ascii=False).encode('utf-8');self.send_response(status)
        self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    def do_OPTIONS(self):
        if not self.allowed():return self.reply(403,{'ok':False,'message':'仅允许本机或已配置的工作台网页访问。'})
        self.send_response(204);self.end_headers()
    def do_GET(self):
        if not self.allowed():return self.reply(403,{'ok':False,'message':'来源不允许。'})
        route=urlsplit(self.path).path
        if route=='/health':return self.reply(200,{'ok':True,'service':CLIENT,'version':1,'pid':os.getpid()})
        names={'/':'index.html','/index.html':'index.html','/demo.html':'demo.html','/share-demo.html':'share-demo.html'}
        if route not in names:return self.reply(404,{'ok':False,'message':'页面不存在。'})
        file=self.server.root/names[route]
        if not file.is_file():return self.reply(404,{'ok':False,'message':'请将网页与本机后台放在同一文件夹。'})
        data=file.read_bytes();self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    def do_POST(self):
        try:
            if not self.allowed() or self.headers.get('X-Price-Client')!=CLIENT:return self.reply(403,{'ok':False,'message':'工作台请求校验失败。'})
            size=int(self.headers.get('Content-Length','0'))
            if size<=0 or size>MAX_BYTES:return self.reply(413,{'ok':False,'message':'请求大小无效。'})
            data=json.loads(self.rfile.read(size));space=data.get('space','main')
            if space not in self.server.databases:raise ValueError('工作空间无效。')
            db=self.server.databases[space];route=urlsplit(self.path).path
            if route=='/api/load':
                with db.lock:db.daily();result={**db.load(),**db.status()}
            elif route=='/api/save':result=db.save(data.get('project'),data.get('expectedRevision'),data.get('requestId'))
            elif route=='/api/backups':result={'items':db.backups(),**db.status()}
            elif route=='/api/backup':result={'backup':db.create_backup(),**db.status()}
            elif route=='/api/restore':result=db.restore(data.get('name'),data.get('expectedRevision'))
            else:return self.reply(404,{'ok':False,'message':'操作不存在。'})
            self.reply(200,{'ok':True,'result':result})
        except Conflict as exc:self.reply(409,{'ok':False,'message':str(exc),'conflict':True})
        except (ValueError,TypeError,KeyError,RecursionError) as exc:self.reply(400,{'ok':False,'message':str(exc)})
        except Exception as exc:self.reply(500,{'ok':False,'message':'电脑数据库操作失败：'+str(exc)})

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--port',type=int,default=8768);parser.add_argument('--data-dir');parser.add_argument('--root');parser.add_argument('--open',action='store_true');args=parser.parse_args()
    root=Path(args.root) if args.root else Path(sys.executable).parent if getattr(sys,'frozen',False) else Path(__file__).parent
    directory=Path(args.data_dir) if args.data_dir else Path(os.environ.get('LOCALAPPDATA',str(Path.home()/'.local/share')))/'TOPDON'/'PriceWorkbench'
    try:server=Server(('127.0.0.1',args.port),root,directory)
    except OSError:
        try:
            with urlopen(f'http://127.0.0.1:{args.port}/health',timeout=2) as response:health=json.load(response)
            if health.get('service')!=CLIENT:raise RuntimeError('端口被其他程序占用。')
            if args.open:webbrowser.open(f'http://127.0.0.1:{args.port}/')
            return
        except (URLError,RuntimeError):raise RuntimeError('本机服务端口被其他程序占用。')
    threading.Thread(target=server.daily_loop,daemon=True).start()
    if args.open:webbrowser.open(f'http://127.0.0.1:{args.port}/')
    server.serve_forever()

if __name__=='__main__':main()
