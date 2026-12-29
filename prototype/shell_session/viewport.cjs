const {Terminal}=require('@xterm/headless'), assert=require('node:assert/strict');
const t=new Terminal({allowProposedApi:true});
(async()=>{for(const [cols,rows,bytes] of JSON.parse(require('fs').readFileSync(0,'utf8'))){
 t.resize(cols,rows);await new Promise(done=>t.write(Uint8Array.from(bytes),done));
 const b=t.buffer.active, grid=Array.from({length:b.length},(_,i)=>b.getLine(i).translateToString(true)).join('\n');
 const alt=b.type==='alternate';console.log(cols,rows,b.type,grid.trim().slice(0,120));
 assert.equal(grid.includes('PRIVATE-VIM-TEXT'),alt);assert.equal(grid.includes('BEFORE-saved'),!alt);
}})();