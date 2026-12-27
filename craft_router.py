"""Tiered craft router: one execution engine plus the multimodal pipeline steps.

Privacy is the hard constraint: anything that is not explicitly ``public`` stays
on the local forge and never touches a provider that shares traffic with model
training (openhands / pirten).
"""
from __future__ import annotations

import re

ENGINE_PUBLIC_PRIMARY = "openhands_opus_5_6"
ENGINE_PUBLIC_BACKUP = "pirten_gpt_6_3"
ENGINE_LOCAL = "local_forge"
ENGINE_CHAIN = (ENGINE_PUBLIC_PRIMARY, ENGINE_PUBLIC_BACKUP, ENGINE_LOCAL)
SHARED_TRAINING_ENGINES = (ENGINE_PUBLIC_PRIMARY, ENGINE_PUBLIC_BACKUP)
PUBLIC_PRIVACY = frozenset({"public", "open", ""})
HIGH_VALUE_USD = 500.0

BASE_STEPS = ("scaffold", "implement", "unit_tests")
MULTIMODAL_STEPS = ("image", "tts", "search", "video", "blender")

GAME_RX = re.compile(
    r"\bcanvas\b|\bwebgl\b|\bphaser\b|网页游戏|浏览器原生|可运行游戏工程|平台跳跃|卡牌|解谜"
    r"|browser[\s-]+game|platformer|puzzle|card\s+game|game\s*jam|\bgame\b|游戏", re.I)
WEB_RX = re.compile(
    r"\bweb\s*app\b|\bfront[\s-]?end\b|前端|dashboard|数据可视化|visual\s+coding|interactive|交互", re.I)
MODEL3D_RX = re.compile(r"\bblender\b|\b3d\b|三维|及时渲染|render(?:ing)?\s+pipeline|资产管线", re.I)
VIDEO_RX = re.compile(r"\bvideo\b|\bffmpeg\b|视频|转码|trailer|演示视频|demo\s+video", re.I)
TTS_RX = re.compile(r"\btts\b|text[\s-]to[\s-]speech|配音|旁白|语音|narration|\bvoice\b", re.I)
IMAGE_RX = re.compile(r"\bimage\b|\bart\b|美术|立绘|贴图|素材|sprite|illustration|海报", re.I)
SEARCH_RX = re.compile(r"research|调研|竞品|market|爬取|scrape|检索|情报|dataset|数据源", re.I)
QA_RX = re.compile(r"\bplaywright\b|\bselenium\b|端到端测试|自动化验收|qa\b|验收", re.I)


def _text(opportunity):
    raw = opportunity.get("raw")
    if not isinstance(raw, dict):
        raw = {}
    parts = [
        opportunity.get("title"), opportunity.get("category"), opportunity.get("url"),
        opportunity.get("summary"), raw.get("desc_snippet"), raw.get("tags"),
    ]
    return " ".join(str(p) for p in parts if p)


def _as_bool(value):
    return bool(value)


def _caps(capabilities):
    caps = capabilities or {}
    return {
        "openhands": _as_bool(caps.get("openhands")),
        "pirten": _as_bool(caps.get("pirten")),
        "local_forge": _as_bool(caps.get("local_forge", True)),
        "image": _as_bool(caps.get("image")),
        "tts": _as_bool(caps.get("tts")),
        "search": _as_bool(caps.get("search")),
        "video": _as_bool(caps.get("video")),
        "blender": _as_bool(caps.get("blender")),
        "playwright": _as_bool(caps.get("playwright")),
    }


def _required_steps(opportunity, text):
    category = str(opportunity.get("category") or "").lower()
    steps = list(BASE_STEPS)
    wants_game = bool(GAME_RX.search(text)) or category in ("game_jam", "game")
    wants_web = bool(WEB_RX.search(text)) or category in ("hackathon", "web")
    extras = []
    if wants_game or wants_web or category in ("hackathon", "game_jam", "bounty"):
        extras.append("playwright_qa")
    if wants_game or wants_web or IMAGE_RX.search(text):
        extras.append("image")
    if MODEL3D_RX.search(text):
        extras.append("blender")
    if VIDEO_RX.search(text) or wants_game:
        extras.append("video")
    if TTS_RX.search(text):
        extras.append("tts")
    if SEARCH_RX.search(text) or category in ("ml", "quant", "audit"):
        extras.append("search")
    if QA_RX.search(text) and "playwright_qa" not in extras:
        extras.append("playwright_qa")
    for step in extras:
        if step not in steps:
            steps.append(step)
    return steps


