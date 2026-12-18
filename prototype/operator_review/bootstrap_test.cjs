// Isolated browser contract test, not an authentication service.
const http=require('node:http');
const {randomBytes}=require('node:crypto');
const {readFileSync}=require('node:fs');
const assert=require('node:assert/strict');
const {chromium}=require('playwright-core');
const code=randomBytes(32).toString('base64url');
let origin,used=false,posts=0;
const exchanges=[];
const requests=[];
const server=http.createServer((req,res)=>{
 requests.push([req.url,req.headers.referer]);
 res.setHeader('Cache-Control','no-store');
 res.setHeader('Referrer-Policy','no-referrer');
 res.setHeader('Content-Security-Policy',"default-src 'none'; script-src 'self'; connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'");
 if(req.url==='/launch'||req.url==='/launch.js'){
  const js=req.url.endsWith('.js');
  res.setHeader('Content-Type',js?'text/javascript':'text/html');
  return res.end(readFileSync(__dirname+(js?'/launch.js':'/launch.html')));
 }
 if(req.url==='/auth/bootstrap' && req.method==='POST'){
  let data='';req.on('data',chunk=>data+=chunk);
  req.on('end',()=>{
   posts++;exchanges.push([req.headers.origin,req.headers.referer,req.headers['sec-fetch-mode']]);
   if(req.headers.origin!==origin||used||new URLSearchParams(data).get('code')!==code){
    res.writeHead(403);return res.end('Denied');
   }
   used=true;
   res.writeHead(303,{'Location':'/review','Set-Cookie':'fixture=ok; Path=/; SameSite=Strict; HttpOnly'});res.end();
  });return;
 }
 if(req.url==='/review' && req.method==='GET' && req.headers.cookie==='fixture=ok')return res.end('Review');
 res.writeHead(404);res.end();
});
(async()=>{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 origin='http://127.0.0.1:'+server.address().port;
 const browser=await chromium.launch({executablePath:process.env.CHROME||'/usr/bin/google-chrome'});
 try {
  const page=await browser.newPage();page.setDefaultTimeout(4000);
  await page.goto(origin+'/launch');
  assert.equal(await page.evaluate(()=>location.hash),'');assert.equal(posts,0);
  await page.goto('about:blank');
  await page.goto(origin+'/launch#'+code,{waitUntil:'commit'});
  await page.waitForURL(origin+'/review');
  assert.equal(await page.innerText('body'),'Review');
  assert.equal(await page.evaluate(()=>document.cookie),'');
  const cdp=await page.context().newCDPSession(page);
  const history=await cdp.send('Page.getNavigationHistory');
  assert.ok(history.entries.every(x=>!x.url.includes(code)));
  await page.goto(origin+'/launch#'+code,{waitUntil:'commit'});
  await page.waitForFunction(()=>document.body.textContent.includes('Launch failed'));
  assert.equal(page.url(),origin+'/launch');
  assert.deepEqual(exchanges,[[origin,undefined,'cors'],[origin,undefined,'cors']]);
  console.log('Origin exact; Referer absent; Sec-Fetch-Mode: cors on both requests');
  assert.equal(posts,2);assert.ok(!JSON.stringify(requests).includes(code));
  console.log('PASS: fragment removed, same-origin fetch POST, 303, HttpOnly, no code in URL history/referrers, replay denied by test handler');
 } finally {await browser.close();server.close()}
})();