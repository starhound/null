const {chromium} = require('playwright-core');
const assert = require('node:assert/strict');
const [url, first] = process.argv.slice(2);
(async () => {
 const browser = await chromium.launch({executablePath:process.env.CHROME || '/usr/bin/google-chrome'});
 try {
  const ctx = await browser.newContext();
  ctx.setDefaultTimeout(8000);
  const posts = [];
  const origins = new Set();
  ctx.on('request', req => origins.add(new URL(req.url()).origin));
  const cors = [];
  ctx.on('response', res => {
   if(res.headers()['access-control-allow-origin']) cors.push(res.url());
  });
  ctx.on('request', req => {if(req.method()==='POST') posts.push(req.postDataJSON().evidence_digest)});
  const [a,b] = await Promise.all([ctx.newPage(),ctx.newPage()]);
  async function ready(page,digest){
   await page.waitForFunction(d => document.querySelector('#digest').textContent===d &&
     !document.querySelector('#approve').disabled, digest);
   assert.match(await page.innerText('#patch'),/pty_blocks.py/);
   assert.match(await page.innerText('#output'),/Passed at ns/);
  }
  await Promise.all([a,b].map(async page=>{
   await page.goto(url+'/review');
   await page.waitForSelector('#items a[href="?id=failed"]');
   assert.equal(await page.locator('#items a').count(),2);
   assert.match(await page.innerText('#items'),/Checks failed/);
   await page.click('#items a[href="?id=scanner"]');
   await ready(page,first);
  }));
  await require('./terminal_test.cjs')(a,b);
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
  console.log('approved');
  process.stdin.resume();
  const third = await new Promise(resolve=>process.stdin.once('data',d=>resolve(d.toString().trim())));
  process.stdin.pause();
  await b.click('#reload');
  await ready(b,third);
  assert.equal(await b.innerText('#state'),'Awaiting approval');
  assert.match(await b.innerText('#notice'),/Checks reran; review the new results/);
  assert.match(await b.innerText('#notice'),/evidence_changed/);
  await b.click('aside summary');
  assert.ok((await b.innerText('#history')).includes(`${second} → ${third}`));
  await click(b,200);
  await b.waitForFunction(()=>document.querySelector('#state').textContent==='Approved');
  assert.equal(await b.innerText('#notice'),'');
  assert.deepEqual(posts,[first,second,third]);
  async function request(comment){
   await b.fill('#comment','  ');
   assert.ok(await b.isDisabled('#request'));
   await b.fill('#comment','  '+comment+'  ');
   const response=b.waitForResponse(r=>r.url().endsWith('/request-changes'));
   await b.click('#request');
   assert.equal((await response).status(),200);
   await b.waitForFunction(()=>document.querySelector('#state').textContent==='Changes requested');
   assert.equal(await b.innerText('#feedback'),comment);
  }
  await request('Review scanner coverage');
  await b.goto(url+'/review?filter=checks_failed');
  await b.waitForSelector('#items a[href="?id=failed"]');
  assert.equal(await b.locator('#items a').count(),1);
  await b.goto(url+'/review');
  await b.click('#items a[href="?id=failed"]');
  await b.waitForFunction(()=>document.querySelector('#state').textContent==='Checks failed');
  assert.ok(await b.isDisabled('#approve'));
  await request('Fix the scanner');
  await b.goto(url+'/review');
  await b.waitForFunction(()=>document.querySelector('#items').textContent==='No matching work orders.');
  assert.deepEqual([...origins],[url]);
  assert.deepEqual(cors,[]);
  console.error('PASS: all panel requests same-origin; no CORS response grants');
 } finally {await browser.close()}
})();
