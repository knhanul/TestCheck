"""Offline fixture test for all four providers, isolated from user settings."""
import tempfile,os,json
from datetime import timedelta
tmp=tempfile.TemporaryDirectory()
os.environ['CHECK_HOME']=tmp.name
for k in ('CHECK_PASSWORD','STOCKAPP_SECRETS_KEY','KIS_ENV','KIWOOM_ENV'):os.environ.pop(k,None)
import app
from connect.http import HttpResponse,FakeTransport
now=app.svc.today()
def fixture(method,url,headers,body):
    dates=[(now-timedelta(days=d)).strftime('%Y%m%d') for d in range(6)]
    def ok(data):return HttpResponse(200,{},data)
    if '/oauth2/' in url:return ok(dict(token='token-sample',access_token='token-sample'))
    if 'kiwoom' in url:return ok(dict(return_code=0,inds_dt_pole_qry=[dict(dt=d,cur_prc=str(251000+v*100)) for v,d in enumerate(dates)]))
    if 'koreainvestment' in url:return ok(dict(rt_cd='0',output1={},output2=[dict(stck_bsop_date=d,ovrs_nmix_prpr=100+v*v%5) for v,d in enumerate(dates+dates[:1])]))
    if 'ecos.bok' in url:return ok(dict(StatisticSearch=dict(row=[dict(TIME=d,DATA_VALUE=1320+v) for v,d in enumerate(dates)])))
    if 'data.go.kr' in url:return ok(dict(response=dict(header=dict(resultCode='00'),body=dict(items=dict(item=[dict(idxNm='코스피' if '%EC%8A%A4%ED%94%BC' in url else '코스닥',basDt=d,clpr=2510+v) for v,d in enumerate(dates)])))))
    raise AssertionError
app.svc.tr=FakeTransport(fixture)
for p in app.state()['providers']:
    values={f['name']:'fake-credential-1234' for f in p['fields']}
    if p['server_env']:values['server']='real'
    app.execute('save',dict(pid=p['id'],values=values))
    res=app.execute('check',dict(pid=p['id']))
    assert res['outcome']=='ok'
    print(p['id'],res['outcome'],res['message'])
result=app.execute('run',dict(days=7,ids=[k for k,v in app.BY_ID.items() if v.ready]))
print([(i['id'],i['reason']) for i in result['indicators'] if not i['count']])
assert all(i['count']==6 for i in result['indicators'])
assert result['indicators'][0]['quality']['duplicates']==1
assert 'fake-credential' not in json.dumps([result,app.state()])
assert b'fake-credential' not in (app.home/'state.db').read_bytes()
assert app.execute('history',dict(id=1))==result
if __name__=='__main__':print('PASS')
