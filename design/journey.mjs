// Design source, not a runtime or demo recording. Shares palette with the shipped shell.
import fs from 'node:fs';
import {SceneGraph} from '@open-pencil/scene-graph';
import {exportFigFile,parseFigFile} from '@open-pencil/core/io/formats/fig';
const css=fs.readFileSync('../src/null/ui/tokens.css','utf8');
const palette=Object.fromEntries([...css.matchAll(/--(\w+):(#\w+)/g)].map(m=>[m[1],m[2]]));
const g=new SceneGraph(),page=g.getPages()[0];
page.name='Null / Operator journey';
const paint=k=>{
 const [r,g,b]=palette[k].slice(1).match(/../g).map(x=>parseInt(x,16)/255);
 return [{type:'SOLID',visible:true,opacity:1,color:{r,g,b,a:1}}];
};
const steps=['Launch','Queue','Checks failed','Drop in','Watching','Full screen','Detached','Changes requested','Revision pending','Fresh evidence','Approved','Launch expired'];
const escape=s=>s.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
let html='<!doctype html><meta charset=utf-8><title>Null · Design walkthrough</title><style>body{background:#060a10;color:#b9c7d4;font:14px Arial;margin:0}nav{display:flex;gap:18px;padding:12px;justify-content:center;align-items:center}svg{display:none;max-width:100%;max-height:calc(100vh - 60px);margin:auto}a:hover{opacity:.8}button,select{background:#18222e;color:white;padding:6px;border:0}</style><nav>NULL / DESIGN STUDY <button id=prev>Previous</button><select id=step>'+steps.map(s=>`<option>${s}</option>`).join('')+'</select><button id=next>Next</button><select id=size><option>1440</option><option>1024</option></select></nav>';
for(const width of [1440,1024])for(const [i,title] of steps.entries()){
 const x=width===1440?72:48,w=width-2*x,r=width-x,inspect=r-326;
 const frame=g.createNode('FRAME',page.id,{name:`${width} / ${String(i+1).padStart(2,'0')} ${title}`,x:i%3*(width+100),y:Math.floor(i/3)*1000+(width===1024?4120:0),width,height:900,fills:paint('canvas'),clipsContent:true});
 let svg=`<svg id="f${width}-${i}" viewBox="0 0 ${width} 900" width="${width}" height="900" xmlns="http://www.w3.org/2000/svg">`;
 function rect(name,x,y,width,height,c,rad=0){
  g.createNode('RECTANGLE',frame.id,{name,x,y,width,height,fills:paint(c),cornerRadius:rad});
  svg+=`<rect x="${x}" y="${y}" width="${width}" height="${height}" rx="${rad}" fill="${palette[c]}"/>`;
 }
 function text(t,x,y,size=15,c='ink',mono=false,bold=false){
  g.createNode('TEXT',frame.id,{name:t,text:t,x,y,width:Math.min(width-x,Math.ceil(t.length*size*.79+16)),height:size*1.6,fontSize:size,fontWeight:bold?700:400,fontFamily:mono?'Roboto Mono':'Inter',textAutoResize:'WIDTH_AND_HEIGHT',fills:paint(c)});
  svg+=`<text x="${x}" y="${y+size}" font-weight="${bold?700:400}" font-size="${size}" font-family="${mono?'monospace':'Arial'}" fill="${palette[c]}" xml:space="preserve">${escape(t)}</text>`;
 }
 function button(t,x,y,n,target,c='accent'){
  svg+=`<a href="#${target}">`;rect(t+' / action',x,y,n,42,c,6);text(t,x+16,y+11,15,c==='raised'?'ink':'canvas',false,true);svg+='</a>';
 }
 rect('Workspace',0,0,width,900,'canvas');text('∅ NULL',x,26,20,'accent',true,true);text('/   Software factory',x+104,30,15,'muted');text('Review queue',x+288,30,15,'ink',false,true);rect('Divider',0,75,width,1,'line');
 if(i===0||i===11){
  text('LOCAL SESSION',x,290,13,'muted',true);text(i?'Launch expired':'Open Null Factory',x,332,42,'ink',false,true);
  text(i?'Reopen Null from the launcher to start a new session.':'Your workspace opens in the browser. Terminal sessions stay with the daemon.',x,411,18,'muted');
  button(i?'Return to launcher':'Open review queue',x,481,202,i?0:1);
 }else{
  text('LIVE SESSIONS',x,106,13,'muted',true);rect('Session strip',x,136,w,76,'surface',8);
  text('●',x+22,159,16,'accent');text('Vim',x+49,158,17,'ink',false,true);text('scanner   /   prototype/shell_session',x+133,160,14,'muted',true);
  button(i===6?'Reattach':'Drop in',r-142,153,120,3);
  if(i===1){
   text('Review queue',x,252,32,'ink',false,true);button('Needs attention    ▾',x,321,185,1,'raised');
   const cols=[22,w*.24,w*.43,w*.58,w*.78];
   ['WORK ORDER','REPOSITORY','CANDIDATE','CHECKS','DECISION'].forEach((s,j)=>text(s,x+cols[j],411,12,'muted',true));
   for(const [k,values] of [['Scanner regression','null','7d1cd99','0/1 passed','Checks failed'],['Preserve OSC','null','9c8d7cb','1/1 passed','Awaiting approval']].entries()){
    const y=448+k*86;svg+=`<a href="#${k?9:2}">`;rect('Review row',x,y,w,74,'surface',7);
    values.forEach((s,j)=>text(s,x+cols[j],y+26,15,j===4?(k?'accent':'failure'):j===2?'info':'ink',j===2,j===0));svg+='</a>';
   }
  }else{
   const good=i>=9,pending=i===8,failed=i<7;
   text(good?(i===10?'Approved':'Awaiting approval'):pending?'Revision pending':i===7?'Changes requested':'Checks failed',x,244,30,good?'accent':failed?'failure':'ink',false,true);
   text(good?'Checks reran. Review the new results.':pending?'Candidate changed. Waiting for fresh evidence.':failed?'The scanner dropped terminal titles and hyperlinks.':'Preserve non-133 OSC bytes and rerun the pinned check.',x,299,16,'muted');
   rect('Diff pane',x,350,inspect-x-22,474,'surface',8);text('pty_blocks.py   /   candidate diff',x+22,371,15,'info',true);
   const lines=['@@ 100,5  OscScanner',good?'  def _finish_osc(self, payload, terminator):':'  def _finish_osc(self, payload):','      if not payload.startswith(b"133;"):', '          self.osc_other.append(payload)',...(good||pending?['+         self.text.extend(b"\\x1b]" + payload', '+                          + terminator)']:[]),'          return'];
   lines.forEach((l,n)=>{const y=426+31*n;if(l[0]==='+')rect('Added line',x,y,inspect-x-22,31,'positive');text(l,x+18,y+4,width===1440?16:14,l[0]==='+'?'accent':'ink',true)});
   rect('Decision pane',inspect,350,326,474,'surface',8);
   const rows=[['CANDIDATE',good||pending?'9c8d7cb':'7d1cd99'],['PINNED TEST','9c8d7cb / scanner'],['REQUIRED CHECK',pending?'Waiting':good?'Passed':'Failed'],['EVIDENCE',pending?'Pending':good?'Replacement · E2':'Baseline · E1']];
   rows.forEach(([k,v],j)=>{text(k,inspect+22,376+j*77,12,'muted',true);text(v,inspect+22,397+j*77,16,j===2?(pending?'gold':good?'accent':'failure'):'ink',true)});
   button(['Request changes','View revision','Refresh checks','Approve 9c8d7cb','Return to queue'][Math.max(i-6,0)],inspect+22,703,282,i<7?7:i===10?1:i+1,i<7?'info':'accent');
  }
  if([3,4,5].includes(i)){
   const left=i===5?0:Math.round(width*.18);rect('Terminal drawer',left,0,width-left,900,'canvas');rect('Controls',left,0,width-left,76,'raised');
   text('Vim',left+25,26,17,'info',true);text(i===4?'Watching':'In control',left+100,27,15,'accent',true);
   button(i===4?'Take control':i===5?'Restore':'Expand',width-308,16,148,i===4?5:i===5?3:5,'raised');button('Detach',width-138,16,116,6);
   ['class OscScanner:', '    def _finish_osc(self, payload, terminator):', '        if not payload.startswith(b"133;"):', '            self.osc_other.append(payload)', '            self.text.extend(b"\\x1b]" + payload + terminator)', '            return'].forEach((s,j)=>{text(String(100+j),left+25,111+j*30,15,'muted',true);text(s,left+85,111+j*30,17,j===4?'accent':'ink',true)});
   rect('Vim status',left,794,width-left,38,'raised');text('pty_blocks.py   [+]',left+24,802,15,'accent',true);text('104,13',width-110,802,15,'muted',true);text('Ctrl + Shift + D   Detach     /     Esc goes to the TUI',left+24,857,15,'muted',true);
  }
 }
 html+=svg+'</svg>';
}
fs.writeFileSync('journey.html',html+`<script>
const step=document.querySelector('#step'),size=document.querySelector('#size');function show(){const i=Number(location.hash.slice(1))||0;step.selectedIndex=i;document.querySelectorAll('svg').forEach(s=>s.style.display=s.id==='f'+size.value+'-'+i?'block':'none')}
step.onchange=()=>location.hash=step.selectedIndex;size.onchange=show;onhashchange=show;document.querySelector('#prev').onclick=()=>location.hash=(step.selectedIndex+11)%12;document.querySelector('#next').onclick=()=>location.hash=(step.selectedIndex+1)%12;show()</script>`);
const bytes=await exportFigFile(g);fs.writeFileSync('Null-Factory.fig',bytes);
const result=await parseFigFile(bytes.buffer.slice(bytes.byteOffset,bytes.byteOffset+bytes.byteLength));
const frames=result.getChildren(result.getPages()[0].id);
const texts=frames.flatMap(f=>result.getChildren(f.id)).filter(n=>n.type==='TEXT'&&n.text);
if(frames.length!==steps.length*2||texts.length<200)throw Error('Incomplete FIG roundtrip');
console.log({frames:frames.length,texts:texts.length,bytes:bytes.length});
