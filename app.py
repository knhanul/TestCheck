import os, sqlite3, json, threading, secrets, time, math, webbrowser
from datetime import date,datetime,timedelta
from pathlib import Path
from types import SimpleNamespace
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse,Response
from cryptography.fernet import Fernet
import base64
from connect.keys import ProviderKeyStore,InvalidInput,KeysUnavailable,KEY_ENV
from connect.feeds import MacroService,PROVIDERS,BY_ID,KST

root=Path(__file__).resolve().parent
home=Path(os.environ.get('CHECK_HOME',Path.home()/'.data-check'))
home.mkdir(mode=0o700,parents=True,exist_ok=True)
secret=home/'master.key'
if not os.environ.get(KEY_ENV):
    if not secret.exists() and not (home/'state.db').exists():
        with open(os.open(secret,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as f:f.write(Fernet.generate_key())
    if secret.exists():os.environ[KEY_ENV]=secret.read_text().strip()

class Store:
    def __init__(self):
        self.db=sqlite3.connect(home/'state.db',check_same_thread=False)
        self.db.row_factory=sqlite3.Row
        self.db.executescript((root/'schema.sql').read_text()+"""
        CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, stamp INTEGER, body TEXT);
        """)
    def tx(self):return self.db
    def query(self,*args):return [dict(x) for x in self.db.execute(*args)]
    def one(self,*args):return next(iter(self.query(*args)),None)
    def execute(self,*args):return self.db.execute(*args)
    def upsert(self,table,cols,indices,values):
        self.db.executemany(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",values)

db=Store()
keys=ProviderKeyStore(db)
svc=MacroService(SimpleNamespace(is_live=True,macro_kiwoom_live=True),keys=keys)
guard=threading.RLock()
app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
password=os.getenv('CHECK_PASSWORD','')
nuni_mode=os.getenv('CHECK_AUTH_MODE','').strip().lower().replace('-','_')=='nuni_id'
if nuni_mode:
    # 누니 ID(카카오) 로그인 — Basic 인증 팝업 없이 로그인 페이지·세션 쿠키를 쓴다.
    import nuni_auth
    nuni_auth.install(app)
else:
    @app.middleware('http')
    async def protect(req:Request,call_next):
        if password:
            token=base64.b64encode(('admin:'+password).encode()).decode()
            if not secrets.compare_digest(req.headers.get('authorization','').encode(),('Basic '+token).encode()):
                return Response(status_code=401,headers={'WWW-Authenticate':'Basic realm="DataCheck"'})
        elif req.url.hostname not in ('localhost','127.0.0.1','::1') or not req.client or req.client.host not in ('::1','127.0.0.1'):
            return Response(status_code=403)
        if req.method!='GET' and req.headers.get('x-check')!='1':return Response(status_code=403)
        res=await call_next(req)
        res.headers.update({'Cache-Control':'no-store','X-Frame-Options':'DENY','Referrer-Policy':'no-referrer','Content-Security-Policy':"default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'"})
        return res

    @app.get('/api/health')
    def health():return {'ok':True}

@app.get('/')
def page(req:Request):
    if nuni_mode and not nuni_auth.session_user(req.cookies.get(nuni_auth.SESSION_COOKIE),app.state.nuni_cfg):
        from fastapi.responses import RedirectResponse
        return RedirectResponse('/login',status_code=303)
    return FileResponse(root/'index.html')
@app.get('/ui.js')
def js():return FileResponse(root/'ui.js',media_type='application/javascript')

@app.get('/api/state')
def state():
    with guard:
        return dict(**keys.status_all(),items=svc.catalog()['indicators'],history=db.query('select id,stamp from runs order by id desc'))

def classify(report):
    for i in report['indicators']:
        seq=i['rows']
        gaps=[]
        for a,b in zip(seq,seq[1:]):
            if (date.fromisoformat(b['date'])-date.fromisoformat(a['date'])).days>4:gaps.append(b['date'])
        i['gaps']=gaps
        i['quality']=svc.audit.get(i['id'],{})
        i['age']=(date.fromisoformat(report['requested']['to'])-date.fromisoformat(seq[-1]['date'])).days if seq else None
    return report

@app.post('/api/{action}')
def execute(action:str,body:dict):
    pid=body.get('pid','')
    if not guard.acquire(False):raise HTTPException(409,'다른 작업이 진행 중입니다.')
    try:
        if action=='run':
            ids=body.get('ids',[])
            days=body.get('days')
            if not isinstance(ids,list) or not ids or not all(isinstance(i,str) and i in BY_ID and BY_ID[i].ready for i in ids) or days not in (7,30,90):raise HTTPException(400,'조회 대상을 선택하세요.')
            svc.audit={}
            result=classify(svc.run(ids,days))
            result['received']=int(time.time())
            with db.tx():
                db.execute('insert into runs(stamp,body) values(?,?)',(result['received'],json.dumps(result,allow_nan=False)))
                db.execute('delete from runs where id not in (select id from runs order by id desc limit 20)')
            return result
        if action=='history':
            r=db.one('select body from runs where id=?',(int(body['id']),))
            if r:return json.loads(r['body'])
            raise HTTPException(404,'기록이 없습니다.')
        if action=='clear':
            with db.tx():db.execute('delete from runs')
            return {}
        if pid not in PROVIDERS:raise HTTPException(400,'공급처를 확인하세요.')
        if action=='save':keys.save(pid,body.get('values',{}))
        elif action=='delete':keys.delete(pid)
        elif action=='check':
            with db.tx():return svc.check(pid)
        else:raise HTTPException(404)
        svc._last_check.pop(pid,None)
        return {}
    except (InvalidInput,KeysUnavailable) as exc:raise HTTPException(400,str(exc))
    except HTTPException:raise
    except Exception:raise HTTPException(500,'조회 또는 저장 실패 · 설정과 공급처 응답을 확인하세요.') from None
    finally:guard.release()

if __name__=='__main__':
    import uvicorn
    if not os.getenv('CHECK_NO_BROWSER'):threading.Timer(1.3,webbrowser.open,args=['http://127.0.0.1:8780']).start()
    uvicorn.run(app,host='127.0.0.1',port=8780,proxy_headers=False)
