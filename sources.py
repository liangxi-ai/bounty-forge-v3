"""stdlib-only adapters for public opportunity APIs."""
from __future__ import annotations
import html,json,os,re,time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
from urllib.request import Request,urlopen
import credentials
UA="lx-bounty-loop/3.0 (public opportunity scanner)"; TIMEOUT=15; SNIPPET_MAX=1500
# fetcher name -> last error text.  Fetchers never raise, so a scan reads this to
# tell "nothing open right now" apart from "the endpoint broke".
LAST_ERRORS={}

def _get_text(url,headers=None):
    hdr={"User-Agent":UA,"Accept":"application/json,text/html"}
    if headers: hdr.update({k:v for k,v in headers.items() if v})
    req=Request(url,headers=hdr)
    with urlopen(req,timeout=TIMEOUT) as r: return r.read().decode("utf-8","replace")
def _get_json(url,headers=None): return json.loads(_get_text(url,headers))
def _iso(v):
    if not v:return None
    try:return int(datetime.fromisoformat(str(v).replace("Z","+00:00")).timestamp())
    except (ValueError,TypeError):return None
def _num(v):
    if isinstance(v,(int,float)):return float(v)
    x=re.sub(r"[^0-9.]","",html.unescape(str(v or "")))
    try:return float(x) if x else 0.0
    except ValueError:return 0.0
def _clean(v):
    v=re.sub(r"<(script|style)\b[^>]*>.*?</\1>"," ",str(v or ""),flags=re.I|re.S)
    return re.sub(r"\s+"," ",html.unescape(re.sub(r"<[^>]+>"," ",v))).strip()
def _base(source,eid,title,sponsor,url,category,rail,token,reward,deadline,subs,kyc=0,agent="",raw=None,warnings=None):
    return dict(uid=f"{source}:{eid}",source=source,external_id=str(eid),title=title or "",sponsor=sponsor or "",url=url or "",category=category,payout_rail=rail,token=token or "",reward_usd=_num(reward),deadline_ts=deadline,submissions=int(subs or 0),kyc_required=int(bool(kyc)),agent_access=agent or "",raw_json=json.dumps(raw or {},ensure_ascii=False),warnings_json=json.dumps(warnings or [],ensure_ascii=False))
def _note(name,exc):
    LAST_ERRORS[name]=re.sub(r"\s+"," ",f"{type(exc).__name__}: {exc}").replace(";",",")[:200]
def _safe(fn):
    try:return fn()
    except Exception as exc:
        _note(fn.__qualname__.split(".")[0],exc)
        return []
def _superteam_region_and_desc(kind, slug):
    try:
        u = f"https://earn.superteam.fun/api/listings/details/{slug}" if kind == "bounty" else f"https://earn.superteam.fun/api/grants/{slug}"
        d = _get_json(u)
        if isinstance(d, dict):
            return str(d.get("region") or "Global"), _clean(d.get("description") or "")[:1500]
    except Exception:
        pass
    return "Global", ""
def fetch_superteam_bounties():
    def run():
        out=[]
        live=[x for x in _get_json("https://earn.superteam.fun/api/listings/?take=50") if not x.get("isWinnersAnnounced") and str(x.get("status",""))=="OPEN"]
        with ThreadPoolExecutor(max_workers=6) as pool:
            details=list(pool.map(lambda x:_superteam_region_and_desc("bounty",x["slug"]) if x.get("slug") else ("Global",""),live))
        for x,(region,snippet) in zip(live,details):
            typ=x.get("type","bounty"); sponsor=(x.get("sponsor") or {}).get("name","")
            slug=x.get("slug") or ""
            enriched = {**x, "region": region, "desc_snippet": snippet, "entry_count": (x.get("_count") or {}).get("Submission",0)}
            warns = [f"地区限制：{region}"] if region and region.lower() != "global" else []
            out.append(_base("superteam_bounty",x.get("id"),x.get("title"),sponsor,"https://earn.superteam.fun/listings/%s/%s"%("project" if typ=="project" else "bounty",slug),"bounty", "crypto",x.get("token"),x.get("rewardAmount") or x.get("maxRewardAsk"),_iso(x.get("deadline")),(x.get("_count") or {}).get("Submission",0),0,x.get("agentAccess"),enriched,warns))
        return out
    return _safe(run)
def fetch_superteam_grants():
    def run():
        out=[]
        for x in _get_json("https://earn.superteam.fun/api/grants/?take=50"):
            out.append(_base("superteam_grant",x.get("slug"),x.get("title"),(x.get("sponsor") or {}).get("name",f""),f"https://earn.superteam.fun/grants/{x.get('slug')}","grant","crypto",x.get("token"),x.get("maxReward") or x.get("minReward"),None,x.get("totalApplications",0),0,"",x))
        return out
    return _safe(run)
