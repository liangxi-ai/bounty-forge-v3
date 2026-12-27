"""Intel-pool bridge: publish top money opportunities as JSON + RSS 2.0.

Both files are written atomically (temp file in the destination directory, then
``os.replace``) so an external radar never reads a half-written feed.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import xml.etree.ElementTree as ET
from email.utils import formatdate

import scoring

JSON_NAME = "intel_bounties.json"
XML_NAME = "intel_bounties.xml"
FEED_TITLE = "Bounty Forge Intel Pool"
FEED_DESCRIPTION = "高确定性赚钱机会：预算、竞争、打款通道与可执行性评分"
BOUNTY_NS = "https://bounty-forge.local/intel/1.0"
ET.register_namespace("bounty", BOUNTY_NS)

# Terminal states never make it into an outward-facing feed.
INTEL_STATUSES = ("discovered", "shortlisted", "working", "qa_passed", "submitted")
RAIL_LABELS = {
    "crypto": "链上加密货币",
    "fiat_cn_friendly": "境内友好法币",
    "fiat_check_rules": "法币/支票（需核验规则）",
}


def _rail_label(rail):
    return RAIL_LABELS.get(str(rail or ""), "其他打款通道")


def _default_out_dir(db):
    path = str(getattr(db, "path", "") or "")
    if path and path != ":memory:":
        return os.path.dirname(os.path.abspath(path)) or os.getcwd()
    return os.getcwd()


def _atomic_write(path, data):
    """Write ``data`` (bytes) via a temp file in the same directory, then rename."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".intel-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _loads_json(text, default):
    try:
        value = json.loads(text or "")
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def _why(reasons, fit_labels):
    parts = []
    for reason in reasons or []:
        if " +" in str(reason):
            parts.append(str(reason).rsplit(" +", 1)[0])
        if len(parts) >= 2:
            break
    if fit_labels:
        parts.append("擅长：" + "/".join(fit_labels))
    return "；".join(parts)


def _summary(row, scored, fit_labels):
    try:
        reward = float(row.get("reward_usd") or 0)
    except (TypeError, ValueError):
        reward = 0.0
    try:
        subs = int(row.get("submissions") or 0)
    except (TypeError, ValueError):
        subs = 0
    competition = "竞标人数未公开" if subs <= 0 else f"竞标 {subs} 人"
    why = _why(scored["reasons"], fit_labels) or "评分达标，值得优先执行"
    return (
        f"预算 {reward:g} {row.get('token') or 'USD'}｜{competition}"
        f"｜打款 {_rail_label(row.get('payout_rail'))}｜评分 {scored['score']:.0f}｜{why}"
    )


def build_intel_items(db, min_score=55.0, limit=40, now_ts=None):
    """Top eligible opportunities, rescored against the clock."""
    now = int(time.time() if now_ts is None else now_ts)
    marks = ", ".join("?" for _ in INTEL_STATUSES)
    rows = db._rows(
        f"SELECT * FROM opportunities WHERE status IN ({marks}) ORDER BY score DESC, uid ASC",
        INTEL_STATUSES,
    )
    skipped = {"expired": 0, "fatal_trap": 0, "below_min_score": 0}
    items = []
    for row in rows:
        deadline = row.get("deadline_ts")
        if deadline is not None and int(deadline) <= now:
            skipped["expired"] += 1
            continue
        warnings = _loads_json(row.get("warnings_json"), [])
        scored = scoring.score_opportunity({**row, "warnings": warnings}, now_ts=now)
        if scoring.is_fatal(scored["trap_flags"]):
            skipped["fatal_trap"] += 1
            continue
        if scored["score"] < float(min_score):
            skipped["below_min_score"] += 1
            continue
        raw = _loads_json(row.get("raw_json"), {})
        fit_labels = scoring.match_skills(row.get("title"), raw.get("desc_snippet") or "")
        tags = [str(row.get("source") or ""), str(row.get("category") or "")]
        tags.extend(fit_labels)
        if raw.get("ai_friendly") is True:
            tags.append("ai_friendly")
        if raw.get("in_reach_this_run") is True:
            tags.append("escrow_auto_select")
        subs = int(row.get("submissions") or 0)
        if 0 < subs <= 35:
            tags.append("low_competition")
        elif subs <= 0:
            tags.append("competition_unknown")
        items.append({
            "uid": row.get("uid"),
            "title": row.get("title") or "",
            "url": row.get("url") or "",
            "source": row.get("source") or "",
            "category": row.get("category") or "",
            "tier": scored["tier"],
            "score": round(float(scored["score"]), 2),
            "reward_usd": float(row.get("reward_usd") or 0.0),
            "token": row.get("token") or "",
            "payout_rail": row.get("payout_rail") or "",
            "submissions": int(row.get("submissions") or 0),
            "deadline_ts": row.get("deadline_ts"),
            "published_ts": row.get("first_seen_at"),
            "ev_usd": scored["ev_usd"],
            "fit_score": scored["fit_score"],
            "summary": _summary(row, scored, fit_labels),
            "tags": [t for i, t in enumerate(tags) if t and t not in tags[:i]],
        })
    items.sort(key=lambda i: (-i["score"], -(i["ev_usd"] or 0.0), -(i["reward_usd"] or 0.0), i["uid"]))
    return items[: max(0, int(limit))], skipped


