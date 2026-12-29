"""Gateway notifier with quiet hours, daily quota, Gemini review wakeup and urgent payout bypass."""
from __future__ import annotations
import hashlib,json,os,time
from datetime import datetime,timezone,timedelta
from urllib.request import Request,urlopen
CST=timezone(timedelta(hours=8))

def _post(url,payload,key):
    data=json.dumps(payload,ensure_ascii=False).encode()
    req=Request(url,data=data,headers={"Content-Type":"application/json","Authorization":"Bearer "+key,"User-Agent":"lx-bounty-loop/1.0"})
    with urlopen(req,timeout=15) as r:return 200<=r.status<300

def _post_gem(url,payload,token):
    data=json.dumps(payload,ensure_ascii=False).encode()
    req=Request(url,data=data,headers={"Content-Type":"application/json","x-lx-gem-token":token,"User-Agent":"lx-bounty-loop/1.0"})
    with urlopen(req,timeout=15) as r:return 200<=r.status<300

def _pick_gem_session(session_files=None):
    override=(os.environ.get("LX_GEM_WAKE_SESSION") or "").strip()
    if override:return override
    files=session_files or (
        "/var/lib/lx-gemini/dsh-active-session.json",
        "/var/lib/lx-gemini/active-ui-session.json",
    )
    best_sid,best_ts="",-1
    for fp in files:
        try:
            with open(fp,"r",encoding="utf-8") as f:doc=json.load(f)
            sid=str(doc.get("uiSessionId") or doc.get("sessionId") or "").strip()
            ts=int(doc.get("updatedAt") or 0)
            if sid and ts>=best_ts:best_sid,best_ts=sid,ts
        except Exception:
            continue
    return best_sid or "latest"

class Notifier:
    def __init__(self,db,key_file=None,post_fn=None,now_fn=None,max_daily=3,
                 gem_token_file=None,gem_post_fn=None,gem_session_files=None):
        self.db=db; self.key_file=key_file or os.environ.get("LX_BOUNTY_HUB_KEY_FILE","/var/lib/lx-dsh/hub.key")
        self.post_fn=post_fn or _post; self.now_fn=now_fn or (lambda:datetime.now(CST)); self.max_daily=int(max_daily)
        self.gem_token_file=gem_token_file if gem_token_file is not None else os.environ.get("LX_GEM_TOKEN_FILE","/run/lx-gemini/launch.token")
        self.gem_post_fn=gem_post_fn or _post_gem
        self.gem_session_files=gem_session_files
    def notify(self,text,urgent=False):
        now=self.now_fn()
        if now.tzinfo is None:now=now.replace(tzinfo=CST)
        else:now=now.astimezone(CST)
        if not urgent:
            if 1<=now.hour<8:return False
            date=now.strftime("%Y-%m-%d")
            count=int(self.db.get_meta("notify_count:"+date) or 0)
            if count>=self.max_daily:return False
        try:
            with open(self.key_file,"r",encoding="utf-8") as f:key=f.read().strip()
        except OSError:return False
        if not key:return False
        payload={"name":"message_xiong","arguments":{"text":str(text),"push_email":False,"source":"量汐链上狩猎"},"confirm_external":False}
        gw_base=(os.environ.get("LX_BOUNTY_GW_BASE") or os.environ.get("GW_BASE") or "http://127.0.0.1:8787").rstrip("/")
        try:ok=bool(self.post_fn(gw_base+"/brain/hub/tool-call",payload,key))
        except Exception:return False
        if ok and not urgent:self.db.set_meta("notify_count:"+now.strftime("%Y-%m-%d"),int(self.db.get_meta("notify_count:"+now.strftime("%Y-%m-%d")) or 0)+1)
        return ok
    def _wake_gemini(self,title,purpose):
        if not self.gem_token_file:return False
        try:
            with open(self.gem_token_file,"r",encoding="utf-8") as f:token=f.read().strip()
        except OSError:return False
        if not token:return False
        gem_base=(os.environ.get("LX_GEM_BASE") or f"http://127.0.0.1:{os.environ.get('LX_GEM_PORT','3082')}").rstrip("/")
        sid=_pick_gem_session(self.gem_session_files)
        tag=hashlib.sha1(f"{title}\n{purpose}".encode("utf-8","replace")).hexdigest()[:6]
        payload={
            "uiSessionId":sid,
            "jobId":f"mogong-review-{int(time.time())}-{tag}",
            "source":"mogong",
            "role":"墨工终审",
            "status":"pending_review",
            "summary":f"【{title}】\n{purpose}"[:800],
        }
        try:return bool(self.gem_post_fn(gem_base+"/gem/api/internal/wakeup",payload,token))
        except Exception:return False
    def request_review(self,title,purpose,notify_text=""):
        """Wake the Gemini workspace first for final review before submitting; fall back to brain hub wake_set."""
        woke,notified=False,False
        woke=self._wake_gemini(title,purpose)
        if not woke:
            try:
                with open(self.key_file,"r",encoding="utf-8") as f:key=f.read().strip()
            except OSError:key=""
            if key:
                gw_base=(os.environ.get("LX_BOUNTY_GW_BASE") or os.environ.get("GW_BASE") or "http://127.0.0.1:8787").rstrip("/")
                payload={"name":"wake_set","arguments":{"when":"1m","purpose":f"【{title}】\n{purpose}"[:1800]},"confirm_external":False}
                try:woke=bool(self.post_fn(gw_base+"/brain/hub/tool-call",payload,key))
                except Exception:woke=False
        if notify_text:
            notified=self.notify(notify_text,urgent=True)
        return {"woke":woke,"notified":notified}
    def send_payout_alert(self,alert):
        text="链上到账：{chain} {asset} +{delta:.2f}（余额 {new_balance:.2f}）地址 {address}".format(**alert)
        return self.notify(text,urgent=True)
