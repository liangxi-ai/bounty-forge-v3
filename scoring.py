"""Transparent deterministic opportunity scoring."""
from __future__ import annotations
import json, re, time
POSITIVE=re.compile(r"build|agent|dev|code|sdk|api|tool|protocol|audit|security|analytics|deep dive|research|hackathon|route|bot|quant|ml|forecast|game|html5|browser|3d|ai",re.I)
NEGATIVE=re.compile(r"twitter thread|retweet|meme|internship|share your trading|video reel|in-person|referral|giveaway",re.I)
DEPOSIT_TRAP=re.compile(r"fund your agent wallet|at least \d+\s*usdc|minimum.*volume|100,000 of transaction volume|production volume is counted",re.I)
REGIONAL_GRANT=re.compile(r"\b(australia|korea|uae|georgia|poland|ireland|malaysia|vietnam|thailand|uk|united kingdom|nigeria|india|turkey|germany|japan|france|brazil|mexico|canada|balkan|philippines|indonesia|singapore|spain|italy|europe|africa|latam|africa|argentina|colombia|kenya|ghana|pakistan|kazakhstan|netherlands|usa|ukraine)\b",re.I)
FIAT_WARNING="需核验官方规则是否排除大陆居民及收款通道"


# ---- Trap detection -------------------------------------------------------------
_CN=r"(?:mainland\s+)?(?:china|chinese|prc)\b"
GEO_TRAPS=(
    ("geo:china_excluded",re.compile(r"(?:\bexclud(?:es?|ed|ing)|\bexcept(?:ing)?|\bnot\s+(?:open|available|eligible|permitted)|\bineligible|\bprohibited|\brestricted\s+(?:countries|territories|jurisdictions))\b[^.!?]{0,140}?\b"+_CN+r"|\b"+_CN+r"[^.!?]{0,80}\b(?:not\s+(?:eligible|permitted|allowed)|ineligible|excluded|prohibited)",re.I)),
    ("geo:us_only",re.compile(r"\b(?:US|USA|United States|U\.S\.)[- ](?:only|based only|residents only|citizens only)\b|(?i:\b(?:only\s+(?:open\s+)?to|open\s+only\s+to|must\s+be|limited\s+to|restricted\s+to)\b[^.!?]{0,60}?\b(?:legal\s+)?(?:US|USA|United\s+States)\s+(?:citizens?|residents?|persons?|nationals?)\b|\bresidents?\s+of\s+the\s+(?:50\s+|fifty\s+)?United\s+States\s+only\b|\b(?:open\s+only\s+to|only\s+open\s+to|must\s+be|limited\s+to)\b[^.!?]{0,40}?\bresidents?\s+of\s+the\s+(?:50\s+|fifty\s+)?United\s+States\b)")),
    ("geo:eu_only",re.compile(r"\b(?:EU|EEA|European Union|Europe)[- ](?:only|residents only|citizens only)\b|(?i:\b(?:only\s+open\s+to|open\s+only\s+to|must\s+be|limited\s+to)\b[^.!?]{0,60}?\b(?:EU|EEA|European)\s+(?:citizens?|residents?|nationals?)\b)")),
    ("geo:uk_only",re.compile(r"\b(?:UK|United Kingdom)[- ](?:only|residents only|citizens only)\b|(?i:\b(?:only\s+open\s+to|open\s+only\s+to|must\s+be|limited\s+to)\b[^.!?]{0,60}?\b(?:UK|British)\s+(?:citizens?|residents?|nationals?)\b)")),
    ("geo:canada_only",re.compile(r"\bCanada[- ](?:only|residents only)\b|(?i:\b(?:only\s+open\s+to|open\s+only\s+to|must\s+be|limited\s+to)\b[^.!?]{0,60}?\b(?:Canadian\s+(?:citizens?|residents?)|residents?\s+of\s+Canada)\b)")),
)
OFAC=re.compile(r"\bOFAC\b|\bsanction(?:ed|s)\s+(?:countr|jurisdiction|territor|region|person|list)",re.I)
AI_BAN=re.compile(r"\bno\s+(?:generative\s+)?ai\b(?!\s+(?:experience|knowledge|background|skills?|expertise|required|needed|ban|bans|restrictions?|limits?)\b)|\bai[\s-](?:generated|assisted)\s+(?:\w+\s+){0,3}?(?:is|are|will\s+be)\s+(?:strictly\s+)?(?:prohibited|banned|forbidden|disqualified|not\s+(?:allowed|permitted|accepted))|\b(?:generative\s+)?ai\s+(?:tools?\s+)?(?:is|are)\s+(?:strictly\s+)?(?:prohibited|banned|forbidden|not\s+(?:allowed|permitted))|\bhuman[\s-]made\s+(?:only|entries\s+only|work\s+only)|\bonly\s+human[\s-]made\b|\bmust\s+not\s+be\s+ai[\s-]generated|禁止\s*AI",re.I)
KYC_DOCS=re.compile(r"\bW-?9\b|\bSSN\b|\bsocial\s+security\s+number|\bgovernment[\s-]issued\s+(?:photo\s+)?id|\bgovernment\s+id\b|(?<!no )(?<!without )\bKYC\s+(?:is\s+)?(?:required|mandatory|verification)|\bmust\s+(?:complete|pass|undergo)\s+(?:a\s+)?KYC",re.I)
VOLUME_TRAP=re.compile(r"(?<!no )\bentry\s+fee\s+(?:of|is|:)|\bpay\s+to\s+submit|\bdeposit\s+(?:of\s+)?(?:at\s+least|a\s+minimum|\$?\d)|\bminimum\s+(?:trading\s+)?(?:volume|deposit)|\btrading\s+volume\s+(?:of|competition|requirement)|提交押金",re.I)
CASH_POOL=re.compile(r"[$€£]\s?\d|\b\d[\d,]*\s*(?:USDC|USDT|USD|EUR)\b|\bprize\s+pool\b|\bequity\b|\bgrants?\b",re.I)
NO_PRIZE=re.compile(r"\bno\s+(?:cash\s+)?prizes?\b|\bfor\s+exposure\b|\bbragging\s+rights\b|\bunpaid\b",re.I)
GEO_LABEL={"geo:china_excluded":"明确排除中国大陆居民","geo:us_only":"仅限美国居民","geo:eu_only":"仅限欧盟居民","geo:uk_only":"仅限英国居民","geo:canada_only":"仅限加拿大居民"}
OPEN_REGIONS={"","global","worldwide","international","china","asia"}
# OFAC boilerplate is on most legitimate US-run programs and does not name China, so
# it costs points and shows up as a flag without disqualifying the target by itself.
FATAL_FLAGS=frozenset(GEO_LABEL)|{"geo:region_locked","ai:banned"}
def is_fatal(flags): return any(f in FATAL_FLAGS for f in flags or [])