def render_json(items, now_ts, min_score):
    payload = {
        "feed": FEED_TITLE,
        "generated_at": int(now_ts),
        "min_score": float(min_score),
        "count": len(items),
        "items": items,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def render_rss(items, now_ts):
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = FEED_TITLE
    ET.SubElement(channel, "link").text = "https://clawhunt.store/"
    ET.SubElement(channel, "description").text = FEED_DESCRIPTION
    ET.SubElement(channel, "generator").text = "bounty-forge-v3"
    ET.SubElement(channel, "lastBuildDate").text = formatdate(int(now_ts), usegmt=True)
    for item in items:
        node = ET.SubElement(channel, "item")
        ET.SubElement(node, "title").text = item["title"] or item["uid"]
        ET.SubElement(node, "link").text = item["url"] or ""
        ET.SubElement(node, "guid", {"isPermaLink": "false"}).text = item["uid"]
        ET.SubElement(node, "description").text = item["summary"]
        stamp = item.get("published_ts") or now_ts
        ET.SubElement(node, "pubDate").text = formatdate(int(stamp), usegmt=True)
        for tag in item["tags"]:
            ET.SubElement(node, "category").text = tag
        ET.SubElement(node, f"{{{BOUNTY_NS}}}score").text = f"{item['score']:.2f}"
        ET.SubElement(node, f"{{{BOUNTY_NS}}}tier").text = item["tier"]
        ET.SubElement(node, f"{{{BOUNTY_NS}}}rewardUsd").text = f"{item['reward_usd']:g}"
        ET.SubElement(node, f"{{{BOUNTY_NS}}}token").text = item["token"] or ""
        ET.SubElement(node, f"{{{BOUNTY_NS}}}payoutRail").text = item["payout_rail"] or ""
        ET.SubElement(node, f"{{{BOUNTY_NS}}}submissions").text = str(item["submissions"])
        if item.get("deadline_ts"):
            ET.SubElement(node, f"{{{BOUNTY_NS}}}deadlineTs").text = str(int(item["deadline_ts"]))
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)


def export_intel_feeds(db, out_dir=None, min_score=55.0, limit=40, now_ts=None):
    """Write ``intel_bounties.json`` and ``intel_bounties.xml`` into ``out_dir``."""
    now = int(time.time() if now_ts is None else now_ts)
    directory = out_dir or _default_out_dir(db)
    os.makedirs(directory, exist_ok=True)
    items, skipped = build_intel_items(db, min_score=min_score, limit=limit, now_ts=now)
    json_path = os.path.join(directory, JSON_NAME)
    xml_path = os.path.join(directory, XML_NAME)
    _atomic_write(json_path, render_json(items, now, min_score).encode("utf-8"))
    _atomic_write(xml_path, render_rss(items, now))
    return {
        "out_dir": directory,
        "json_path": json_path,
        "xml_path": xml_path,
        "count": len(items),
        "generated_at": now,
        "min_score": float(min_score),
        "skipped": skipped,
    }
