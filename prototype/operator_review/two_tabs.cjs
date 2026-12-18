const {chromium} = require('playwright-core');
const assert = require('node:assert/strict');
const [url, first] = process.argv.slice(2);
(async () => {
 const browser = await chromium.launch({executablePath:process.env.CHROME || '/usr/bin/google-chrome'});
 try {
  const ctx = await browser.newContext();
  ctx.setDefaultTimeout(8000);
  const posts = [];
  ctx.on('request', req => {if(req.method()==='POST') posts.push(req.postDataJSON().evidence_digest)});
  const [a,b] = await Promise.all([ctx.newPage(),ctx.newPage()]);
  async function ready(page,digest){
   await page.waitForFunction(d => document.querySelector('#digest').textContent===d &&
     !document.querySelector('#approve').disabled, digest);
   assert.match(await page.innerText('#patch'),/pty_blocks.py/);
   assert.match(await page.innerText('#output'),/Passed at ns/);
  }
  await Promise.all([a,b].map(async page=>{
   await page.goto(url+'/review?id=scanner');
   await ready(page,first);
  }));
  console.log('ready');
  const second = await new Promise(resolve=>process.stdin.once('data',d=>resolve(d.toString().trim())));
  process.stdin.pause();
  async function click(page,status){
   const res = page.waitForResponse(r=>r.url().endsWith('/approve'));
   await page.click('#approve');
   assert.equal((await res).status(),status);
  }
  await click(a,409);
  await ready(a,second);
  assert.match(await a.innerText('#notice'),/Nothing approved/);
  assert.deepEqual(posts,[first]);
  const view = await (await ctx.request.get(url+'/work_orders/scanner')).json();
  assert.deepEqual(view.approval_history,[]);
  assert.equal(await b.innerText('#digest'),first);
  await b.click('#reload');
  await ready(b,second);
  await click(b,200);
  await b.waitForFunction(()=>document.querySelector('#state').textContent==='Approved');
  assert.deepEqual(posts,[first,second]);
 } finally {await browser.close()}
})();