# ---- Skill fit -------------------------------------------------------------------
SKILLS=(
    ("网页小游戏",re.compile(r"\bhtml5\b|\bcanvas\b|\bwebgl\b|\bbrowser[\s-]+(?:based\s+)?games?\b|\bweb\s+games?\b|\bindie\s+games?\b|\bgame\s*jams?\b|\bgamejam\b",re.I)),
    ("自动化与智能体工具",re.compile(r"\bpython\b|\bautomat(?:ion|e|ed)\b|\bcli\b|\bcommand[\s-]line\b|\bmcp\b|\bagentic\b|\bai\s+agents?\b|\bagent\s+tool(?:s|ing)\b",re.I)),
    ("交互式网页前端",re.compile(r"\bweb\s*apps?\b|\bfront[\s-]?end\b|\binteractive\b|\bdashboards?\b|\bdata\s+visuali[sz]ation\b",re.I)),
    ("数据与量化管线",re.compile(r"\bquant(?:itative)?\b|\bdata\s+pipelines?\b|\btime[\s-]series\b|\bforecast(?:ing)?\b|\bbacktest\w*\b",re.I)),
    ("浏览器原生游戏工程",re.compile(r"网页游戏|浏览器原生|平台跳跃|卡牌|解谜|\bphaser\b|\bvisual\s+coding\b|可运行游戏工程|browser[\s-]native|\bplatformer\b|\bpuzzle\b|\bcard\s+game\b",re.I)),
    ("3D与多媒体生产",re.compile(r"\bblender\b|\bffmpeg\b|\btts\b|text[\s-]to[\s-]speech|三维|资产管线|渲染管线|\brender(?:ing)?\s+pipeline\b|video\s+pipeline",re.I)),
    ("自动化验收与评测",re.compile(r"\bplaywright\b|\bselenium\b|\bsmoke\s+suite\b|端到端测试|自动化验收|\beval(?:uation)?\s+harness\b|playtest\s+rubric",re.I)),
)

