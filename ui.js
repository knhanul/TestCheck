const $=id=>document.getElementById(id), esc=v=>String(v??'').replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';'),fmt=v=>v==null?'—':v.toLocaleString('ko-KR',{maximumFractionDigits:9}),when=t=>new Date(t*1000).toLocaleString('ko-KR',{timeZone:'Asia/Seoul',hour12:false})
let state,report,busy=false,timer
const chosen=new Set(['us_dji','us_spx','us_comp','kw_kospi','kw_kosdaq','ecos_usdkrw','dg_kospi','dg_kosdaq'])
function tell(s){clearTimeout(timer);$('msg').textContent=s;timer=setTimeout(()=>$('msg').textContent='',5200)}
async function api(path,data){
 const r=await fetch('/api/'+path,data?{method:'POST',headers:{'Content-Type':'application/json','X-Check':'1'},body:JSON.stringify(data)}:{})
 if(r.status===401&&path!=='auth/me'){location.href='/login';throw Error('로그인이 필요해요.')}
 const v=await r.json();if(!r.ok)throw Error(v.detail||v.reason||'서버 연결 확인 필요');return v
}
async function work(fn){
 if(busy)return;busy=true;document.querySelector('main').inert=true
 try{await fn()}catch(e){if($('error'))$('error').textContent=e.message;else tell(e.message)}
 finally{document.querySelector('main').inert=false;busy=false;$('run').textContent='조회 및 검증';$('checkAll').textContent='등록한 공급처 확인'}
}
function modal(title,body){
 $('modal').innerHTML='<div class="bar"><h2>'+esc(title)+'</h2><div class="grow"></div><button id="close">닫기</button></div>'+body
 $('close').onclick=()=>$('modal').close();$('modal').showModal()
}
function edit(p){
 modal(p.name,'<p>'+esc(p.guide)+'</p><form id="form">'+(p.server_env?'<label>서버<select name="server"><option value="mock">모의</option><option value="real">실전</option></select></label>':'')+p.fields.map(f=>'<label>'+esc(f.label)+'<input type="password" autocomplete="new-password" name="'+f.name+'" placeholder="'+(f.screen?'비워 두면 기존 값 유지':'발급받은 키 입력')+'"></label>').join('')+'<p class="bad" id="error"></p><div class="bar">'+(p.has_screen?'<button type="button" class="bad" id="remove">등록 삭제</button>':'')+'<div class="grow"></div><button class="go">암호화 저장</button></div></form>')
 if(p.server_env)$('form').elements.server.value=p.server||'mock'
 $('form').onsubmit=e=>{e.preventDefault();const values=Object.fromEntries(new FormData(e.target));work(async()=>{await api('save',{pid:p.id,values});$('modal').close();await reload();tell('저장했습니다. 연결 확인을 눌러 주세요.')})}
 if($('remove'))$('remove').onclick=()=>{if(confirm(p.delete_effect))work(async()=>{await api('delete',{pid:p.id});$('modal').close();await reload()})}
}
$('modal').onclose=()=>{if(!$('modal').open)$('modal').replaceChildren()}
async function check(list){
 if(!list.length)return tell('먼저 공급처 키를 등록하세요.')
 for(const p of list){$('checkAll').textContent=p.name+' 확인 중…';await api('check',{pid:p.id});await reload()}
 if(list.length===1){
 const c=state.providers.find(p=>p.id===list[0].id).last_check
 if(c)modal(list[0].name+' 연결 결과','<p>'+esc(c.outcome_label)+'</p>인증 · '+esc(c.auth)+'<br>수신 · '+esc(c.data)+'<p>'+esc(c.message)+'</p><small>'+esc(c.hint)+'</small>')
 }
}
async function reload(){
 state=await api('state')
 $('cards').innerHTML=state.providers.map(p=>{
 const c=p.last_check,valid=c&&!c.stale
 return '<article><div class="bar"><em>'+({kis:'KIS',kiwoom:'KIWOOM',ecos:'ECOS',datago:'DATA.GO.KR',yahoo:'YAHOO FINANCE'})[p.id]+'</em><div class="grow"></div><span class="tag '+(valid?c.outcome==='ok'?'ok':'warn':'')+'">'+esc(valid?c.outcome==='ok'?'수신 성공':c.outcome_label:p.source==='none'?'키 미설정':'확인 전')+'</span></div><b>'+p.name+'</b><p>'+esc(p.source_label)+(p.server_label?' · '+p.server_label:'')+'<small>'+esc(valid?when(c.checked_at):p.warnings.join(' ')||(p.keyless?'API 키 없이 바로 조회할 수 있어요':'연결 확인 기록 없음'))+'</small></p><div class="bar">'+(p.keyless?'':'<button id="edit'+p.id+'">키 설정</button>')+'<button id="test'+p.id+'" '+(p.source==='none'?'disabled':'')+'>연결 확인</button></div></article>'
 }).join('')
 for(const p of state.providers){if($('edit'+p.id))$('edit'+p.id).onclick=()=>edit(p);$('test'+p.id).onclick=()=>work(()=>check([p]))}
 $('history').innerHTML='<option value="">최근 조회 기록 ('+state.history.length+')</option>'+state.history.map(h=>'<option value="'+h.id+'">#'+h.id+' · '+when(h.stamp)+'</option>').join('')
 $('clear').disabled=!state.history.length
}
function draw(){
 const ready=state.items.filter(i=>i.ready),pending=state.items.filter(i=>!i.ready)
 $('count').textContent=chosen.size+' / '+ready.length+'개'
 $('groups').innerHTML=[...new Set(ready.map(i=>i.provider+'|'+i.group))].map((key,n)=>{
 const items=ready.filter(i=>i.provider+'|'+i.group===key),p=state.providers.find(p=>p.id===items[0].provider)
 return '<section><label><input type="checkbox" data-group="'+key+'" '+(items.every(i=>chosen.has(i.id))?'checked':'')+'><b>'+p.name+' · '+items[0].group+'</b></label>'+items.map(i=>'<label><input type="checkbox" value="'+i.id+'" '+(chosen.has(i.id)?'checked':'')+'>'+esc(i.name)+'</label>').join('')+'</section>'
 }).join('')
 $('note').textContent='조회 코드 미확정 '+pending.length+'개 · 사유 보기'
 $('todo').innerHTML=pending.map(i=>'<p><b>'+esc(i.name)+'</b>　'+esc(i.note)+'</p>').join('')
 $('run').disabled=!chosen.size
}
$('groups').onchange=e=>{let t=e.target;for(const i of state.items)if(i.ready&&(i.id===t.value||i.provider+'|'+i.group===t.dataset.group))t.checked?chosen.add(i.id):chosen.delete(i.id);draw()}
$('all').onclick=()=>{state.items.filter(i=>i.ready).forEach(i=>chosen.add(i.id));draw()}
$('none').onclick=()=>{chosen.clear();draw()}
$('checkAll').onclick=()=>work(()=>check(state.providers.filter(p=>p.source!=='none')))
$('run').onclick=()=>work(async()=>{$('run').textContent='조회 중…';report=await api('run',{ids:[...chosen],days:+$('days').value});await reload();$('history').value=state.history[0].id;show();$('results').parentNode.scrollIntoView({behavior:'smooth'})})
$('clear').onclick=()=>{if(confirm('저장된 조회 기록 전체를 삭제할까요?'))work(async()=>{await api('clear',{});report=null;$('results').innerHTML='';await reload()})}
$('history').onchange=e=>{if(e.target.value)work(async()=>{report=await api('history',{id:+e.target.value});show()})}
function chart(rows){
 if(rows.length<2)return '—'
 const a=rows.map(r=>r.value),l=Math.min(...a),h=Math.max(...a)
 return '<svg width="100" height="32"><polyline fill="none" stroke="#087968" stroke-width="2" points="'+a.map((v,i)=>[2+i*96/(a.length-1),h===l?16:29-26*(v-l)/(h-l)].join(',')).join(' ')+'"/></svg>'
}
function detail(i){
 const r=report.indicators[i],p=report.providers.find(x=>x.id===r.provider),vol=r.rows.some(x=>x.volume!=null)
 modal(r.name,(r.latest_price!=null?'<p><b>최근 값 '+fmt(r.latest_price)+'</b> '+esc(r.unit||'')+' · 전일 종가 '+fmt(r.previous_close)+' · 등락 '+(r.change==null?'—':(r.change>0?'+':'')+fmt(r.change))+' ('+(r.change_pct==null?'—':(r.change_pct>0?'+':'')+r.change_pct.toFixed(2)+'%')+')<br><small>기준일 '+esc(r.latest_date||'—')+' · 최근 체결 '+esc(r.latest_time_kst||'—')+(r.meta&&r.meta.name?' · '+esc(r.meta.name):'')+'</small></p>':'')+'<p>'+esc([r.provider_name,p?p.env:null,r.code,r.kind,r.unit||'단위 미확인'].join(' · '))+'</p><b>인증 · '+esc(p?p.auth:'—')+'</b><p>'+esc(r.reason||r.provider_label||r.basis)+'</p><small>중복 제외 '+(r.quality.duplicates||0)+'건 · 유효하지 않은 값 제외 '+(r.quality.invalid||0)+'건 · 4일 초과 간격 '+r.gaps.length+'회</small><div class="scroll"><table><tr><th>날짜</th><th>시가</th><th>고가</th><th>저가</th><th>값</th>'+(vol?'<th>거래량</th>':'')+'</tr>'+[...r.rows].reverse().map(x=>'<tr>'+[esc(x.date),fmt(x.open),fmt(x.high),fmt(x.low),fmt(x.value)].concat(vol?[fmt(x.volume)]:[]).map(y=>'<td>'+y+'</td>').join('')+'</tr>').join('')+'</table></div>')
}
function show(){
 const a=report.indicators
 $('results').innerHTML='<div class="line"></div><div class="bar"><b>'+report.requested.from+' ~ '+report.requested.to+'</b><span class="tag ok">성공 '+a.filter(r=>r.count).length+' / '+a.length+'</span><span>'+a.reduce((s,i)=>s+i.count,0)+'건</span><div class="grow"></div><button id="csv">CSV 저장</button><button id="json">JSON 저장</button></div><small>수신 완료 '+when(report.received)+' · 지표명으로 상세 확인 · 4일 이상 경과, 중복, 오류 값 및 긴 간격은 점검 표시 (휴일 포함)</small><div class="scroll"><table><thead><tr>'+['지표','공급처','상태','건수','기준일','최근 값','추세'].map(x=>'<th>'+x+'</th>').join('')+'</tr></thead><tbody>'+a.map((r,i)=>'<tr><td><button data-i="'+i+'">'+esc(r.name)+' ↗</button></td><td>'+esc(r.provider_name)+'</td><td><span class="tag '+(r.count?'ok':'warn')+'">'+esc(r.status)+'</span>'+(r.age>=4||r.quality.invalid||r.quality.duplicates||r.gaps.length?' · 점검':'')+'</td><td>'+r.count+'</td><td>'+(r.latest?.date||'—')+'</td><td>'+fmt(r.latest?.value)+'</td><td>'+chart(r.rows)+'</td></tr>').join('')+'</tbody></table></div>'
 document.querySelectorAll('[data-i]').forEach(b=>b.onclick=()=>detail(b.dataset.i))
 $('csv').onclick=()=>save('csv');$('json').onclick=()=>save('json')
}
function save(ext){
 const lines=[['공급처','서버','지표','코드','유형','단위','상태','사유','기준일','시가','고가','저가','값','수신완료 KST']]
 for(const i of report.indicators)for(const x of i.rows.length?i.rows:[{}])lines.push([i.provider_name,report.providers.find(p=>p.id===i.provider).env,i.name,i.code,i.kind,i.unit,i.status,i.reason,x.date,x.open,x.high,x.low,x.value,when(report.received)])
 const csv=lines.map(row=>row.map(v=>'"'+(typeof v==='string'&&/^\s*[=+@-]/.test(v)?"'":"")+String(v??'').replaceAll('"','""')+'"').join(',')).join('\r\n')
 const b=document.createElement('a');b.download='data-check-'+report.received+'.'+ext;b.href=URL.createObjectURL(new Blob([ext==='csv'?'\ufeff'+csv:JSON.stringify(report,null,2)],{type:ext==='csv'?'text/csv;charset=utf-8':'application/json'}));b.click();setTimeout(()=>URL.revokeObjectURL(b.href),3000)
}
async function whoami(){
 try{const me=await api('auth/me');$('who').textContent=me.name+' 님';$('who').hidden=false;$('logout').hidden=false
  $('logout').onclick=async()=>{try{const r=await fetch('/auth/logout',{method:'POST',headers:{'X-CSRF-Token':me.csrf}});const v=await r.json();if(!r.ok)throw Error(v.detail||'로그아웃 실패');location.href=v.redirect||'/login'}catch(e){tell(e.message)}}
 }catch(e){}
}
work(async()=>{await whoami();await reload();draw();if(state.history.length){$('history').value=state.history[0].id;report=await api('history',{id:state.history[0].id});show()}})
