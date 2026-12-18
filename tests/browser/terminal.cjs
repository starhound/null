const assert=require('node:assert/strict');
module.exports=async(a,b)=>{
 const session=async()=> (await (await a.request.get(new URL('/sessions',a.url()).href)).json()).sessions[0];
 const original=await session();
 for(const page of [a,b]){
  await page.evaluate(()=>{const Original=window.Terminal;window.Terminal=class extends Original{
   constructor(opts){super(opts);window.testGrid=this;this.processed=0}
   write(data,cb){super.write(data,()=>{this.processed+=data.length;cb?.()})}
  };window.WebSocket=class extends WebSocket{
   constructor(...args){super(...args);window.trace={bytes:[],input:[]};
    this.addEventListener('message',e=>{if(e.data instanceof ArrayBuffer)trace.bytes.push(...new Uint8Array(e.data))});}
   send(data){if(typeof data!=='string')trace.input.push(...data);return super.send(data)}
  }});
 }
 const role=(page,value)=>page.waitForFunction(v=>document.querySelector('#connection').textContent===v,value);
 const visible=(page,text)=>page.waitForFunction(t=>window.testGrid.buffer.active.getLine(0).translateToString().includes(t),text);
 await a.click('#sessions button');await role(a,'In control');
 await a.waitForFunction(()=>window.testGrid.buffer.active.type==='alternate' && document.activeElement.matches('.xterm-helper-textarea'));
 await a.keyboard.type('ikept-in-vim');await visible(a,'kept-in-vim');
 await a.keyboard.press('Escape');assert.ok(await a.isVisible('#dock'));
 const cols=await a.evaluate(()=>window.testGrid.cols);
 await a.click('#expand');
 await a.waitForFunction(async n=>(await (await fetch('/sessions')).json()).sessions[0].cols>n,cols);
 await a.keyboard.press('Control+Shift+d');
 await a.waitForFunction(async()=>!(await (await fetch('/sessions')).json()).sessions[0].attached_clients);
 await a.click('#sessions button');await role(a,'In control');await visible(a,'kept-in-vim');
 assert.equal((await session()).pid,original.pid);
 await b.click('#sessions button');await role(b,'Watching');await visible(b,'kept-in-vim');
 await b.click('#take');await role(b,'In control');await role(a,'Watching');
 const before=(await session()).output_bytes_total;
 await b.keyboard.type('A-new');
 const results=await Promise.allSettled([visible(a,'kept-in-vim-new'),visible(b,'kept-in-vim-new')]);
 const total=(await session()).output_bytes_total;
 console.error('PTY bytes',total,'since transfer',total-before);
 const tabs=await Promise.all([a,b].map(page=>page.evaluate(()=>({
  bytes:trace.bytes,input:trace.input,processed:testGrid.processed,focus:document.activeElement.className,
  line:testGrid.buffer.active.getLine(0).translateToString(true),cols:testGrid.cols,
  mode:testGrid.buffer.active.getLine(testGrid.rows-1).translateToString(true)
 }))));
 for(const {bytes,input,...info} of tabs)console.error('WS received',bytes.length,'input bytes',input.length,'xterm',info);
 assert.ok(total>before);
 assert.equal(tabs[0].bytes.length,total);
 assert.ok(Buffer.from(tabs[0].bytes).equals(Buffer.from(tabs[1].bytes)));
 for(const t of tabs)assert.equal(t.processed,total);
 for(const r of results)if(r.status==='rejected')throw r.reason;
 await b.click('#detach');await role(a,'In control');
 await a.keyboard.press('Escape');await a.keyboard.type(':q!');await a.keyboard.press('Enter');
 await a.waitForFunction(()=>document.querySelector('#connection').textContent.startsWith('Exited'));
 await a.click('#detach');
 console.error('PASS: real Vim PTY, resize, same PID reattach, writer transfer, promotion and exit');
};