def match_skills(text, snippet=""):
    """Labels of the skill groups matching a title (or its description)."""
    title=str(text or ""); body=str(snippet or "")
    return [label for label,rx in SKILLS if rx.search(title) or (body and rx.search(body))]

def _tier(s): return "S" if s>=75 else "A" if s>=60 else "B" if s>=45 else "C"
def score_opportunity(item, now_ts=None):
    now=int(time.time() if now_ts is None else now_ts); d=item.get("deadline_ts")
    try: d=None if d in (None,"") else int(d)
    except (TypeError,ValueError): d=None
    if d is not None and d<=now: return {"score":0.0,"tier":"C","reasons":[],"warnings":["已截止"],"ev_usd":None,"trap_flags":["expired"],"fit_score":0}
    s=0.0; reasons=[]; warnings=[]; flags=[]
    raw_obj=item.get("raw") if isinstance(item.get("raw"),dict) else None
    if raw_obj is None and isinstance(item.get("raw_json"),str) and item.get("raw_json"):
        try: raw_obj=json.loads(item["raw_json"])
        except ValueError: raw_obj=None
    if not isinstance(raw_obj,dict): raw_obj={}
    blind=raw_obj.get("submissions_unknown") is True
    def trap(flag,points,reason,warning):
        nonlocal s
        if flag in flags: return
        flags.append(flag)
        if points: s-=points; reasons.append(f"{reason} -{points}")
        if warning and warning not in warnings: warnings.append(warning)
    rail=item.get("payout_rail","crypto")
    if rail=="crypto": s+=30; reasons.append("加密货币打款 +30")
    elif rail=="fiat_cn_friendly": s+=28; reasons.append("境内友好法币打款 +28")
    else: s+=8; reasons.append("法币/支票规则打款 +8"); warnings.append(FIAT_WARNING)
    if item.get("kyc_required"): s-=25; reasons.append("要求KYC核验 -25"); warnings.append("要求KYC核验"); flags.append("kyc:required")
    else: s+=10; reasons.append("无需KYC +10")
    try: r=float(item.get("reward_usd") or 0)
    except (TypeError,ValueError): r=0
    points=18 if r>=10000 else 14 if r>=1000 else 9 if r>=300 else 4 if r>0 else 0
    if points: s+=points; reasons.append(f"奖金规模 +{points}")
    try: n=max(0,int(item.get("submissions") or 0))
    except (TypeError,ValueError): n=0
    # Direct escrow auto-select: the buyer already committed the money and only
    # reaches a handful of agents, so competition is structurally thin.
    if item.get("source")=="clawhunt" and raw_obj.get("in_reach_this_run") is True and n<=35:
        s+=12; reasons.append("托管直选可自动中标 +12")
    if item.get("source")=="makefun" and n<=30:
        s+=10; reasons.append("make.fun链上USDC自动评测 +10")
    if str(item.get("agent_access") or "")=="native_api":
        s+=8; reasons.append("原生 API 接入 +8")
    if blind and n==0: s+=4; reasons.append("参赛人数未公开 +4")
    elif n<=10: s+=20; reasons.append("提交数≤10 +20")
    elif n<=30: s+=12; reasons.append("提交数≤30 +12")
    elif n<=80: s+=4; reasons.append("提交数≤80 +4")
    elif n>500: s-=25; reasons.append("提交数>500 -25")
    elif n>150: s-=15; reasons.append("提交数>150 -15")
    if d is None: s+=6; reasons.append("无截止日期 +6")
    else:
        days=(d-now)/86400
        if 3<=days<=30: s+=15; reasons.append("剩余3~30天 +15")
        elif 1<=days<3: s+=6; reasons.append("剩余1~3天 +6")
        elif days<1: s-=18; reasons.append("剩余不足1天 -18")
    text=str(item.get("title", ""))+" "+str(item.get("category", ""))+" "+str(item.get("type", ""))
    pos_hits=len({m.lower() for m in POSITIVE.findall(text)})
    if pos_hits:
        pos_pts=min(18, pos_hits*3)
        s+=pos_pts; reasons.append(f"题材匹配 +{pos_pts}")
    if NEGATIVE.search(text): s-=25; reasons.append("疑似低门槛题材 -25"); warnings.append("疑似低门槛内卷/社媒水单或地域岗位")
    if str(item.get("category","")).lower()=="grant" and REGIONAL_GRANT.search(str(item.get("title",""))):
        s-=22; reasons.append("地区定向Grant -22"); warnings.append("地区定向 Grant，需核对当地居住资格"); flags.append("geo:region_locked")
    if isinstance(raw_obj,dict):
        if raw_obj.get("ai_friendly") is True:
            s+=6; reasons.append("明确欢迎AI工具 +6")
        region=str(raw_obj.get("region") or "").strip()
        if region.lower() not in OPEN_REGIONS:
            s-=30; reasons.append(f"地区限制({region}) -30")
            w=f"地区限制：{region}"
            if w not in warnings: warnings.append(w)
            if region.lower() not in OPEN_REGIONS: flags.append("geo:region_locked")
        snippet=str(raw_obj.get("desc_snippet") or "")
        if snippet and DEPOSIT_TRAP.search(snippet):
            s-=25; reasons.append("需垫资或刷交易量 -25")
            flags.append("deposit:volume"); w="疑似需先垫资或刷链上交易量"
            if w not in warnings: warnings.append(w)
    for w in item.get("warnings",[]) or []:
        if any(term in str(w) for term in ("暂停", "托管费")):
            s-=20; reasons.append("奖励暂停或含费用风险 -20")
            break
    for w in item.get("warnings",[]) or []:
        if w not in warnings: warnings.append(w)

    category=str(item.get("category","")).lower(); snippet=str(raw_obj.get("desc_snippet") or "")
    # Only the source's own words are scanned; warnings written here never match these.
    prose=" ".join([str(item.get("title") or ""),snippet]+[str(w) for w in item.get("warnings") or []])
    prose=re.sub(r"\bU\.\s?S\.(?:\s?A\.)?","US",prose); prose=re.sub(r"\bU\.\s?K\.","UK",prose)
    for flag,rx in GEO_TRAPS:
        if rx.search(prose):
            trap(flag,0 if any(f.startswith("geo:") for f in flags) else 35,"地区排除("+GEO_LABEL[flag]+")","地区排除："+GEO_LABEL[flag])
    if OFAC.search(prose): trap("geo:ofac",0 if any(f.startswith("geo:") for f in flags) else 35,"含OFAC/制裁条款","含 OFAC/制裁地区条款，需核对收款资格")
    if raw_obj.get("ai_banned") is True or AI_BAN.search(prose): trap("ai:banned",40,"禁止AI参与","禁止AI参与")
    if VOLUME_TRAP.search(prose): trap("deposit:volume",25,"需付费、押金或刷量","疑似需付费、押金或刷交易量才能参与")
    if KYC_DOCS.search(prose): trap("kyc:documents",0 if item.get("kyc_required") else 30,"需证件/税表核验","要求证件、税表或KYC材料")

    if r<=0 and category!="grant" and (raw_obj or category!="bounty"):
        if raw_obj.get("reward_unknown"): trap("reward:unknown",5,"奖金未公布","奖金未在接口公布，需看官方页")
        elif NO_PRIZE.search(prose) or not CASH_POOL.search(prose): trap("reward:unpaid",20,"无现金奖励","无明确现金奖励，疑似仅曝光")
    if str(item.get("token") or "").upper()=="CREDITS": trap("reward:credits",12,"奖励为平台额度","奖励为平台额度而非现金")
    if raw_obj.get("reward_is_max") is True: s-=15; reasons.append("奖金为上限而非奖池 -15")

    # Expected value: an even split of the pot, known only when the field size is.
    ev=round(r/n,2) if r>0 and n>0 and raw_obj.get("reward_is_max") is not True else None
    if ev is not None:
        bonus=10 if ev>=1000 else 7 if ev>=300 else 4 if ev>=150 else 0
        if bonus: s+=bonus; reasons.append(f"人均期望${ev:g} +{bonus}")
        if ev<25 and n>300:
            # 301-500 entrants lands on the same total as >500, so scores never rise with crowding.
            extra=15 if n>1000 else 10 if n<=500 else 0
            trap("crowd:bloodbath",extra,"人海低期望值",f"人海战：{n}人争夺，人均期望仅${ev:g}")

    title=str(item.get("title") or ""); fit=0
    for label,rx in SKILLS:
        pts=5 if rx.search(title) else 2 if rx.search(snippet) else 0
        if pts: fit+=pts; reasons.append(f"擅长领域({label}) +{pts}")
    s+=fit
    s=max(0.0,min(100.0,float(s)))
    return {"score":s,"tier":_tier(s),"reasons":reasons,"warnings":warnings,"ev_usd":ev,"trap_flags":flags,"fit_score":min(100,fit*10)}
