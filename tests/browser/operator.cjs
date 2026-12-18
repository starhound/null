const {chromium}=require('playwright-core');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const origin=process.argv[2];
const code=fs.readFileSync(0,'utf8');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME||'/usr/bin/google-chrome'});
 try {
  const ctx=await browser.newContext();
  const page=await ctx.newPage();page.setDefaultTimeout(6000);
  assert.equal((await page.request.get(origin+'/review')).status(),401);
  assert.equal((await page.request.get(origin+'/review/panel.js')).status(),401);
  const review=page.waitForResponse(r=>r.url()===origin+'/review'&&r.status()===200);
  const exchange=page.waitForResponse(r=>r.url()===origin+'/auth/bootstrap');
  await page.goto(origin+'/launch#'+code,{waitUntil:'commit'});
  const response=await exchange;
  assert.equal(response.status(),303);
  assert.equal(await response.request().headerValue('origin'),origin);
  assert.equal(await response.request().headerValue('referer'),null);
  await page.waitForURL(origin+'/review');
  await page.waitForSelector('#sessions');
  const policy=await (await review).headerValue('content-security-policy');
  assert.equal(policy.split('; ').find(d=>d.startsWith('connect-src')),
    "connect-src 'self' "+origin.replace('http:', 'ws:'));
  const second=await page.context().newPage();
  second.setDefaultTimeout(8000);
  await second.goto(origin+'/review');
  await require('./terminal.cjs')(page,second);
  assert.equal(await page.evaluate(async()=> (await fetch('/sessions')).status),200);
  const history=await (await page.context().newCDPSession(page)).send('Page.getNavigationHistory');
  assert.ok(history.entries.every(entry=>!entry.url.includes(code)));
  console.log('PASS: Chrome -> daemon 303 -> authenticated review and sessions 200; exact Origin, no Referer, clean navigation history');
 } finally {await browser.close()}
})().catch(e=>{console.error(e.message.replaceAll(code,'[redacted]'));process.exitCode=1});