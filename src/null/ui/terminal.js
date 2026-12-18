// Keep the terminal outside htmx fragment swaps.
(() => {
 const el=id=>document.getElementById(id);
 const dock=el('dock'), glass=el('glass'), status=el('connection');
 let active=null;
 // Construct nodes rather than inserting session metadata as HTML.
 el('sessions').addEventListener('htmx:beforeSwap',event=>{
  event.detail.shouldSwap=false;
  const list=el('sessions');
  if(event.detail.xhr.status!==200){list.textContent='Sessions unavailable';return;}
  const {sessions}=JSON.parse(event.detail.xhr.responseText);
  list.replaceChildren();
  for(const s of sessions.filter(s=>s.status==='running')){
   const row=document.createElement('div');row.className='session';
   const label=document.createElement('strong');label.textContent=s.label||s.session_id;
   const button=document.createElement('button');button.dataset.session=s.session_id;
   button.dataset.label=label.textContent;button.textContent='Drop in';
   row.append(label,document.createTextNode(`${s.run_id||'Terminal'} · ${s.cols} × ${s.rows}`),button);
   list.append(row);
  }
  if(!list.children.length) list.textContent='No active sessions';
 });
 el('detach').onclick=()=>dock.close();
 el('expand').onclick=()=>{
  el('expand').textContent=dock.classList.toggle('wide')?'Restore':'Expand';
  active?.term.focus();
 };
 dock.oncancel=e=>e.preventDefault();
 dock.onclose=()=>{
  if(!active) return;
  const {socket,term,observer,button}=active; active=null;
  observer.disconnect();socket.close();term.dispose();glass.replaceChildren();button.focus();
 };
 document.addEventListener('keydown',e=>{
  if(dock.open && e.ctrlKey && e.shiftKey && e.code==='KeyD'){
   e.preventDefault();e.stopPropagation();dock.close();
  }
 },true);
 el('sessions').addEventListener('click',e=>{
  const button=e.target.closest('button[data-session]');
  if(!button || active || !/^[a-zA-Z0-9_-]+$/.test(button.dataset.session)) return;
  el('session-title').textContent=button.dataset.label||button.dataset.session;
  status.textContent='Connecting…';dock.showModal();
  const term=new Terminal({fontSize:15,fontFamily:'Consolas, monospace',cursorBlink:true,
   theme:{background:'#090e14',foreground:'#dae5ed',cursor:'#71f3be',selectionBackground:'#28555d'}});
  const fit=new FitAddon.FitAddon();term.loadAddon(fit);term.open(glass);
  try {
   const gpu=new WebglAddon.WebglAddon();gpu.onContextLoss(()=>gpu.dispose());term.loadAddon(gpu);
  } catch { /* DOM rendering when WebGL2 is unavailable */ }
  const endpoint=new URL('/sessions/'+button.dataset.session+'/pty?client_id='+crypto.randomUUID(),location.origin);
  endpoint.protocol=location.protocol==='https:'?'wss:':'ws:';
  const socket=new WebSocket(endpoint);socket.binaryType='arraybuffer';
  let writer=false,ended=false,gap=false,replay=0,ready=false;
  const observer=new ResizeObserver(()=>{if(writer)fit.fit()});
  active={socket,term,observer,button};
  const send=data=>{if(socket.readyState===WebSocket.OPEN)socket.send(data)};
  const resize=()=>{if(writer)send(JSON.stringify({type:'resize',cols:term.cols,rows:term.rows}))};
  const lease=value=>{
   writer=value;term.options.disableStdin=!writer||!ready;
   if(!ready)return;
   status.textContent=(writer?'In control':'Watching')+(gap?' · Partial replay':'');
   el('take').hidden=writer;
   if(writer){fit.fit();resize();term.focus()}
  };
  el('take').hidden=true;
  el('take').onclick=()=>send(JSON.stringify({type:'take_control'}));
  term.onResize(resize);observer.observe(glass);
  term.onData(text=>{if(writer&&ready)send(new TextEncoder().encode(text))});
  term.onBinary(text=>{if(writer&&ready)send(Uint8Array.from(text,c=>c.charCodeAt(0)))});
  socket.onmessage=event=>{
   if(active?.socket!==socket||ended)return;
   if(event.data instanceof ArrayBuffer){
    // Historical queries must not send fresh terminal replies into the live PTY.
    const bytes=new Uint8Array(event.data);
    if(replay>0){
     replay-=bytes.length;
     if(replay===0){term.write(bytes,()=>{
      if(active?.socket===socket&&!ended){ready=true;lease(writer)}
     });return}
    }
    term.write(bytes);return;
   }
   const m=JSON.parse(event.data);
   if(m.type==='attached'){
    replay=m.replay_bytes;ready=replay===0;gap=m.replay_truncated;term.resize(m.session.cols,m.session.rows);lease(m.writer);
   }else if(m.type==='control_granted')lease(true);
   else if(['observer','control_revoked'].includes(m.type)||m.code==='not_writer')lease(false);
   else if(m.type==='resize'&&!writer)term.resize(m.cols,m.rows);
   else if(m.type==='exit'){
    ended=true;writer=false;el('take').hidden=true;status.textContent='Exited · '+m.exit_code;
    document.body.dispatchEvent(new Event('refreshSessions'));
   }
  };
  socket.onclose=()=>{
   if(active?.socket!==socket||ended)return;
   writer=false;el('take').hidden=true;status.textContent='Disconnected · detach to retry';
  };
 });
})();