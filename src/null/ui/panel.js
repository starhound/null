const $=id=>document.getElementById(id);
const id=new URLSearchParams(location.search).get('id');
const api='/work_orders/'+encodeURIComponent(id);
async function load(message='') {
 $('approve').disabled=true;
 $('reload').disabled=true;
 $('request').disabled=true;
 $('comment').oninput=null;
 $('notice').textContent=message;
 try {
  if(!id) throw Error('Supply a work order ID using ?id=…');
  const response=await fetch(api,{cache:'no-store'});
  if(!response.ok) throw Error('Review unavailable: '+response.status);
  const w=await response.json();
  const {candidate_sha,test_revision,evidence_digest}=w;
  const body=JSON.stringify({candidate_sha,test_revision,evidence_digest});
  const c=w.candidate;
  const fresh=evidence_digest && ['passed','failed'].includes(c?.status) && c.commit_sha===candidate_sha &&
    c.test_revision===test_revision && c.evidence_digest===evidence_digest;
  const requested=w.approval_state==='changes_requested';
  $('feedback').textContent=w.change_request?.comment||'';
  const passed=fresh && ['approved','pending_review'].includes(w.approval_state) && c.status==='passed' &&
    w.required_checks.length>0 && w.required_checks.every(x=>x.status==='passed');
  const approved=passed && w.approval_state==='approved' && w.approval_history.some(a=>
    a.id===w.current_approval_id && a.evidence_digest===evidence_digest &&
    a.candidate_sha===candidate_sha && a.test_revision===test_revision);
  $('order').textContent=w.id;
  document.body.dataset.state=w.approval_state;
  $('code').textContent=candidate_sha;
  $('pin').textContent=test_revision;
  $('digest').textContent=evidence_digest || 'Not available';
  $('checks').textContent=w.required_checks.map(x=>x.name+' · '+x.status).join(' / ');
  $('output').textContent=(c?.result?.checks||[]).map(x=>x.output_tail).join('\n');
  $('baseline').textContent=w.baseline?`${w.baseline.commit_sha} · ${w.baseline.status} · tests ${w.baseline.test_revision}`:'Not run';
  const replaced=passed && w.approval_state==='pending_review' && w.approval_history.some(a=>
    a.supersession_reason==='evidence_changed' && a.superseded_for?.evidence_digest===evidence_digest);
  if(replaced) $('notice').textContent=[message,'Checks reran; review the new results. (evidence_changed)'].filter(Boolean).join(' ');
  $('history').textContent=w.approval_history.map(a=>{
   const next=a.superseded_for?.evidence_digest;
   return `${a.supersession_reason||a.state} · ${a.evidence_digest}${next?' → '+next:''}`;
  }).join(' / ')||'No decisions';
  $('patch').replaceChildren();
  const diff=await fetch(api+'/diff',{cache:'no-store'});
  if(!diff.ok) throw Error('Diff unavailable');
  const d=await diff.json();
  if(w.id!==id || d.work_order_id!==id || d.candidate_sha!==candidate_sha || d.baseline_sha!==w.baseline_sha)
   throw Error('Diff revision changed. Refresh review.');
  if(d.truncated) $('notice').textContent+=` Partial diff: ${d.bytes_returned} of ${d.bytes_total} bytes. Approval disabled.`;
  for(const line of d.patch.split('\n')){
   const row=document.createElement('div');
   row.className=({'+':'add','-':'del','@':'loc'})[line[0]]||'';
   row.textContent=line;
   $('patch').append(row);
  }
  $('state').textContent=w.approval_state==='checks_failed'?'Checks failed':requested?'Changes requested':approved?'Approved':passed&&!d.truncated?'Awaiting approval':'Approval blocked';
  $('approve').textContent=approved?'Approved':passed?'Approve '+evidence_digest.slice(-10):'Checks required';
  async function decide(action,payload){
   $('request').disabled=true;
   $('comment').oninput=null;
   $('approve').disabled=true;
   $('reload').disabled=true;
   try {
    const headers={'Content-Type':'application/json'};
    const csrf=document.cookie.split('; ').find(v=>v.startsWith('fnull_csrf='));
    if(csrf) headers['X-CSRF-Token']=csrf.slice('fnull_csrf='.length);
    const r=await fetch(api+'/'+action,{method:'POST',headers,body:payload});
    if(r.status===409) return load('Review changed. Nothing approved by this click. Inspect the refreshed evidence before approving again.');
    if(!r.ok) throw Error('Decision failed: '+r.status);
    $('comment').value='';
    await load();
   } catch(e){$('notice').textContent=e.message+' · Refresh to confirm status.'; $('reload').disabled=false;}
  };
  $('approve').onclick=()=>decide('approve',body);
  $('approve').disabled=!passed||approved||requested||d.truncated;
  $('comment').oninput=()=>{
   $('request').disabled=!fresh||requested||!$('comment').value.trim();
  };
  $('comment').oninput();
  $('request').onclick=()=>decide('request-changes',JSON.stringify({...JSON.parse(body),comment:$('comment').value.trim()}));
 } catch(e){$('state').textContent='Review unavailable';$('notice').textContent=e.message;}
 finally{$('reload').disabled=false;}
}
const labels={actionable:'Needs attention',pending_review:'Awaiting approval',checks_failed:'Checks failed',
 changes_requested:'Changes requested',none:'No evidence yet',stale:'Stale',approved:'Approved'};
async function queue(){
 $('queue').hidden=false;
 $('state').textContent='Review queue';
 const params=new URLSearchParams(location.search);
 const state=params.get('filter')||'actionable';
 for(const [key,label] of Object.entries(labels))
  $('filter').add(new Option(label,key,false,key===state));
 $('filter').onchange=()=>location.search=new URLSearchParams({filter:$('filter').value});
 const query=new URLSearchParams({limit:50});
 if(state!=='actionable') query.set('approval_state',state);
 if(params.has('cursor')) query.set('cursor',params.get('cursor'));
 const response=await fetch('/review/queue?'+query,{cache:'no-store'});
 if(!response.ok) throw Error('Queue unavailable: '+response.status);
 const {items,next_cursor}=await response.json();
 for(const item of items){
  const a=document.createElement('a');
  a.href='?id='+encodeURIComponent(item.work_order_id);
  const checks=item.required_checks_summary;
  a.dataset.state=item.approval_state;
  for(const value of [item.work_order_id,item.repo.split('/').pop(),item.candidate_sha.slice(0,10),
   `${checks.passed}/${checks.required} passed · ${checks.failed} failed`,labels[item.approval_state]]){
   const cell=document.createElement('span');cell.textContent=value;a.append(cell);
  }
  a.title=item.decision_reason?.replaceAll('_',' ')||item.repo;
  $('items').append(a);
 }
 if(!items.length) $('items').textContent='No matching work orders.';
 if(next_cursor){
  $('next').hidden=false;
  $('next').href='?'+new URLSearchParams({filter:state,cursor:next_cursor});
 }
}
if(id){
 document.querySelector('main').hidden=false;
 $('reload').onclick=()=>load();load();
}else queue().catch(e=>$('notice').textContent=e.message);