def capabilities_from_doctor(report):
    """Map a :func:`multimodal_kit.doctor` report onto router capability flags."""
    report = report if isinstance(report, dict) else {}
    providers = report.get("providers") or {}
    tools = report.get("tools") or {}
    ready = report.get("ready") or {}

    def has_provider(name):
        return bool((providers.get(name) or {}).get("ready"))

    def has_tool(name):
        return bool((tools.get(name) or {}).get("available"))

    return {
        "openhands": has_provider("openhands"),
        "pirten": has_provider("pirten"),
        "local_forge": bool(ready.get("local_forge", has_tool("python3"))),
        "image": bool(ready.get("image", has_provider("mengmaai"))),
        "tts": bool(ready.get("audio", has_provider("fish_audio") or has_provider("elevenlabs"))),
        "search": bool(ready.get("search", has_provider("tavily") or has_provider("exa"))),
        "video": bool(ready.get("video", has_tool("ffmpeg"))),
        "blender": bool(ready.get("blender", has_tool("blender"))),
        "playwright": has_tool("node"),
    }


def plan_execution(opportunity, capabilities, privacy_level="public"):
    """Choose the execution engine and attach the required production steps."""
    opportunity = opportunity if isinstance(opportunity, dict) else {}
    caps = _caps(capabilities)
    privacy = str(privacy_level or "public").strip().lower()
    is_public = privacy in PUBLIC_PRIVACY
    try:
        value = float(opportunity.get("reward_usd") or 0)
    except (TypeError, ValueError):
        value = 0.0

    blocked = [] if is_public else list(SHARED_TRAINING_ENGINES)
    chain, reasons = [], []
    if not is_public:
        reasons.append(f"隐私级别 {privacy or 'unknown'}：禁止使用共享训练通道，锁定本地锻造")
    else:
        if caps["openhands"] and value >= HIGH_VALUE_USD:
            chain.append(ENGINE_PUBLIC_PRIMARY)
            reasons.append(f"高价值公开订单（{value:g} USD）走 {ENGINE_PUBLIC_PRIMARY}")
        if caps["pirten"]:
            chain.append(ENGINE_PUBLIC_BACKUP)
            reasons.append(f"公开订单备份引擎 {ENGINE_PUBLIC_BACKUP}")
        if caps["openhands"] and value < HIGH_VALUE_USD:
            chain.append(ENGINE_PUBLIC_PRIMARY)
            reasons.append(f"公开订单低价值（{value:g} USD）仍走 {ENGINE_PUBLIC_PRIMARY}")
        if not chain:
            reasons.append("没有远程引擎就绪，使用本地锻造兜底")
    chain.append(ENGINE_LOCAL)
    engine = chain[0]

    text = _text(opportunity)
    steps = _required_steps(opportunity, text)
    multimodal = [s for s in steps if s in MULTIMODAL_STEPS]
    verification = ["unittest"]
    if "playwright_qa" in steps:
        verification.append("playwright_qa")
    if "video" in steps:
        verification.append("ffmpeg_probe")

    unmet = []
    for step in multimodal:
        if step == "image" and not caps["image"]:
            unmet.append("image")
        elif step == "tts" and not caps["tts"]:
            unmet.append("tts")
        elif step == "search" and not caps["search"]:
            unmet.append("search")
        elif step == "video" and not caps["video"]:
            unmet.append("video")
        elif step == "blender" and not caps["blender"]:
            unmet.append("blender")
    if "playwright_qa" in steps and not caps["playwright"]:
        unmet.append("playwright_qa")

    return {
        "uid": opportunity.get("uid") or "",
        "engine": engine,
        "engine_chain": chain,
        "engine_reason": "；".join(reasons),
        "privacy_level": privacy or "public",
        "privacy_guard": {
            "shared_providers_blocked": not is_public,
            "blocked_providers": blocked,
        },
        "steps": steps,
        "multimodal": multimodal,
        "verification": verification,
        "capabilities": caps,
        "unmet_requirements": unmet,
    }
