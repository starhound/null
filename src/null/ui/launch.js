// The launcher supplies only a short-lived, single-use base64url code.
(async () => {
 const code=location.hash.slice(1);
 history.replaceState(null,'','/launch');
 if(!/^[A-Za-z0-9_-]{32,128}$/.test(code)) return;
 try {
  const response=await fetch('/auth/bootstrap',{
   method:'POST',mode:'cors',credentials:'same-origin',cache:'no-store',
   referrerPolicy:'no-referrer',body:new URLSearchParams({code})
  });
  // A fetch redirect does not navigate the top-level document.
  if(response.ok && response.redirected && response.url===location.origin+'/review'){
   location.replace('/review');return;
  }
 } catch { /* Never automatically resubmit a one-use launch code. */ }
 document.body.textContent='Launch failed. Reopen Null from the launcher.';
})();
