"""Gateway notifier with quiet hours, daily quota and urgent payout bypass."""
from __future__ import annotations
import json,os
from datetime import datetime,timezone,timedelta
from urllib.request import Request,urlopen
CST=timezone(timedelta(hours=8))

def _post(url,payload,key):
    data=json.dumps(payload,ensure_ascii=False).encode()
    req=Request(url,data=data,headers={"Content-Type":"application/json","Authorization":"Bearer "+key,"User-Agent":"lx-bounty-loop/1.0"})
    with urlopen(req,timeout=15) as r:return 200<=r.status<300

class Notifier:
    def __init__(self,db,key_file=None,post_fn=None,now_fn=None,max_daily=3):
        self.db=db; self.key_file=key_file or os.environ.get("LX_BOUNTY_HUB_KEY_FILE","/var/lib/lx-dsh/hub.key")
        self.post_fn=post_fn or _post; self.now_fn=now_fn or (lambda:datetime.now(CST)); self.max_daily=int(max_daily)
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
    def request_review(self,title,purpose,notify_text=""):
        """Wake the main agent via local brain hub (wake_set 1m) for final review before submitting."""
        woke,notified=False,False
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
