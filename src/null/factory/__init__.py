"""Transactional, transport-neutral factory domain store."""
from __future__ import annotations
import hashlib, json, math, sqlite3, time
from contextlib import contextmanager, closing
from pathlib import Path
from typing import Any, Callable

class ApiError(Exception):
    def __init__(self, status: int, code: str, reason: str | None = None):
        super().__init__(code); self.status, self.code, self.reason = status, code, reason

def _json(v): return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
def _digest(v): return "sha256:" + hashlib.sha256(_json(v).encode()).hexdigest()
def test_revision_for(files): return _digest(files)
def checks_digest(checks): return _digest(checks)

class FactoryStore:
    def __init__(self, path: str | Path, clock: Callable[[], float] = time.time):
        self.path, self.clock = str(path), clock
        with closing(self._db()) as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript("""
            CREATE TABLE IF NOT EXISTS work_orders(id TEXT PRIMARY KEY,repo TEXT NOT NULL,baseline_sha TEXT NOT NULL,candidate_sha TEXT NOT NULL,test_revision TEXT NOT NULL,test_files TEXT NOT NULL,checks TEXT NOT NULL,checks_digest TEXT NOT NULL,evidence_digest TEXT,approval_state TEXT NOT NULL,decision_reason TEXT,current_approval_id INTEGER,current_change_id INTEGER,created_at REAL NOT NULL,updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY,work_order_id TEXT NOT NULL,role TEXT NOT NULL,commit_sha TEXT NOT NULL,test_revision TEXT NOT NULL,checks TEXT NOT NULL,status TEXT NOT NULL,lease_owner TEXT,lease_token INTEGER NOT NULL DEFAULT 0,lease_expires REAL,attempt INTEGER NOT NULL DEFAULT 0,result TEXT,evidence_digest TEXT,created_at REAL NOT NULL,updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS approvals(id INTEGER PRIMARY KEY AUTOINCREMENT,work_order_id TEXT NOT NULL,candidate_sha TEXT NOT NULL,test_revision TEXT NOT NULL,evidence_digest TEXT NOT NULL,checks_digest TEXT NOT NULL,created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS supersessions(approval_id INTEGER PRIMARY KEY,reason TEXT NOT NULL,at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS change_requests(id INTEGER PRIMARY KEY AUTOINCREMENT,work_order_id TEXT NOT NULL,candidate_sha TEXT NOT NULL,test_revision TEXT NOT NULL,evidence_digest TEXT NOT NULL,comment TEXT NOT NULL,created_at REAL NOT NULL,resolved_at REAL,resolved_by_candidate_sha TEXT);
            """)
    def _db(self):
        c=sqlite3.connect(self.path,timeout=10,isolation_level=None); c.row_factory=sqlite3.Row; c.execute("PRAGMA busy_timeout=10000"); return c
    @contextmanager
    def _tx(self):
        c=self._db(); c.execute("BEGIN IMMEDIATE")
        try: yield c; c.execute("COMMIT")
        except BaseException: c.execute("ROLLBACK"); raise
        finally: c.close()
    def create_work_order(self,p):
        for k in ('id','repo','baseline_sha','candidate_sha','test_files','required_checks'):
            if k not in p: raise ApiError(400,'bad_request')
        rev=p.get('test_revision') or test_revision_for(p['test_files'])
        if rev != test_revision_for(p['test_files']): raise ApiError(400,'bad_request')
        now=self.clock()
        with self._tx() as c:
            try: c.execute("INSERT INTO work_orders VALUES(?,?,?,?,?,?,?,?,NULL,'none',NULL,NULL,NULL,?,?)",(p['id'],p['repo'],p['baseline_sha'],p['candidate_sha'],rev,_json(p['test_files']),_json(p['required_checks']),checks_digest(p['required_checks']),now,now))
            except sqlite3.IntegrityError as e: raise ApiError(409,'work_order_exists') from e
        return self.get_work_order(p['id'])
    def create_run(self,wid,p):
        with self._tx() as c:
            w=c.execute('SELECT * FROM work_orders WHERE id=?',(wid,)).fetchone()
            if not w: raise ApiError(404,'work_order_not_found')
            role,rid=p.get('role'),p.get('run_id')
            if role not in ('baseline','candidate') or not rid: raise ApiError(400,'bad_request')
            try: c.execute("INSERT INTO runs(run_id,work_order_id,role,commit_sha,test_revision,checks,status,created_at,updated_at) VALUES(?,?,?,?,?,?,'queued',?,?)",(rid,wid,role,w['baseline_sha'] if role=='baseline' else w['candidate_sha'],w['test_revision'],w['checks'],self.clock(),self.clock()))
            except sqlite3.IntegrityError as e: raise ApiError(409,'run_exists') from e
        return self.get_run(rid)
    def _view_run(self,r):
        if not r:return None
        return {"run_id":r['run_id'],"work_order_id":r['work_order_id'],"role":r['role'],"commit_sha":r['commit_sha'],"test_revision":r['test_revision'],"status":r['status'],"attempt":r['attempt'],"lease_token":r['lease_token'],"lease_expires_at":r['lease_expires'],"evidence_digest":r['evidence_digest'],"result":json.loads(r['result']) if r['result'] else None}
    def get_run(self,rid):
        with closing(self._db()) as c:
            r=c.execute('SELECT * FROM runs WHERE run_id=?',(rid,)).fetchone()
            if not r: raise ApiError(404,'run_not_found')
            return self._view_run(r)
    def get_work_order(self,wid):
        with closing(self._db()) as c:
            w=c.execute('SELECT * FROM work_orders WHERE id=?',(wid,)).fetchone()
            if not w: raise ApiError(404,'work_order_not_found')
            runs=c.execute("SELECT * FROM runs WHERE work_order_id=? AND role='candidate' AND commit_sha=? AND test_revision=? ORDER BY rowid DESC",(wid,w['candidate_sha'],w['test_revision'])).fetchall(); r=runs[0] if runs else None
            bases=c.execute("SELECT * FROM runs WHERE work_order_id=? AND role='baseline' ORDER BY rowid DESC",(wid,)).fetchall(); b=bases[0] if bases else None
            approvals=c.execute("SELECT a.*,s.reason FROM approvals a LEFT JOIN supersessions s ON a.id=s.approval_id WHERE a.work_order_id=? ORDER BY a.id",(wid,)).fetchall()
            changes=c.execute('SELECT * FROM change_requests WHERE work_order_id=? ORDER BY id',(wid,)).fetchall()
            def change(x): return {k:x[k] for k in ('id','comment','created_at','candidate_sha','test_revision','evidence_digest','resolved_at','resolved_by_candidate_sha')}
            current=next((change(x) for x in changes if x['id']==w['current_change_id'] and x['resolved_at'] is None),None)
            history=[]
            for x in approvals: history.append({k:x[k] for k in ('id','candidate_sha','test_revision','evidence_digest','checks_digest','created_at')}|{'state':'active' if x['id']==w['current_approval_id'] else 'superseded','supersession_reason':x['reason']})
            check_status={}
            if r and r['result']:
                check_status={x.get('name'):x.get('status','failed') for x in json.loads(r['result']).get('checks',[])}
            required=[{"name":x['name'],"status":check_status.get(x['name'],"pending")} for x in json.loads(w['checks'])]
            base_view=self._view_run(b)
            if base_view is not None: base_view['matches_current_revision']=(b['commit_sha']==w['baseline_sha'] and b['test_revision']==w['test_revision'])
            return {"id":wid,"repo":w['repo'],"baseline_sha":w['baseline_sha'],"candidate_sha":w['candidate_sha'],"test_revision":w['test_revision'],"required_checks":required,"required_checks_digest":w['checks_digest'],"evidence_digest":w['evidence_digest'],"approval_state":w['approval_state'],"decision_reason":w['decision_reason'],"current_approval_id":w['current_approval_id'],"candidate":self._view_run(r),"baseline":base_view,"approval_history":history,"change_request":current,"change_requests":[change(x) for x in changes]}
    def claim(self,rid,p):
        try: secs=float(p.get('lease_seconds',30))
        except (ValueError,TypeError): raise ApiError(400,'bad_request')
        if not p.get('worker_id') or not math.isfinite(secs) or secs<=0: raise ApiError(400,'bad_request')
        with self._tx() as c:
            r=c.execute('SELECT * FROM runs WHERE run_id=?',(rid,)).fetchone(); now=self.clock()
            if not r: raise ApiError(404,'run_not_found')
            if r['status'] in ('passed','failed'): raise ApiError(409,'already_completed')
            if r['status']=='running' and r['lease_expires']>now: raise ApiError(409,'lease_active')
            w=c.execute('SELECT * FROM work_orders WHERE id=?',(r['work_order_id'],)).fetchone(); token=r['lease_token']+1; attempt=r['attempt']+1; expiry=now+secs
            c.execute("UPDATE runs SET status='running',lease_owner=?,lease_token=?,lease_expires=?,attempt=?,updated_at=? WHERE run_id=?",(p['worker_id'],token,expiry,attempt,now,rid))
            return {"run_id":rid,"work_order_id":r['work_order_id'],"role":r['role'],"commit_sha":r['commit_sha'],"test_revision":r['test_revision'],"test_files":json.loads(w['test_files']),"required_checks":json.loads(w['checks']),"repo":w['repo'],"lease_token":token,"attempt":attempt,"lease_expires_at":expiry}
    def _valid(self,r,p,now): return r['status']=='running' and r['lease_owner']==p.get('worker_id') and r['lease_token']==p.get('lease_token') and r['lease_expires'] is not None and r['lease_expires']>now
    def renew(self,rid,p):
        try: secs=float(p.get('lease_seconds',30))
        except (ValueError,TypeError): raise ApiError(400,'bad_request')
        if not math.isfinite(secs) or secs<=0: raise ApiError(400,'bad_request')
        with self._tx() as c:
            r=c.execute('SELECT * FROM runs WHERE run_id=?',(rid,)).fetchone(); now=self.clock()
            if not r: raise ApiError(404,'run_not_found')
            if not self._valid(r,p,now): raise ApiError(409,'lease_lost')
            expiry=now+secs; c.execute('UPDATE runs SET lease_expires=?,updated_at=? WHERE run_id=?',(expiry,now,rid)); return {"run_id":rid,"lease_token":r['lease_token'],"lease_expires_at":expiry}
    def submit(self,rid,p):
        result=p.get('result')
        if not isinstance(result,dict) or result.get('status') not in ('passed','failed') or not isinstance(result.get('evidence_digest'),str) or not result['evidence_digest']: raise ApiError(400,'bad_request')
        with self._tx() as c:
            r=c.execute('SELECT * FROM runs WHERE run_id=?',(rid,)).fetchone(); now=self.clock()
            if not r: raise ApiError(404,'run_not_found')
            if not self._valid(r,p,now): raise ApiError(409,'lease_lost')
            dig=result['evidence_digest']; c.execute('UPDATE runs SET status=?,result=?,evidence_digest=?,updated_at=? WHERE run_id=?',(result['status'],_json(result),dig,now,rid))
            w=c.execute('SELECT * FROM work_orders WHERE id=?',(r['work_order_id'],)).fetchone()
            if r['role']=='candidate' and r['commit_sha']==w['candidate_sha'] and r['test_revision']==w['test_revision']:
                state='pending_review' if result['status']=='passed' else 'checks_failed'
                old=w['current_approval_id']
                active=c.execute('SELECT * FROM approvals WHERE id=?',(old,)).fetchone() if old else None
                if active and result['status']=='passed' and active['evidence_digest']==dig:
                    # An exact evidence retry preserves the existing operator decision.
                    c.execute("UPDATE work_orders SET evidence_digest=?,approval_state='approved',updated_at=? WHERE id=?",(dig,now,w['id']))
                else:
                    if active:
                        c.execute('INSERT OR IGNORE INTO supersessions VALUES(?,?,?)',(old,'evidence_changed',now))
                        c.execute('UPDATE work_orders SET current_approval_id=NULL,decision_reason="evidence_changed",approval_state=?,evidence_digest=?,updated_at=? WHERE id=?',(state,dig,now,w['id']))
                    else:
                        c.execute('UPDATE work_orders SET approval_state=?,evidence_digest=?,updated_at=? WHERE id=?',(state,dig,now,w['id']))
            return {"run_id":rid,"status":result['status'],"evidence_digest":dig}
    def _decision_check(self,c,w,p,require_pass):
        if p.get('candidate_sha')!=w['candidate_sha']: raise ApiError(409,'stale','candidate_changed')
        if p.get('test_revision')!=w['test_revision']: raise ApiError(409,'stale','test_revision_changed')
        if not w['evidence_digest'] or p.get('evidence_digest')!=w['evidence_digest']: raise ApiError(409,'stale','evidence_stale')
        r=c.execute("SELECT * FROM runs WHERE work_order_id=? AND role='candidate' AND commit_sha=? AND test_revision=? ORDER BY rowid DESC LIMIT 1",(w['id'],w['candidate_sha'],w['test_revision'])).fetchone()
        if not r or r['evidence_digest']!=p['evidence_digest'] or (require_pass and r['status']!='passed'): raise ApiError(409,'stale','fresh_evidence_required')
        return r
    def approve(self,wid,p):
        with self._tx() as c:
            w=c.execute('SELECT * FROM work_orders WHERE id=?',(wid,)).fetchone()
            if not w: raise ApiError(404,'work_order_not_found')
            self._decision_check(c,w,p,True)
            if w['current_approval_id']: return {"approval_id":w['current_approval_id'],"idempotent":True,"work_order":self.get_work_order(wid)}
            cur=c.execute('INSERT INTO approvals(work_order_id,candidate_sha,test_revision,evidence_digest,checks_digest,created_at) VALUES(?,?,?,?,?,?)',(wid,w['candidate_sha'],w['test_revision'],w['evidence_digest'],w['checks_digest'],self.clock())); aid=cur.lastrowid
            c.execute("UPDATE work_orders SET current_approval_id=?,approval_state='approved',decision_reason=NULL,current_change_id=NULL,updated_at=? WHERE id=?",(aid,self.clock(),wid))
        return {"approval_id":aid,"idempotent":False,"work_order":self.get_work_order(wid)}
    def request_changes(self,wid,p):
        comment=p.get('comment')
        if not isinstance(comment,str) or not comment.strip(): raise ApiError(400,'comment_required')
        comment=comment.strip()
        if len(comment)>4000: raise ApiError(400,'comment_invalid')
        with self._tx() as c:
            w=c.execute('SELECT * FROM work_orders WHERE id=?',(wid,)).fetchone()
            if not w: raise ApiError(404,'work_order_not_found')
            self._decision_check(c,w,p,False); now=self.clock()
            if w['current_approval_id']: c.execute('INSERT OR IGNORE INTO supersessions VALUES(?,?,?)',(w['current_approval_id'],'changes_requested',now))
            c.execute('UPDATE change_requests SET resolved_at=?,resolved_by_candidate_sha=? WHERE work_order_id=? AND resolved_at IS NULL',(now,w['candidate_sha'],wid))
            cur=c.execute('INSERT INTO change_requests(work_order_id,candidate_sha,test_revision,evidence_digest,comment,created_at) VALUES(?,?,?,?,?,?)',(wid,w['candidate_sha'],w['test_revision'],w['evidence_digest'],comment,now)); cid=cur.lastrowid
            c.execute("UPDATE work_orders SET approval_state='changes_requested',decision_reason='changes_requested',current_approval_id=NULL,current_change_id=?,updated_at=? WHERE id=?",(cid,now,wid))
        return {"decision":{"id":cid,"kind":"request_changes","comment":comment,"candidate_sha":w['candidate_sha'],"test_revision":w['test_revision'],"evidence_digest":w['evidence_digest'],"created_at":now},"work_order":self.get_work_order(wid)}