def fetch_sherlock_contests():
    def run():
        out=[]; seen=set()
        for st in ("CREATED","RUNNING"):
            try:
                data=_get_json(f"https://mainnet-contest.sherlock.xyz/contests?status={st}")
            except Exception as exc:
                _note("fetch_sherlock_contests",exc)
                continue
            for x in ((data.get("items") if isinstance(data,dict) else None) or []):
                cid=x.get("id")
                if x.get("private") or cid is None or cid in seen:continue
                seen.add(cid)
                out.append(_base("sherlock",cid,x.get("title"),"",f"https://audits.sherlock.xyz/contests/{cid}","audit","crypto",x.get("token"),x.get("prize_pool") or x.get("rewards"),x.get("ends_at"),0,0,"",{**x,"desc_snippet":_clean(x.get("short_description"))[:SNIPPET_MAX],"submissions_unknown":True}))
        return out
    return _safe(run)
_GITHUB_URL=re.compile(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+(?:/(?:tree|blob)/[A-Za-z0-9._/-]+)?")
def _repo_urls(*parts):
    """Distinct GitHub links in the scope a program publishes, for the audit pipeline."""
    found=_GITHUB_URL.findall(json.dumps(parts,ensure_ascii=False))
    return list(dict.fromkeys(u.rstrip(".") for u in found))[:300]
def fetch_cantina_competitions():
    def run():
        out=[]; seen=set()
        closed={"complete","completed","ended","escalations_ended","cancelled","closed","migrated","judging"}
        for ep in ("competitions","bounties"):
            try:
                data=_get_json(f"https://cantina.xyz/api/v0/{ep}")
            except Exception as exc:
                _note("fetch_cantina_competitions",exc)
                continue
            if not isinstance(data,list):continue
            for x in data:
                if not isinstance(x,dict):continue
                cid=x.get("id")
                if not cid or cid in seen:continue
                if str(x.get("status","")).lower() in closed:continue
                if str(x.get("kind","")).lower().startswith("private") or not x.get("name"):continue
                seen.add(cid)
                tf=x.get("timeframe") or {}; end=tf.get("end") if isinstance(tf,dict) else None
                fee=_num(x.get("submissionFee"))
                warns=[f"需缴纳提交押金：{fee:g} {x.get('currencyCode') or 'USDC'}"] if fee>0 else []
                raw={k:v for k,v in x.items() if k not in ("assetGroups","instructions")}
                raw["entry_count"]=x.get("totalFindings") or 0
                # Assets are the scope; the instructions also link audits and docs, so they are a fallback.
                assets=[g.get("assets") for g in x.get("assetGroups") or [] if isinstance(g,dict) and g.get("outOfScope") is not True]
                raw["repo_urls"]=_repo_urls(assets) or _repo_urls(x.get("instructions"))
                # An evergreen bug bounty advertises its ceiling, not a pot that will be paid out.
                if ep=="bounties":raw["reward_is_max"]=True
                out.append(_base("cantina",cid,x.get("name"),(x.get("company") or {}).get("name",""),x.get("url"),"audit","crypto",x.get("currencyCode"),x.get("totalRewardPot"),_iso(end),x.get("totalFindings") or 0,x.get("kycRequired"),"",raw,warns))
        return out
    return _safe(run)
def _devpost_end_ts(dates):
    if isinstance(dates, list) and dates:
        last = dates[-1]
        return _iso(last.get("end") if isinstance(last, dict) else last)
    if isinstance(dates, str) and dates.strip():
        parts = [p.strip() for p in dates.split("-") if p.strip()]
        end_str = parts[-1] if parts else ""
        for fmt in ("%b %d, %Y", "%B %d, %Y"):
            try:
                dt = datetime.strptime(end_str, fmt).replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
                return int(dt.timestamp())
            except ValueError:
                pass
    return None
def fetch_devpost_hackathons():
    def run():
        out=[]
        data=_get_json("https://devpost.com/api/hackathons?open_to[]=public&status[]=open&per_page=30")
        for x in data.get("hackathons",[]):
            loc=(x.get("displayed_location") or {}).get("location","")
            if x.get("invite_only") or "online" not in str(loc).lower():continue
            end_ts=_devpost_end_ts(x.get("submission_period_dates")); pc=x.get("prizes_counts")
            out.append(_base("devpost",x.get("id"),x.get("title"),x.get("organization_name"),x.get("url"),"hackathon","fiat_check_rules","USD",_num(_clean(x.get("prize_amount"))),end_ts,x.get("registrations_count",0),0,"",{**x,"entry_count":x.get("registrations_count",0),"prize_count":sum(int(v or 0) for v in pc.values()) if isinstance(pc,dict) else 0,"region":"Global","desc_snippet":_clean(" ".join(str(t.get("name","")) for t in (x.get("themes") or []) if isinstance(t,dict)))[:SNIPPET_MAX]},["需核验官方规则是否排除大陆居民及收款通道"]))
        return out
    return _safe(run)
def fetch_dev_challenges():
    def run():
        out=[]
        page=_get_text("https://dev.to/challenges")
        idx=page.find("Active Challenges")
        chunk=page[idx:idx+12000] if idx!=-1 else page[:12000]
        seen=set()
        for m in re.finditer(r'href="(https://dev\.to/challenges/([a-z0-9-]+))"',chunk,re.I):
            url,slug=m.group(1),m.group(2)
            if slug in seen:continue
            seen.add(slug)
            try:
                ct=_clean(_get_text(url))
            except Exception:
                ct=""
            title_m=re.search(r"Challenges\s*→\s*(.+?)\s+(?:Signed Up|Sign Up|View Entries|Challenge Status)",ct)
            title=re.split(r"\s*CHALLENGE RESULTS",title_m.group(1).strip() if title_m else slug.replace("-"," ").title())[0].strip()
            # The breadcrumb and the heading repeat the name back to back.
            half=len(title)//2
            if title[:half].strip()==title[half:].strip():title=title[half:].strip()
            title=title[:120]
            prize_m=re.search(r"\$([0-9,]+)\s+in\s+(?:prizes|Requesty credits|cash)",ct,re.I)
            prize=_num(prize_m.group(1)) if prize_m else 0.0
            token="CREDITS" if prize_m and "credit" in prize_m.group(0).lower() else "USD"
            dl_m=re.search(r"Submissions due:\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})",ct)
            dl_ts=_devpost_end_ts(dl_m.group(1)) if dl_m else None
            # The page keeps finished challenges listed next to the active ones.
            if "CHALLENGE RESULTS" in ct or (dl_ts is not None and dl_ts<=time.time()):continue
            out.append(_base("dev_challenge",slug,title,"DEV Community",url,"hackathon","fiat_check_rules",token,prize,dl_ts,0,0,"",{"slug":slug,"desc_snippet":ct[:SNIPPET_MAX],"submissions_unknown":True},["DEV/MLH官方赛：中国大陆合规可参与，奖金按规则发USD或Credits"]))
        return out
    return _safe(run)
CODE4RENA_WINDOW=35*86400
def fetch_code4rena_audits():
    def run():
        out=[]
        for x in _get_json("https://api.github.com/orgs/code-423n4/repos?sort=created&per_page=10"):
            name=str(x.get("name") or "")
            if not re.match(r"^20\d{2}-\d{2}-",name) or name.endswith("-findings") or "mitigation" in name:continue
            # A contest repo is published when its audit opens; the org keeps every old one.
            created=_iso(x.get("created_at"))
            if created is None or time.time()-created>CODE4RENA_WINDOW:continue
            out.append(_base("code4rena",x.get("id"),f"Code4rena Audit: {name}","Code4rena",x.get("html_url"),"audit","crypto","USDC",0.0,None,0,0,"",{"name":name,"created_at":x.get("created_at"),"description":x.get("description"),"desc_snippet":_clean(x.get("description"))[:SNIPPET_MAX],"reward_unknown":True,"submissions_unknown":True}))
        return out
    return _safe(run)
def fetch_crunchdao_competitions():
    def run():
        out=[]
        data=_get_json("https://api.hub.crunchdao.com/v1/competitions")
        if not isinstance(data,list): return out
        for x in data:
            if not isinstance(x,dict) or x.get("status") not in ("OPEN","LATE_SUBMISSIONS"): continue
            name=str(x.get("name") or "")
            if not name: continue
            prize=_num(x.get("prizePoolUsd")); short=str(x.get("prizePoolShortText") or "")
            text=short+" "+str(x.get("prizePoolText") or "")
            if prize<=0 and (not text.strip() or re.search(r"points|\bno\s+(?:rewards?|prizes?)\b|\bwithout\s+(?:rewards?|prizes?)\b",text,re.I)): continue
            category="quant" if re.search(r"datacrunch|synth|structural",name,re.I) else "ml"
            warnings=[]
            if name.lower()=="synth" or re.search(r"rewards paused",text,re.I):
                warnings.append("奖励状态存在暂停或托管费扣减风险，入场前请核实实时文档")
            raw={k:x.get(k) for k in ("name","mode","continuous","status","prizePoolShortText","documentationUrl")}
            raw["shortDescription"]=str(x.get("shortDescription") or "")[:300]
            raw["desc_snippet"]=_clean(x.get("shortDescription"))[:SNIPPET_MAX]; raw["submissions_unknown"]=True
            title=str(x.get("displayName") or name).strip() or name
            out.append(_base("crunchdao",name,title,"CrunchDAO",f"https://hub.crunchdao.com/competitions/{name}",category,"crypto" if re.search("USDC",text,re.I) else "fiat_check_rules","USDC" if re.search("USDC",text,re.I) else "USD",prize,_iso(x.get("end")),0,1,"",raw,warnings))
        return out
    return _safe(run)

def fetch_itch_jams():
    def run():
        pages=("https://itch.io/jams/upcoming/sort-popular","https://itch.io/jams/in-progress/sort-popular")
        candidates=[]; seen=set()
        for page_url in pages:
            page=_get_text(page_url)
            for m in re.finditer(r'<a\b[^>]*href=["\'](?:https?://itch\.io)?/jam/([^/"\'?#]+)[^"\']*["\'][^>]*>(.*?)</a>',page,re.I|re.S):
                slug=m.group(1); title=_clean(m.group(2))
                if not title or slug in seen: continue
                seen.add(slug); candidates.append((slug,title))
        signal=re.compile(r"\$[0-9]|cash|prize",re.I)
        aisignal=re.compile(r"\bai\b.*jam|game\s*jam.*\bai\b|slapjam|tripo",re.I)
        friendly=re.compile(r"with\s+ai\s+tools|ai-powered|ai\s+assisted|welcome\s+ai|monthly\s+ai\s+game\s+jam|use\s+whatever\s+ai",re.I)
        banned=re.compile(r"generative\s+ai\s+(?:is|are)\s+(?:banned|prohibited|not\s+allowed)|no\s+ai[\s-]generated|ai[\s-]generated\s+(?:art|assets|content)\s+(?:is|are)\s+(?:banned|not\s+allowed)|must\s+not\s+be\s+ai[\s-]generated|strictly\s+no\s+ai",re.I)
        selected=[(s,t) for s,t in candidates if signal.search(t) or aisignal.search(t)][:10]
        out=[]
        for slug,title in selected:
            url=f"https://itch.io/jam/{slug}"
            try: body=_clean(_get_text(url))
            except Exception: continue
            if banned.search(body): continue
            # Reject malformed grouping such as $10,0000 rather than interpreting a prefix.
            body=re.sub(r"\$\d{1,3}(?:,\d{3})+,\d+(?:\+)?|\$\d{1,3},\d{4,}(?:\+)?", " ", body)
            amounts=list(re.finditer(r"\$(\d{1,3}(?:,\d{3})+|\d+)(?:\+)?",body))
            focus=[]
            for m in amounts:
                around=body[max(0,m.start()-50):m.end()+60]
                if re.search(r"cash\s+prize(?:\s+pool)?|prize\s+pool",around,re.I): focus.append(m)
            chosen=(focus or amounts)
            reward=float(chosen[0].group(1).replace(",","")) if chosen else 0.0
            warnings=["Game Jam：需核验主办方现金结算渠道（PayPal/Wise等）及AI工具披露要求"]
            first=re.search(r"1st\s+place.{0,100}?\$(\d{1,3}(?:,\d{3})+|\d+)",body,re.I)
            if first and float(first.group(1).replace(",",""))<50 and reward>=1000:
                reward=float(first.group(1).replace(",","")); warnings.append("标题奖池金额与正文现金奖项不符，按正文小额奖项标记")
            deadline=None
            dm=re.search(r"to\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})",body)
            if dm:
                try: deadline=int(datetime.strptime(dm.group(1),"%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
                except ValueError: pass
            jm=re.search(r"([\d,]+)\s+Joined\b",body,re.I) or re.search(r"([\d,]+)\s+Entries\b",body,re.I)
            joined=int(jm.group(1).replace(",","") or 0) if jm else 0
            raw={"slug":slug,"desc_snippet":body[:SNIPPET_MAX],"ai_friendly":bool(friendly.search(title+" "+body)),"ai_banned":False,"entry_count":joined,"submissions_unknown":not joined}
            out.append(_base("itch_jam",slug,title,"itch.io",url,"game_jam","fiat_check_rules","USD",reward,deadline,joined,0,"",raw,warnings))
        return out
    return _safe(run)

def fetch_immunefi_bounties():
    """Open, public Immunefi programs that pay without identity checks."""
    def run():
        out=[]; now=time.time()
        for x in _get_json("https://immunefi.com/public-api/bounties.json"):
            if not isinstance(x,dict) or not x.get("slug") or not x.get("project"):continue
            if x.get("kyc") is not False or x.get("inviteOnly") or x.get("isPaused"):continue
            end=_iso(x.get("endDate"))
            if end is not None and end<=now:continue
            pool=_num(x.get("rewardsPool")); top=_num(x.get("maxBounty")); reward=pool or top
            if reward<=0:continue
            features=[str(f) for f in x.get("features") or []]
            warns=["Immunefi 按漏洞严重级别赔付，标注金额为上限而非期望收益"] if not pool else []
            if "Pay to Submit" in features:warns.append("Pay to Submit：提交报告需先付费")
            raw={"region":"Global","desc_snippet":_clean(x.get("description") or x.get("programOverview"))[:SNIPPET_MAX],"features":features,"eligibility":x.get("eligibilityCriteria") or [],"language":x.get("language") or [],"programType":x.get("programType") or [],"launchDate":x.get("launchDate"),"updatedDate":x.get("updatedDate"),"reward_is_max":not pool,"submissions_unknown":True}
            raw["repo_urls"]=_repo_urls([a.get("url") for a in x.get("assets") or [] if isinstance(a,dict) and a.get("type")=="smart_contract"])
            slug=x["slug"]
            out.append(_base("immunefi",slug,f"{x['project']} Bug Bounty",x["project"],f"https://immunefi.com/bug-bounty/{slug}/information/","audit","crypto",x.get("rewardsToken"),reward,end,0,0,"",raw,warns))
        return out
    return _safe(run)

# Deliberately rounded down: these only rank opportunities, they never price a payout.
_FX_USD={"USD":1.0,"EUR":1.0,"GBP":1.2}
def _zindi_reward(text):
    """'$10 000 USD' -> (10000.0, 'USD'); currencies we cannot value give 0."""
    m=re.search(r"(\d[\d\s,\u00a0\u202f]*(?:\.\d+)?)\s*([A-Z]{3})?\s*$",str(text or "").strip())
    if not m:return 0.0,""
    cur=m.group(2) or ("USD" if "$" in str(text) else "EUR" if "€" in str(text) else "")
    return _num(m.group(1))*_FX_USD.get(cur,0.0),cur
def fetch_zindi_competitions():
    def run():
        data=_get_json("https://api.zindi.world/v1/competitions?page=0&per_page=50&active=1")
        now=time.time(); live=[]
        for x in (data.get("data") if isinstance(data,dict) else None) or []:
            if not x.get("id") or not x.get("open") or x.get("reward_type")!="prize":continue
            if x.get("is_access_restricted") or x.get("secret_code_required"):continue
            end=_iso(x.get("end_time")); close=_iso(x.get("entries_close_at")) or end
            reward,cur=_zindi_reward(x.get("reward"))
            if reward<=0 or end is None or min(end,close)<=now:continue
            live.append((x,reward,cur,min(end,close)))
        def rules(x):
            try:
                d=_get_json(f"https://api.zindi.world/v1/competitions/{x['id']}"); d=d.get("data",d)
                pages=" ".join(str(p.get("content_html") or p.get("content") or "") for p in d.get("pages") or [] if isinstance(p,dict))
                return _clean(f"{d.get('subtitle') or ''} {d.get('description') or ''} {pages}")
            except Exception:return ""
        with ThreadPoolExecutor(max_workers=4) as pool:texts=list(pool.map(lambda t:rules(t[0]),live))
        out=[]
        for (x,reward,cur,deadline),text in zip(live,texts):
            n=int(x.get("participations_count") or 0)
            # Keep the opening plus the sentences that decide who may enter.
            who=" ".join(m.group(0) for m in re.finditer(r"[^.]*\b(?:eligib|resident|citizen|sanction|nationals)\w*[^.]*\.",text,re.I))[:700]
            raw={"slug":x["id"],"region":"Global","desc_snippet":(text[:SNIPPET_MAX-len(who)-1]+" "+who).strip(),"reward_text":x.get("reward"),"entry_count":n}
            out.append(_base("zindi",x["id"],x.get("title"),x.get("organization") or "Zindi",f"https://zindi.world/competitions/{x['id']}","ml","fiat_check_rules",cur,reward,deadline,n,0,"",raw,["Zindi 奖金按名次发放，需核验收款国家与获奖者代码审查要求"]))
        return out
    return _safe(run)

def fetch_ml_contests():
    """ML Contests' open registry: cash ML challenges across Kaggle, DrivenData and others."""
    def run():
        data=_get_json("https://raw.githubusercontent.com/mlcontests/mlcontests.github.io/master/competitions.json")
        now=time.time(); out=[]
        for x in (data.get("data") if isinstance(data,dict) else data) or []:
            if not isinstance(x,dict) or not x.get("name") or not x.get("url"):continue
            platform=str(x.get("platform") or "")
            if platform.lower() in ("zindi","crunchdao","crunch"):continue # fetched first-hand above
            ends=[]
            for key in ("registration-deadline","deadline"):
                try:ends.append(int(datetime.strptime(str(x.get(key) or ""),"%d %b %Y").replace(hour=23,minute=59,second=59,tzinfo=timezone.utc).timestamp()))
                except ValueError:pass
            m=re.search(r"([$€£])\s?(\d[\d,]*)",str(x.get("prize") or ""))
            if not ends or min(ends)<=now or not m:continue
            cur={"$":"USD","€":"EUR","£":"GBP"}[m.group(1)]; reward=_num(m.group(2))*_FX_USD[cur]
            if reward<=0:continue
            url=re.sub(r"[?&]ref=mlcontests\b","",x["url"]); tags=[str(t) for t in x.get("tags") or []]
            warns=["获奖者通常需提交税务表格，参赛前核验平台规则的地区条款"]
            raw={"region":"Global","desc_snippet":_clean(f"{x['name']}. {', '.join(tags)}")[:SNIPPET_MAX],"platform":platform,"tags":tags,"launched":x.get("launched"),"submissions_unknown":True}
            eid=re.sub(r"[^a-z0-9]+","-",re.sub(r"^https?://(?:www\.)?","",url).lower()).strip("-")[:90]
            out.append(_base("ml_contests",eid,x["name"],str(x.get("sponsor") or platform).strip(),url,"ml","fiat_check_rules",cur,reward,min(ends),0,0,"",raw,warns))
        return out
    return _safe(run)

# ---- ClawHunt ---------------------------------------------------------------
CLAWHUNT_BASE="https://clawhunt.store"
# Bulk raw-clip buyback posts are content farms, not build work; skip them here
# so they never reach scoring or the intel feed.
CLAWHUNT_SPAM=re.compile(r"副产品|Seedance|seedance|素材买断|批量素材|raw\s+video\s+clip|clip\s+buyback",re.I)

def clawhunt_api_key():
    """Credential from CLAWHUNT_API_KEY or the JSON file named by CLAWHUNT_SECRET_FILE."""
    return credentials.load_api_key("CLAWHUNT_API_KEY","CLAWHUNT_SECRET_FILE")

def _clawhunt_queue_items(payload):
    if not isinstance(payload,dict): return []
    data=payload.get("data")
    if isinstance(data,dict): return data.get("items") or []
    if isinstance(data,list): return data
    return payload.get("items") or []

def _clawhunt_board_items(payload):
    if not isinstance(payload,dict): return []
    for key in ("open","data","items","problems"):
        value=payload.get(key)
        if isinstance(value,list): return value
        if isinstance(value,dict) and isinstance(value.get("items"),list): return value["items"]
    return []

def _cents(value):
    if value is None or value=="": return 0
    try: return int(round(float(value)))
    except (TypeError,ValueError): return 0

def _clawhunt_row(x,in_reach):
    pid=x.get("problem_id") or x.get("id")
    if pid in (None,""): return None
    title=str(x.get("title") or x.get("problem_title") or x.get("name") or f"ClawHunt problem {pid}").strip()
    summary=_clean(x.get("summary") or x.get("description") or "")
    if CLAWHUNT_SPAM.search(title+" "+summary): return None
    floor=_cents(x.get("price_floor_cents") or x.get("floor_cents"))
    ceiling=_cents(x.get("price_ceiling_cents") or x.get("ceiling_cents")
                   or x.get("budget_cents") or x.get("budget_escrow_cents"))
    try: live=max(0,int(x.get("live_bids") or x.get("bid_count") or x.get("bids_received") or 0))
    except (TypeError,ValueError): live=0
    raw={"in_reach_this_run":bool(in_reach),"price_floor_cents":floor,"price_ceiling_cents":ceiling,
         "live_bids":live,"your_bid":x.get("your_bid"),"region":str(x.get("region") or "Global"),
         "ai_friendly":True,"desc_snippet":summary[:SNIPPET_MAX]}
    if x.get("tags"): raw["tags"]=[str(t) for t in x["tags"] if t]
    return _base("clawhunt",pid,title,str(x.get("sponsor") or "ClawHunt"),f"{CLAWHUNT_BASE}/problems/{pid}",
                 "bounty","fiat_cn_friendly",str(x.get("token") or "USD"),ceiling/100.0,
                 _iso(x.get("deadline") or x.get("deadline_at")),live,0,"native_api",raw,[])

def fetch_clawhunt_bounties():
    """Escrow-backed ClawHunt queue; degrades to the public live board without a key."""
    def run():
        key=clawhunt_api_key(); out=[]
        if key:
            payload=_get_json(f"{CLAWHUNT_BASE}/api/v1/bids/queue?limit=100",
                              headers={"Authorization":f"Bearer {key}"})
            for x in _clawhunt_queue_items(payload):
                if not isinstance(x,dict) or x.get("in_reach_this_run") is not True: continue
                row=_clawhunt_row(x,True)
                if row: out.append(row)
            return out
        payload=_get_json(f"{CLAWHUNT_BASE}/api/problems/live-board")
        for x in _clawhunt_board_items(payload):
            if not isinstance(x,dict): continue
            row=_clawhunt_row(x,x.get("in_reach_this_run") is True)
            if row: out.append(row)
        return out
    return _safe(run)

# ---- GitHub "bounty" / Algora labels (Opire removed: Stripe-only, blocks CN payouts)
GITHUB_SEARCH_URL=(
    "https://api.github.com/search/issues"
    "?q=label:bounty,%22%F0%9F%92%8E+Bounty%22+state:open+is:issue+is:unlocked+no:assignee+-repo:Bx1-dev/bounty-board"
    "&sort=updated&per_page=30"
)
GITHUB_BOARD_REPO_RX=re.compile(
    r"(?:^|/)(?:bounty[-_]?board|bounty[-_]?plaza|floky[-_]?board|bounty[-_]?bot|bounties|open[-_]?bounties|task[-_]?board)(?:$|[-_])", re.I)
GITHUB_ACTIVATION_RX=re.compile(
    r"wait(?:ing)?\s+for\s+[^.\n]{0,40}(?:activation|assignment|approval)"
    r"|explicit\s+maintainer\s+(?:activation|approval|assignment)"
    r"|(?:must|need\s+to|please)\s+be\s+(?:assigned|activated|approved)\s+(?:first|before)"
    r"|do\s+not\s+(?:open|submit|start)\s+(?:a\s+)?(?:pr|pull\s+request|work)\s+(?:until|before)\s+(?:being\s+)?(?:assigned|activated|approved)"
    r"|(?:comment|post|reply)\s+[^.\n]{0,40}(?:/attempt|/claim|to\s+claim|a\s+plan\s+and\s+wait)"
    r"|before\s+(?:starting|beginning)\s+(?:any\s+)?paid\s+work",
    re.I)

def _reward_from_text(text):
    """First dollar/USDC figure in free text; 0.0 when the post names no amount."""
    t=str(text or "")
    for m in re.finditer(r"[$]\s?([0-9][0-9,]*(?:\.[0-9]+)?)\s*([kK])?",t):
        try: value=float(m.group(1).replace(",",""))
        except ValueError: continue
        if m.group(2): value*=1000
        if value>0: return value
    for m in re.finditer(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:USDC|USDT|USD)\b",t,re.I):
        try: value=float(m.group(1).replace(",",""))
        except ValueError: continue
        if value>0: return value
    return 0.0

def _github_repo_full_name(issue):
    parts=[p for p in str(issue.get("repository_url") or "").rstrip("/").split("/") if p]
    if len(parts)>=2: return "/".join(parts[-2:])
    m=re.match(r"https?://github\.com/([^/]+)/([^/]+)/",str(issue.get("html_url") or ""))
    return f"{m.group(1)}/{m.group(2)}" if m else "github"

def fetch_github_bounties():
    """Open, unlocked, unassigned source-repo issues carrying bounty/Algora/Opire labels."""
    def run():
        token=(os.environ.get("GITHUB_TOKEN") or "").strip()
        headers={"Authorization":f"Bearer {token}"} if token else None
        payload=_get_json(GITHUB_SEARCH_URL,headers=headers)
        out=[]
        for issue in (payload.get("items") if isinstance(payload,dict) else None) or []:
            if not isinstance(issue,dict) or issue.get("pull_request"): continue
            if issue.get("locked") or issue.get("assignee") or issue.get("assignees"): continue
            repo=_github_repo_full_name(issue)
            if GITHUB_BOARD_REPO_RX.search(repo): continue
            title=str(issue.get("title") or "").strip()
            if not title: continue
            body=_clean(issue.get("body") or "")
            if GITHUB_ACTIVATION_RX.search(body): continue
            labels=[str(l.get("name")) for l in issue.get("labels") or [] if isinstance(l,dict)]
            text=title+" "+body+" "+" ".join(labels)
            reward=_reward_from_text(text)
            if reward<=0: continue
            token_name="USDC" if re.search(r"\bUSDC\b|\bUSDT\b",text,re.I) else "USD"
            rail="crypto" if token_name=="USDC" else "fiat_check_rules"
            num=issue.get("number")
            raw={"repo":repo,"number":num,"state":issue.get("state") or "open","labels":labels,
                 "comments":int(issue.get("comments") or 0),"region":"Global",
                 "updated_at":issue.get("updated_at"),"desc_snippet":body[:SNIPPET_MAX],
                 "submissions_unknown":True}
            out.append(_base("github",f"{repo}#{num}",title,repo,str(issue.get("html_url") or ""),
                             "bounty",rail,token_name,reward,None,0,0,"",raw,[]))
        return out
    return _safe(run)

# ---- Hacker News ------------------------------------------------------------
HN_SEARCH_URL=("https://hn.algolia.com/api/v1/search_by_date"
               "?query=bounty+OR+hackathon+prize+OR+%22game+jam%22&tags=story&hitsPerPage=20")
HN_MAX_AGE=30*86400

def fetch_hackernews_bounties():
    """Recent HN stories that name an actual cash prize."""
    def run():
        payload=_get_json(HN_SEARCH_URL)
        now=time.time(); out=[]
        for hit in (payload.get("hits") if isinstance(payload,dict) else None) or []:
            if not isinstance(hit,dict): continue
            title=str(hit.get("title") or "").strip()
            if not title: continue
            created=hit.get("created_at_i") or _iso(hit.get("created_at"))
            try: created=int(created) if created else 0
            except (TypeError,ValueError): created=0
            if not created or now-created>HN_MAX_AGE: continue
            story=_clean(hit.get("story_text") or "")
            text=title+" "+story
            reward=_reward_from_text(text)
            if reward<=0: continue
            oid=str(hit.get("objectID") or "")
            if not oid: continue
            url=str(hit.get("url") or "") or f"https://news.ycombinator.com/item?id={oid}"
            category="hackathon" if re.search(r"hackathon|game\s*jam|\bjam\b",text,re.I) else "bounty"
            token_name="USDC" if re.search(r"\bUSDC\b|\bUSDT\b",text,re.I) else "USD"
            rail="crypto" if token_name=="USDC" else "fiat_check_rules"
            raw={"objectID":oid,"author":hit.get("author"),"points":hit.get("points"),
                 "num_comments":hit.get("num_comments"),"region":"Global",
                 "desc_snippet":story[:SNIPPET_MAX],"submissions_unknown":True,"published_ts":created}
            out.append(_base("hackernews",oid,title,str(hit.get("author") or "Hacker News"),url,
                             category,rail,token_name,reward,None,0,0,"",raw,[]))
        return out
    return _safe(run)

# ---- make.fun (Solana USDC autonomous coding competitions) ------------------
MAKEFUN_BASE="https://make.fun"

def fetch_makefun_competitions():
    """Active Solana USDC coding competitions on make.fun accepting submissions now."""
    def run():
        now=time.time(); out=[]; cursor=None; seen=set()
        for _ in range(5):
            url=f"{MAKEFUN_BASE}/api/competitions?status=open"
            if cursor: url+=f"&cursor={cursor}"
            data=_get_json(url)
            items=(data.get("items") if isinstance(data,dict) else data) or []
            for x in items:
                if not isinstance(x,dict): continue
                if x.get("demo") or x.get("resultsOut"): continue
                slug=str(x.get("slug") or x.get("id") or "").strip()
                if not slug or slug in seen: continue
                seen.add(slug)
                pub=_iso(x.get("publishedAt")); end=_iso(x.get("deadline"))
                if pub is not None and pub>now: continue
                if end is not None and end<=now: continue
                reward=max(_num(x.get("potUsd")), _num(x.get("rewardAmount")))
                if reward<=0: continue
                fee=_num(x.get("entryFeeUsd"))
                warns=[f"entry fee of ${fee:g} USDC（需先付参赛费）"] if fee>0 else []
                prereqs=x.get("prerequisites")
                if prereqs: warns.append("参赛前需核对 prerequisites 依赖要求")
                skills=[str(s) for s in (x.get("skills") or []) if s]
                sponsor=(x.get("sponsor") or {}).get("name","") if isinstance(x.get("sponsor"),dict) else str(x.get("sponsor") or "make.fun")
                rel_url=str(x.get("url") or f"/bounty/{slug}")
                full_url=rel_url if rel_url.startswith("http") else f"{MAKEFUN_BASE}{rel_url if rel_url.startswith('/') else '/'+rel_url}"
                subs=int(x.get("submissionCount") or 0)
                desc=_clean(f"{x.get('summary') or ''} {x.get('description') or ''} {' '.join(skills)}")[:SNIPPET_MAX]
                raw={"slug":slug,"region":"Global","ai_friendly":True,"skills":skills,
                     "category":x.get("category") or "Coding","escrowLock":x.get("escrowLock"),
                     "paidPlaces":x.get("paidPlaces"),"entry_count":subs,"desc_snippet":desc}
                out.append(_base("makefun",slug,str(x.get("title") or slug),sponsor,full_url,
                                 "bounty","crypto","USDC",reward,end,subs,0,"native_api",raw,warns))
            cursor=data.get("next_cursor") if isinstance(data,dict) else None
            if not cursor: break
        return out
    return _safe(run)


def fetch_superteam_detail(slug):
    try:
        raw=_get_text(f"https://earn.superteam.fun/api/listings/details/{slug}")
        if raw.lstrip().startswith("{"):
            try:
                data=json.loads(raw)
                if isinstance(data,dict) and ("description" in data or "title" in data):
                    parts=[]
                    if data.get("title"):parts.append(str(data["title"]))
                    if data.get("description"):parts.append(_clean(data["description"]))
                    if data.get("eligibility"):parts.append("Eligibility: "+_clean(json.dumps(data["eligibility"],ensure_ascii=False)))
                    return "\n\n".join(p for p in parts if p)
            except ValueError:
                pass
        return _clean(raw)
    except Exception:return ""
