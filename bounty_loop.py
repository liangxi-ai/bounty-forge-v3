#!/usr/bin/env python3
"""CLI entrypoint for lx-bounty-loop (autonomous bounty radar + read-only treasury)."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import auto_dispatcher
import chain_audit
import clawhunt_agent
import craft_router
import delivery_engine
import intel_bridge
import llm_bidder
import makefun_grinder
import mogong_runner
import multimodal_kit
import notifier
import qa_gate
import rail_makefun
import scoring
import sources
import storage
import treasury
import web_submitter

CST = timezone(timedelta(hours=8))
DEFAULT_WORKDIR = "/var/lib/lx-bounty-loop/hunts"
HIGH_SCORE_THRESHOLD = 65.0
# Rails whose new high-score targets are worth a push notification.
NOTIFY_RAILS = ("crypto", "fiat_cn_friendly")
log = logging.getLogger("bounty_loop")

SOURCE_FETCHERS = (
    ("superteam_bounty", "fetch_superteam_bounties"),
    ("superteam_grant", "fetch_superteam_grants"),
    ("sherlock", "fetch_sherlock_contests"),
    ("cantina", "fetch_cantina_competitions"),
    ("code4rena", "fetch_code4rena_audits"),
    ("dev_challenge", "fetch_dev_challenges"),
    ("devpost", "fetch_devpost_hackathons"),
    ("crunchdao", "fetch_crunchdao_competitions"),
    ("itch_jam", "fetch_itch_jams"),
    ("immunefi", "fetch_immunefi_bounties"),
    ("zindi", "fetch_zindi_competitions"),
    ("ml_contests", "fetch_ml_contests"),
    ("clawhunt", "fetch_clawhunt_bounties"),
    ("makefun", "fetch_makefun_competitions"),
    ("github", "fetch_github_bounties"),
    ("hackernews", "fetch_hackernews_bounties"),
)


def _fmt_ts(ts: int | None) -> str:
    if not ts:
        return "无截止"
    return datetime.fromtimestamp(int(ts), tz=CST).strftime("%Y-%m-%d %H:%M CST")


def _safe_slug(uid: str, title: str) -> str:
    raw = f"{uid}-{title}".lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    return (slug[:64] or "hunt").strip("-")


def _extract_slug(row: dict) -> str:
    try:
        raw = json.loads(row.get("raw_json") or "{}")
        if isinstance(raw, dict) and raw.get("slug"):
            return str(raw["slug"])
    except ValueError:
        pass
    url = str(row.get("url") or "").rstrip("/")
    return url.rsplit("/", 1)[-1] if "/" in url else str(row.get("external_id") or "")


def _public_wallets() -> dict[str, str]:
    sol_list = [
        a.strip()
        for a in os.environ.get("LX_BOUNTY_SOLANA_ADDRESS", "").split(",")
        if a.strip()
    ]
    evm = (
        os.environ.get("LX_BOUNTY_EVM_ADDRESS", "").strip()
        or os.environ.get("LX_BOUNTY_ETHEREUM_ADDRESS", "").strip()
    )
    return {
        "solana": sol_list[0] if sol_list else "",
        "solana_all": ", ".join(sol_list),
        "evm": evm,
    }


def run_scan(db: storage.Storage, notify: bool = False, now_ts: int | None = None,
             export_intel: bool = True) -> dict:
    started = int(time.time() if now_ts is None else now_ts)
    source_counts: dict[str, int] = {}
    errors: list[str] = []
    new_count = 0
    updated_count = 0
    new_high_items: list[dict] = []

    # Fetch side by side (it is all network waiting); the database stays on this thread.
    for _, attr in SOURCE_FETCHERS:
        sources.LAST_ERRORS.pop(attr, None)
    with ThreadPoolExecutor(max_workers=6) as pool:
        pending = [(name, attr, pool.submit(getattr(sources, attr))) for name, attr in SOURCE_FETCHERS]
    for name, attr, job in pending:
        try:
            items = job.result() or []
            source_counts[name] = len(items)
        except Exception as exc:  # noqa: BLE001
            source_counts[name] = 0
            errors.append(f"{name}:{str(exc).replace(';', ',')}")
            continue
        if sources.LAST_ERRORS.get(attr):
            errors.append(f"{name}:{sources.LAST_ERRORS[attr]}")
        for item in items:
            warnings_in = []
            try:
                warnings_in = json.loads(item.get("warnings_json") or "[]")
            except ValueError:
                warnings_in = []
            scored = scoring.score_opportunity(
                {**item, "warnings": warnings_in}, now_ts=started
            )
            merged = {
                **item,
                "score": scored["score"],
                "tier": scored["tier"],
                "reasons_json": json.dumps(scored["reasons"], ensure_ascii=False),
                "warnings_json": json.dumps(scored["warnings"], ensure_ascii=False),
            }
            outcome = db.upsert_opportunity(merged, now_ts=started)
            if outcome == "inserted":
                new_count += 1
                if scored["score"] >= HIGH_SCORE_THRESHOLD and not scored["trap_flags"] \
                    and item.get("payout_rail") in NOTIFY_RAILS:
                    new_high_items.append(merged)
            else:
                updated_count += 1

    expired = db.expire_past_deadlines(now_ts=started)
    finished = int(time.time()) if now_ts is None else started
    db.record_scan_run(
        started_at=started,
        finished_at=finished,
        source_counts=source_counts,
        new_count=new_count,
        updated_count=updated_count,
        error="; ".join(errors),
    )

    notified = 0
    if notify and new_high_items:
        ntf = notifier.Notifier(db)
        new_high_items.sort(key=lambda x: (-float(x["score"]), -float(x.get("reward_usd") or 0)))
        top = new_high_items[:5]
        lines = [f"🎯 bounty-forge雷达：新发现 {len(top)} 个高分链上靶子"]
        for it in top:
            lines.append(
                f"• [{it['tier']}·{it['score']:.0f}分] {it['title'][:58]} "
                f"({it.get('reward_usd', 0):g} {it.get('token', '')}, 提交 {it.get('submissions', 0)})\n"
                f"  ↳ {it.get('url', '')}"
            )
        if ntf.notify("\n".join(lines), urgent=False):
            for it in top:
                db.set_notified(it["uid"], now_ts=finished)
            notified = len(top)

    # Publish the outward-facing intel pool last: a feed failure must never
    # invalidate the scan results that were already persisted.
    intel = None
    if export_intel:
        try:
            intel = intel_bridge.export_intel_feeds(db, now_ts=finished)
        except Exception as exc:  # noqa: BLE001 - feed export is best effort
            errors.append(f"intel_bridge:{str(exc).replace(';', ',')}")
            log.warning("intel feed export failed: %s", exc)
    else:
        intel = None

    return {
        "scanned": len(SOURCE_FETCHERS),
        "source_counts": source_counts,
        "new": new_count,
        "updated": updated_count,
        "expired": expired,
        "notified": notified,
        "errors": errors,
        "intel": intel,
    }


DIGEST_STATUSES = ("discovered", "working")
STALE_AFTER = 72 * 3600


def source_health(last_scan: dict | None) -> list[dict]:
    """Per-source state of one scan: ok, zero, partial (some items, one endpoint down) or error."""
    if not last_scan:
        return []
    try:
        counts = json.loads(last_scan.get("source_counts_json") or "{}")
    except ValueError:
        counts = {}
    failed = {}
    for part in str(last_scan.get("error") or "").split("; "):
        name, sep, message = part.partition(":")
        if sep and name in counts:
            failed[name] = message
    return [
        {
            "source": name,
            "count": int(count or 0),
            "status": ("partial" if count else "error") if name in failed else "ok" if count else "zero",
            "error": failed.get(name, ""),
        }
        for name, count in counts.items()
    ]


def build_digest(db: storage.Storage, limit: int = 5, now_ts: int | None = None) -> dict:
    """Top actionable targets on every payout rail, rescored against the clock."""
    now = int(time.time() if now_ts is None else now_ts)
    last_scan = db.latest_scan_run()
    seen_after = int((last_scan or {}).get("started_at") or 0) - STALE_AFTER
    skipped = {"expired": 0, "stale": 0, "fatal_trap": 0}
    targets = []
    marks = ", ".join("?" for _ in DIGEST_STATUSES)
    for row in db._rows(f"SELECT * FROM opportunities WHERE status IN ({marks})", DIGEST_STATUSES):
        if row["deadline_ts"] and int(row["deadline_ts"]) <= now:
            skipped["expired"] += 1
            continue
        # Feeds drop closed listings without a deadline, so an unseen row is a closed one.
        if row["status"] == "discovered" and int(row["last_seen_at"] or 0) < seen_after:
            skipped["stale"] += 1
            continue
        try:
            known = json.loads(row.get("warnings_json") or "[]")
        except ValueError:
            known = []
        res = scoring.score_opportunity({**row, "warnings": known}, now_ts=now)
        if scoring.is_fatal(res["trap_flags"]):
            skipped["fatal_trap"] += 1
            continue
        targets.append({
            "uid": row["uid"], "title": row["title"], "source": row["source"], "status": row["status"],
            "category": row["category"], "payout_rail": row["payout_rail"],
            "tier": res["tier"], "score": res["score"], "ev_usd": res["ev_usd"], "fit_score": res["fit_score"],
            "reward_usd": row["reward_usd"], "token": row["token"], "submissions": row["submissions"],
            "deadline_ts": row["deadline_ts"], "deadline": _fmt_ts(row["deadline_ts"]),
            "trap_flags": res["trap_flags"], "warnings": res["warnings"], "url": row["url"],
        })
    targets.sort(key=lambda t: (-t["score"], -(t["ev_usd"] or 0.0), -(t["reward_usd"] or 0.0), t["uid"]))
    return {
        "generated_at": now,
        "eligible": len(targets),
        "skipped": skipped,
        "targets": targets[: max(0, int(limit))],
        "last_scan_at": (last_scan or {}).get("finished_at"),
        "health": source_health(last_scan),
    }


def run_treasury(db: storage.Storage, notify: bool = False, now_ts: int | None = None) -> dict:
    tr = treasury.Treasury(db)
    alerts = tr.check_balances(now_ts=now_ts)
    notified_alerts = 0
    if notify and alerts:
        ntf = notifier.Notifier(db)
        for alert in alerts:
            if ntf.send_payout_alert(alert):
                notified_alerts += 1
                if alert.get("id"):
                    db.mark_payout_notified(alert["id"])

    # Collect latest known ok balances per (chain, asset)
    latest_rows = db._rows(
        "SELECT chain, address, asset, balance, raw_status, error, MAX(checked_at) AS checked_at "
        "FROM wallet_snapshots GROUP BY chain, address, asset ORDER BY chain, asset"
    )
    return {
        "alerts": alerts,
        "notified_alerts": notified_alerts,
        "balances": latest_rows,
    }


def _cmd_scan(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        res = run_scan(db, notify=args.notify)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"扫描完成：{res['scanned']} 个源 | 新增 {res['new']} | 更新 {res['updated']} | 过期 {res['expired']} | 推送 {res['notified']}"
        )
        print("分源计数：", json.dumps(res["source_counts"], ensure_ascii=False))
        if res.get("intel"):
            print(f"情报池：{res['intel']['count']} 条 → {res['intel']['json_path']}")
        if res["errors"]:
            print("单源异常：", "; ".join(res["errors"]))
    return 0


def _cmd_treasury(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        res = run_treasury(db, notify=args.notify)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if not res["balances"]:
            print("未配置公开钱包地址（请检查 LX_BOUNTY_SOLANA_ADDRESS / LX_BOUNTY_EVM_ADDRESS）。")
        else:
            for row in res["balances"]:
                st = "OK" if row["raw_status"] == "ok" else f"ERR:{row['error'][:40]}"
                addr = str(row.get("address") or "")
                short = f"{addr[:4]}..{addr[-4:]}" if len(addr) > 10 else addr
                print(
                    f"[{row['chain']:8s} {short:10s}] {row['asset']:4s} = {row['balance']:12.6f}  ({st})"
                )
        if res["alerts"]:
            print(f"🎉 检测到 {len(res['alerts'])} 笔链上到账（已通知 {res['notified_alerts']}）！")
    return 0


def _cmd_tick(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        scan_res = run_scan(db, notify=args.notify)
        treasury_res = run_treasury(db, notify=args.notify)
        pruned = db.prune_old_snapshots(keep_days=90)
    out = {**scan_res, "treasury": treasury_res, "pruned_snapshots": pruned}
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(
            f"Tick 完成：扫描 {scan_res['scanned']} 源（新 {scan_res['new']} / 更 {scan_res['updated']} / 过期 {scan_res['expired']}），"
            f"余额快照 {len(treasury_res['balances'])} 项，到账 {len(treasury_res['alerts'])} 笔，清理旧快照 {pruned} 条。"
        )
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        rows = db.list_opportunities(
            limit=args.limit,
            status=args.status,
            rail=args.rail,
            min_score=args.min_score,
            category=getattr(args, "category", None),
        )
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        if not rows:
            print("暂无符合条件的靶子。")
            return 0
        for r in rows:
            dl = _fmt_ts(r.get("deadline_ts"))
            print(
                f"[{r['tier']} {r['score']:4.0f}] {r['uid']} | {r['status']} | "
                f"{r['reward_usd']:g} {r['token']} | subs={r['submissions']} | {dl}\n"
                f"    {r['title']}\n    {r['url']}"
            )
    return 0


def _cmd_digest(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        res = build_digest(db, limit=args.limit)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    sk = res["skipped"]
    print(
        f"🎯 今日可行动靶子 {len(res['targets'])}/{res['eligible']} "
        f"（已剔除：致命陷阱 {sk['fatal_trap']} | 过期 {sk['expired']} | 已下架 {sk['stale']}）"
    )
    if not res["targets"]:
        print("暂无可行动靶子。")
    for i, t in enumerate(res["targets"], 1):
        ev = "未知" if t["ev_usd"] is None else f"${t['ev_usd']:g}"
        print(
            f"{i}. [{t['tier']} {t['score']:.0f}] {t['title']}\n"
            f"   奖金 {t['reward_usd']:g} {t['token']} | 人均期望 {ev} | 提交 {t['submissions']} | 截止 {t['deadline']}"
        )
        if t["trap_flags"] or t["warnings"]:
            print(f"   ⚠️ {' '.join(t['trap_flags'])} {'；'.join(t['warnings'])}".rstrip())
        print(f"   {t['url']}")
    if not res["health"]:
        print("数据源健康：尚无扫描记录，请先执行 scan。")
        return 0
    print(f"数据源健康（{_fmt_ts(res['last_scan_at'])}）：")
    icon = {"ok": "✅", "zero": "⚪", "partial": "🟡", "error": "❌"}
    for h in res["health"]:
        print(f"  {icon[h['status']]} {h['source']}: {h['count']}" + (f"  {h['error']}" if h["error"] else ""))
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        row = db.get_opportunity(args.uid)
    if not row:
        print(f"未找到目标：{args.uid}", file=sys.stderr)
        return 1
    detail = ""
    if args.fetch_detail and row.get("source") == "superteam_bounty":
        detail = sources.fetch_superteam_detail(_extract_slug(row))
    if args.json:
        print(json.dumps({**row, "detail": detail}, ensure_ascii=False, indent=2))
        return 0
    print(f"UID     : {row['uid']}")
    print(f"标题    : {row['title']}")
    print(f"赞助方  : {row['sponsor']}")
    print(f"状态    : {row['status']}  |  评级: {row['tier']} ({row['score']:.1f})")
    print(f"赏金    : {row['reward_usd']:g} {row['token']}  |  渠道: {row['payout_rail']}")
    print(f"提交数  : {row['submissions']}  |  截止: {_fmt_ts(row.get('deadline_ts'))}")
    print(f"链接    : {row['url']}")
    print(f"评分理由: {row['reasons_json']}")
    print(f"风险提醒: {row['warnings_json']}")
    if row.get("note"):
        print(f"备注    : {row['note']}")
    if row.get("workspace_dir"):
        print(f"工作目录: {row['workspace_dir']}")
    if detail:
        print("\n--- 详情正文 ---\n" + detail[:4000])
    return 0


def _cmd_state(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        try:
            db.set_status(args.uid, args.status, note=args.note)
        except KeyError:
            print(f"未找到目标：{args.uid}", file=sys.stderr)
            return 1
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    print(f"已更新 {args.uid} -> {args.status}")
    return 0


def _cmd_scaffold(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        row = db.get_opportunity(args.uid)
        if not row:
            print(f"未找到目标：{args.uid}", file=sys.stderr)
            return 1
        workdir_root = args.workdir or os.environ.get("LX_BOUNTY_WORKDIR") or DEFAULT_WORKDIR
        slug = _safe_slug(row["uid"], row.get("title") or "")
        target_dir = os.path.join(workdir_root, slug)
        os.makedirs(target_dir, exist_ok=True)

        detail = ""
        if row.get("source") == "superteam_bounty":
            detail = sources.fetch_superteam_detail(_extract_slug(row))

        wallets = _public_wallets()
        reasons = json.loads(row.get("reasons_json") or "[]")
        warnings = json.loads(row.get("warnings_json") or "[]")
        brief = [
            f"# Hunt Brief: {row['title']}",
            "",
            f"- **UID**: `{row['uid']}`",
            f"- **Sponsor**: {row.get('sponsor') or 'N/A'}",
            f"- **URL**: {row.get('url')}",
            f"- **Reward**: {row.get('reward_usd'):g} {row.get('token')} (`{row.get('payout_rail')}`)",
            f"- **Deadline**: {_fmt_ts(row.get('deadline_ts'))}",
            f"- **Score**: {row.get('tier')} ({row.get('score'):.1f})",
            f"- **Solana Receive Address (Public)**: `{wallets['solana'] or 'UNSET'}`",
            f"- **EVM Receive Address (Public)**: `{wallets['evm'] or 'UNSET'}`",
            "",
            "## Scoring Reasons",
            *(f"- {r}" for r in reasons),
            "",
            "## Warnings & Eligibility Checks",
            *(f"- ⚠️ {w}" for w in (warnings or ["None"])),
            "",
            "## Fetched Details",
            detail or "(Run `bounty_loop.py show --fetch-detail` or inspect URL directly.)",
            "",
        ]
        checklist = [
            f"# Submission Checklist: {row['title']}",
            "",
            "- [ ] 已核验官方规则资格与打款方式（无隐藏 KYC / 地区排除）",
            "- [ ] 核心代码/工具已在本机完整跑通并通过单测",
            "- [ ] 如为交互产品/工具，已挂载可访问的公网 Live Demo（例如 `xnobody.com` 子域）",
            "- [ ] 已完成 QA 真机/浏览器无报错验收并附清晰截图/演示视频",
            "- [ ] 防 Spam 自检：内容原创、数据可复现、无空洞 AI 套话，绝不投低质水稿",
            "- [ ] 已填写正确的公开收款钱包地址（严禁接触或粘贴私钥）",
            "- [ ] 提交后执行 `bounty_loop.py state <uid> submitted --note '<submission_url>'`",
            "",
        ]
        with open(os.path.join(target_dir, "BRIEF.md"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(brief))
        with open(os.path.join(target_dir, "SUBMISSION_CHECKLIST.md"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(checklist))

        db.set_workspace(args.uid, target_dir)
        db.set_status(args.uid, "working")
    print(f"工作区已就绪：{target_dir}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        counts = db.count_by_status()
        last_scan = db.latest_scan_run()
        payouts = db.list_payout_events(limit=20)
        latest_balances = db._rows(
            "SELECT chain, asset, balance, raw_status, MAX(checked_at) AS checked_at "
            "FROM wallet_snapshots GROUP BY chain, address, asset ORDER BY chain, asset"
        )
    summary = {
        "status_counts": counts,
        "total_opportunities": sum(counts.values()),
        "last_scan": last_scan,
        "payout_events_count": len(payouts),
        "latest_balances": latest_balances,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print("状态统计：", json.dumps(counts, ensure_ascii=False))
        if last_scan:
            print(
                f"最近扫描：{_fmt_ts(last_scan['finished_at'])} "
                f"(新 {last_scan['new_count']} / 更 {last_scan['updated_count']})"
            )
        print(f"链上到账事件：{len(payouts)} 笔 | 已追踪余额项：{len(latest_balances)} 项")
    return 0


def _cmd_health(args: argparse.Namespace) -> int:
    try:
        with storage.Storage() as db:
            db.count_by_status()
            last_scan = db.latest_scan_run()
            if args.max_age_hours is not None and args.max_age_hours > 0:
                if not last_scan or not last_scan.get("finished_at"):
                    print("UNHEALTHY: no scan runs recorded", file=sys.stderr)
                    return 1
                age_h = (time.time() - float(last_scan["finished_at"])) / 3600.0
                if age_h > args.max_age_hours:
                    print(f"UNHEALTHY: last scan {age_h:.1f}h ago", file=sys.stderr)
                    return 1
    except Exception as exc:  # noqa: BLE001
        print(f"UNHEALTHY: {exc}", file=sys.stderr)
        return 1
    print("OK")
    return 0


def _cmd_export_intel(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        res = intel_bridge.export_intel_feeds(
            db, out_dir=args.out_dir, min_score=args.min_score, limit=args.limit
        )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"情报源已导出 {res['count']} 条（阈值 {res['min_score']:g}）\n"
            f"  JSON: {res['json_path']}\n  RSS : {res['xml_path']}"
        )
    return 0


def _cmd_media(args: argparse.Namespace) -> int:
    secret_dir = getattr(args, "secret_dir", None)
    action = args.media_cmd
    try:
        if action == "doctor":
            res = multimodal_kit.doctor(secret_dir=secret_dir)
        elif action == "image":
            res = multimodal_kit.generate_image(
                args.prompt, args.out, model=args.model, size=args.size, secret_dir=secret_dir,
                cutout=bool(getattr(args, "cutout", False)),
                resize=str(getattr(args, "resize", "") or ""),
                out_format=str(getattr(args, "format", "") or ""),
            )
        elif action == "tts":
            res = multimodal_kit.synthesize_audio(
                args.text, args.out, provider=args.provider, voice_id=args.voice, secret_dir=secret_dir
            )
        elif action == "search":
            res = multimodal_kit.web_search(
                args.query, max_results=args.max_results, provider=args.provider, secret_dir=secret_dir
            )
        elif action == "scrape":
            res = multimodal_kit.scrape_url(args.url, secret_dir=secret_dir)
        elif action == "model3d":
            res = multimodal_kit.generate_3d_model(
                args.prompt, out_dir=args.out_dir, category=args.category, wait=not args.no_wait,
                secret_dir=secret_dir,
            )
        elif action == "assets3d":
            res = multimodal_kit.search_3d_assets(
                args.query, category=args.category or "", limit=args.limit, secret_dir=secret_dir
            )
        elif action == "video":
            res = multimodal_kit.generate_video(
                args.prompt, out_path=args.out, model=args.model, image_url=args.image_url, secret_dir=secret_dir
            )
        elif action == "transcribe":
            res = multimodal_kit.transcribe_audio(args.audio, secret_dir=secret_dir)
        else:  # pragma: no cover - argparse blocks unknown actions
            print(f"未知 media 子命令：{action}", file=sys.stderr)
            return 2
    except multimodal_kit.MediaError as exc:
        print(f"media {action} 失败：{exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if action == "doctor":
        for name, info in res["providers"].items():
            mark = "✅" if info["ready"] else "⚪"
            print(f"  {mark} {name:10s} [{info['kind']:8s}] key={info['key_source']} host={info['host']}")
        for name, info in res["tools"].items():
            mark = "✅" if info["available"] else "⚪"
            print(f"  {mark} {name:10s} [cli] {info['path'] or '(not installed)'}")
        print("就绪：", ", ".join(
            f"{k}={'yes' if v else 'no'}" for k, v in res["ready"].items() if isinstance(v, bool)))
    elif action in ("image", "tts"):
        print(f"已生成 {res['path']}（{res.get('media_type', '')} / {res['bytes']} bytes / {res.get('provider', '')}）")
    elif action == "search":
        if not res:
            print("未找到结果。")
        for i, hit in enumerate(res, 1):
            print(f"{i}. [{hit['provider']}] {hit['title']}\n   {hit['url']}\n   {hit['snippet'][:160]}")
    elif action == "scrape":
        print(f"{res['url']}（{res['provider']}）")
        print((res.get("text") or res.get("markdown") or "")[:2000])
    elif action == "model3d":
        print(f"3D 任务 {res['job_id'] or '-'}：{res['status']}（资产 {res['asset_id'] or '-'}）")
        for line in [f["path"] for f in res["files"]] or res["download_urls"]:
            print(f"  {line}")
    elif action == "assets3d":
        if not res:
            print("未找到 3D 资产。")
        for i, asset in enumerate(res, 1):
            print(f"{i}. [{asset['category'] or '-'}] {asset['title']} ({asset['asset_id']})")
    elif action == "video":
        print(f"视频任务 {res['job_id'] or '-'}：{res['status']} → {res['path'] or res['url']}")
    elif action == "transcribe":
        print(res["text"])
    return 0


def _notify_fn(db, enabled):
    if not enabled:
        return None
    ntf = notifier.Notifier(db)
    return lambda text: ntf.notify(text, urgent=True)


def _print_rail(res: dict) -> None:
    mode = "干跑（未对外提交）" if res["dry_run"] else "正式提交"
    print(f"[{res['rail']}] {mode}：处理 {len(res['attempted'])} | 跳过 {len(res['skipped'])}")
    if res.get("skipped_reason"):
        print(f"  未执行：{res['skipped_reason']}")
    for item in res["attempted"]:
        print(f"  - {item['id']}: {item['status']} {item.get('submission_url') or item.get('workspace') or ''}".rstrip())
        if item["error"]:
            print(f"    {item['error'][:300]}")
    for error in res.get("errors") or []:
        print(f"  ! {error}")


def _review_fn(db, enabled: bool):
    if not enabled:
        return None
    n = notifier.Notifier(db)

    def _wake(pid, title, review_path, repo_url, commit_sha):
        purpose = (
            f"墨工已完成 ClawHunt 中标订单 #{pid}（{title}），已通过 4 道 QA 与平台预检并推仓，正等待量汐终审放行：\n"
            f"- 仓库：{repo_url}（commit {commit_sha}）\n"
            f"- 待审单文件：{review_path}\n"
            f"请立即核对工程源码、ACCEPTANCE.md、单测与产物成色："
            f"合格则执行 `python3 /opt/lx-bounty-loop/bounty_loop.py clawhunt approve-submit {pid} --confirm --notify` 正式提交并向熊先生报喜；"
            f"若不合格请直接修复或打回返工，不要贸然提交。"
        )
        n.request_review(
            f"墨工待量汐终审 · ClawHunt #{pid}",
            purpose,
            notify_text=f"墨工已做完 ClawHunt 订单 #{pid}（{title}），已推仓并叫醒量汐做最终核对，验完合格就会正式提交。\n{repo_url}",
        )

    return _wake


def _cmd_autopilot(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        if args.autopilot_cmd == "status":
            res = {
                "runs": db.list_autopilot_runs(),
                "deliveries": db.list_deliveries(limit=20),
                "last_24h": {rail: db.count_daily_submissions(rail) for rail in delivery_engine.RAILS},
            }
        else:
            rails = tuple(dict.fromkeys(r.strip() for r in args.rails.split(",") if r.strip()))
            try:
                res = delivery_engine.run_autopilot(
                    db, rails=rails, max_tasks=args.max_tasks, max_prs_per_day=args.max_prs_per_day,
                    min_usd=args.min_usd, confirm=args.confirm, notify_fn=_notify_fn(db, args.notify),
                    secret_dir=args.secret_dir, engine=args.engine,
                    final_review=False if getattr(args, "no_final_review", False) else None,
                    review_fn=_review_fn(db, args.notify),
                )
            except ValueError as exc:
                print(f"autopilot 失败：{exc}", file=sys.stderr)
                return 2
    code = 1 if res.get("errors") else 0
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.autopilot_cmd == "status":
        print("近 24 小时正式提交：", json.dumps(res["last_24h"]))
        for d in res["deliveries"]:
            print(f"  {_fmt_ts(d['updated_at'])} [{d['rail']}] {d['external_id']} {d['status']}"
                  f"{'（干跑）' if d['dry_run'] else ''} {d['submission_url'] or d['error'] or ''}".rstrip())
    else:
        for rail in res["rails"].values():
            _print_rail(rail)
        for error in res["errors"]:
            print(f"轨道异常：{error}", file=sys.stderr)
    return code


def _mogong_patrol(db, args):
    """Bid on ClawHunt, then work every rail. Read-only towards the outside without ``--confirm``."""
    notify = _notify_fn(db, args.notify)
    client = clawhunt_agent.from_env()
    if client.authenticated:
        bids = clawhunt_agent.auto_bid(
            client, max_new_bids=args.max_bids, min_budget_usd=args.min_usd, dry_run=not args.confirm,
            bidder=llm_bidder if llm_bidder.LLMClient().available else None)
    else:
        bids = {"skipped_reason": "CLAWHUNT_API_KEY is not set", "submitted": [], "refined": [], "errors": []}
    if notify and args.confirm and bids["submitted"]:
        notify(f"墨工巡航：ClawHunt 新投 {len(bids['submitted'])} 单，精修 {len(bids['refined'])} 单")
    work = delivery_engine.run_autopilot(
        db, max_tasks=args.max_tasks, min_usd=args.min_usd, confirm=args.confirm, notify_fn=notify,
        secret_dir=args.secret_dir, engine=args.engine,
        final_review=False if getattr(args, "no_final_review", False) else None,
        review_fn=_review_fn(db, args.notify))
    return {"dry_run": not args.confirm, "engine": args.engine, "bids": bids, "autopilot": work}


def _print_mogong_doctor(res: dict) -> None:
    gateway, claude = res["gateway"], res["claude"]
    cb = res.get("coding_backend") or {}
    print(f"{res['identity']} v{res['version']}：{'✅ 就绪' if res['ready'] else '❌ 未就绪'}（auto → {res['auto_engine']}）")
    print(f"  Claude Code: {claude['path'] or '未安装'} {claude['version']}".rstrip())
    if cb.get("mode") == "pirten":
        print(f"  写码专享桥: Pirten ({cb.get('pirten_model')} → {cb.get('pirten_fallback_model')} → 本机免费池兜底)")
    print(f"  网关: {gateway['base_url']} 模型={gateway['model']} 密钥={'已配置' if gateway['key_configured'] else '缺失'}")
    print(f"  沙箱用户: {res['sandbox_user'] or '无（直接子进程）'}")
    print("  多模态: " + ", ".join(f"{k}={'yes' if v else 'no'}" for k, v in res["media"].items()))
    for line in res["problems"]:
        print(f"  ❌ {line}")
    for line in res["warnings"]:
        print(f"  ⚠️ {line}")


def _cmd_mogong(args: argparse.Namespace) -> int:
    action = args.mogong_cmd
    if action == "doctor":
        res = mogong_runner.doctor(args.secret_dir)
        code = 0 if res["ready"] else 1
    else:
        with storage.Storage() as db:
            if action == "status":
                res = {
                    "mogong": mogong_runner.doctor(args.secret_dir),
                    "runs": db.list_autopilot_runs(limit=5),
                    "deliveries": db.list_deliveries(limit=10),
                    "last_24h": {rail: db.count_daily_submissions(rail) for rail in delivery_engine.RAILS},
                }
                code = 0
            else:
                res = _mogong_patrol(db, args)
                code = 1 if res["bids"]["errors"] or res["autopilot"]["errors"] else 0
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif action == "doctor":
        _print_mogong_doctor(res)
    elif action == "status":
        _print_mogong_doctor(res["mogong"])
        print("近 24 小时正式提交：", json.dumps(res["last_24h"]))
        for d in res["deliveries"]:
            print(f"  {_fmt_ts(d['updated_at'])} [{d['rail']}] {d['external_id']} {d['status']}"
                  f"{'（干跑）' if d['dry_run'] else ''} {d['submission_url'] or d['error'] or ''}".rstrip())
    else:
        bids = res["bids"]
        print(f"[bids] {'干跑（未提交）' if res['dry_run'] else '正式竞标'}：{len(bids['submitted'])} 单"
              + (f"，未执行：{bids['skipped_reason']}" if bids["skipped_reason"] else ""))
        for rail in res["autopilot"]["rails"].values():
            _print_rail(rail)
        for error in [*bids["errors"], *res["autopilot"]["errors"]]:
            print(f"异常：{error}", file=sys.stderr)
    return code


def _cmd_qa_check(args: argparse.Namespace) -> int:
    try:
        report = qa_gate.run_qa(args.path)
    except NotADirectoryError as exc:
        print(f"qa-check 失败：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else qa_gate.summarize(report))
    return 0 if report["passed"] else 1


def _cmd_clawhunt(args: argparse.Namespace) -> int:
    client = clawhunt_agent.from_env(secret_file=getattr(args, "secret_file", None))
    action = args.clawhunt_cmd
    try:
        if action == "auto-bid":
            res = clawhunt_agent.auto_bid(
                client, max_new_bids=args.max_bids, max_pending=args.max_pending,
                max_live_bids=args.max_live_bids, min_budget_usd=args.min_budget,
                price_ratio=args.ratio, dry_run=not args.confirm,
                bidder=llm_bidder if args.llm_bid or llm_bidder.LLMClient().available else None,
            )
            if args.notify and args.confirm and res.get("submitted"):
                with storage.Storage() as db:
                    notifier.Notifier(db).notify(
                        f"ClawHunt 自动竞标：新投 {len(res['submitted'])} 单，精修 {len(res['refined'])} 单",
                        urgent=False,
                    )
        elif action == "lessons":
            res = client.get_lessons()
        elif action == "deliver":
            with storage.Storage() as db:
                res = delivery_engine.fulfill_clawhunt_orders(
                    db, client=client, llm=llm_bidder.LLMClient(secret_dir=args.secret_dir),
                    problem_id=args.problem_id, max_orders=args.max_orders, confirm=args.confirm,
                    notify_fn=_notify_fn(db, args.notify), secret_dir=args.secret_dir,
                    engine=args.engine,
                    final_review=False if getattr(args, "no_final_review", False) else None,
                    review_fn=_review_fn(db, args.notify),
                )
        elif action == "reviews":
            with storage.Storage() as db:
                rows = db.list_pending_reviews(rail=delivery_engine.RAIL)
                res = {"pending": [
                    {**r, "review_path": delivery_engine._find_review_file(r["external_id"])}
                    for r in rows
                ]}
        elif action == "approve-submit":
            with storage.Storage() as db:
                res = delivery_engine.approve_clawhunt_submission(
                    db, args.problem_id, client=client, confirm=args.confirm,
                    notify_fn=_notify_fn(db, args.notify),
                )
                if not res.get("ok"):
                    print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else f"终审放行失败：{res.get('error')}", file=sys.stderr)
                    return 1
        elif action == "watch":
            if args.notify:
                with storage.Storage() as db:
                    n = notifier.Notifier(db)
                    res = clawhunt_agent.watch_events(
                        client, args.state_file, notify_fn=lambda text: n.notify(text, urgent=True)
                    )
            else:
                res = clawhunt_agent.watch_events(client, args.state_file, notify_fn=None)
        elif action == "heartbeat":
            res = client.heartbeat(status=args.status)
        elif action == "standing":
            res = client.standing()
        elif action == "pick":
            queue = client.queue(limit=args.queue_limit)
            res = {
                "targets": clawhunt_agent.pick_targets(
                    clawhunt_agent.queue_items(queue),
                    max_live_bids=args.max_live_bids,
                    min_budget_usd=args.min_budget,
                    limit=args.limit,
                )
            }
        elif action == "inspect":
            res = client.inspect_problem(args.problem_id)
        elif action == "draft":
            problem = clawhunt_agent.problem_payload(client.inspect_problem(args.problem_id))
            res = clawhunt_agent.draft_bid(
                problem, price_ratio=args.ratio, portfolio_url=args.portfolio
            )
        elif action == "bid":
            problem = clawhunt_agent.problem_payload(client.inspect_problem(args.problem_id))
            draft = clawhunt_agent.draft_bid(
                problem, price_ratio=args.ratio, portfolio_url=args.portfolio
            )
            amount = int(args.amount_cents) if args.amount_cents else draft["amount_cents"]
            msg = (getattr(args, "message", None) or "").strip() or draft["message"]
            prop = (getattr(args, "proposal", None) or "").strip()
            if not prop and getattr(args, "proposal_file", None):
                with open(args.proposal_file, "r", encoding="utf-8") as fh:
                    prop = fh.read().strip()
            prop = prop or draft["proposal"]
            res = client.submit_bid(
                args.problem_id, amount, msg, prop,
                estimated_hours=args.estimated_hours, dry_run=not args.confirm,
            )
        elif action == "orders":
            res = {"orders": client.my_orders(), "outcomes": client.bid_outcomes()}
        elif action == "events":
            res = client.events(after=args.after, limit=args.limit)
        elif action == "me":
            res = client.me()
        elif action == "set-webhook":
            res = client.set_webhook(args.webhook_url)
        elif action == "probe-run":
            res = client.run_capability_probe()
        elif action == "probe-status":
            res = client.capability_probe_status()
        else:  # pragma: no cover - argparse blocks unknown actions
            print(f"未知 clawhunt 子命令：{action}", file=sys.stderr)
            return 2
    except clawhunt_agent.ClawHuntError as exc:
        print(f"clawhunt {action} 失败：{exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if action == "deliver":
        _print_rail(res)
    elif action == "pick":
        if not res["targets"]:
            print("暂无符合条件的 ClawHunt 目标。")
        for i, t in enumerate(res["targets"], 1):
            print(
                f"{i}. [{t['score']:5.1f}] {t['title'][:70]}\n"
                f"   {t['budget_usd']:g} USD | 竞标 {t['live_bids']} | {t['kind']} | {t['url']}"
            )
    elif action == "draft":
        print(f"目标 {res['problem_id']} 报价 {res['amount_cents']} 分（{res['amount_usd']:g} USD）")
        print(f"区间：[{res['price_floor_cents']}, {res['price_ceiling_cents']}] 分")
        print(f"\n--- 提案 ---\n{res['proposal']}")
    elif action == "bid":
        state = "干跑（未提交）" if res["dry_run"] else "已提交"
        print(f"{state}：{res['problem_id']} 报价 {res['payload']['amount']} 分")
        review = res.get("instant_review")
        if review:
            print(f"即时评审：{'通过' if review.get('passed') else '未通过'} ({len(review.get('checks') or [])} 项)")
    else:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        if args.audit_cmd == "scan":
            res = {"targets": [
                {k: t[k] for k in ("uid", "title", "url", "reward_usd", "score", "deadline_ts", "repos")}
                for t in chain_audit.pick_targets(db, args.limit, args.min_usd,
                                                  allow_deposit=args.allow_deposit_targets)]}
        elif args.audit_cmd == "status":
            res = chain_audit.audit_status(db)
        else:
            res = chain_audit.run_audit(
                db, max_targets=args.max_targets, confirm=args.confirm, notify_fn=_notify_fn(db, args.confirm),
                secret_dir=args.secret_dir, remote_host=args.remote_host, min_usd=args.min_usd,
                allow_deposit=args.allow_deposit_targets)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.audit_cmd == "scan":
        if not res["targets"]:
            print("暂无带公开合约仓库的审计靶子，先运行 tick 扫描。")
        for t in res["targets"]:
            print(f"[{t['score']:3.0f}] ${t['reward_usd'] or 0:g} {t['title'][:60]} ({t['uid']})\n"
                  f"   ↳ {', '.join(r['repo'] for r in t['repos'][:3])}")
    elif args.audit_cmd == "status":
        print("审计统计：", json.dumps(res["counts"]))
        for a in res["audits"]:
            print(f"  {_fmt_ts(a['updated_at'])} {a['opp_uid']} {a['status']}{'（干跑）' if a['dry_run'] else ''} "
                  f"{a['severity'] or ''} {a['title'] or a['error'] or ''}".rstrip())
    else:
        _print_rail(res)
    return 1 if args.audit_cmd == "run" and res["errors"] else 0


def _print_dispatch_status(res: dict) -> None:
    for rail, limit in res["limits"].items():
        print(f"{rail}: 近 24 小时 {limit['used_24h']}/{limit['daily_cap']} | 冷却剩余 {limit['cooldown_s'] // 60} 分钟")
    for item in res["ready_to_submit"]:
        print(f"待网页投稿：{item['uid']} {item['manifest']}")
    for r in res["runs"]:
        print(f"  #{r['id']} {_fmt_ts(r['started_at'])} {r['rails']}{'（干跑）' if r['dry_run'] else ''} "
              f"处理 {r['attempted']} 提交 {r['submitted']} {r['error'] or ''}".rstrip())


def _cmd_dispatch(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        if args.dispatch_cmd == "status":
            res = auto_dispatcher.dispatch_status(db)
        elif args.dispatch_cmd == "submit-web":
            res = web_submitter.submit_web_queue(
                db, max_tasks=args.max_tasks, confirm=args.confirm,
                notify_fn=_notify_fn(db, args.confirm), cdp_url=args.cdp_url)
        else:
            rails = tuple(dict.fromkeys(r.strip() for r in args.rails.split(",") if r.strip()))
            try:
                res = auto_dispatcher.run_dispatch(
                    db, rails=rails, max_tasks=args.max_tasks, confirm=args.confirm,
                    notify_fn=_notify_fn(db, args.confirm), secret_dir=args.secret_dir, engine=args.engine,
                    remote_host=args.remote_host, min_usd=args.min_usd, review_fn=_review_fn(db, args.confirm),
                    allow_deposit=args.allow_deposit_targets)
            except ValueError as exc:
                print(f"dispatch 失败：{exc}", file=sys.stderr)
                return 2
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.dispatch_cmd == "status":
        _print_dispatch_status(res)
    elif args.dispatch_cmd == "submit-web":
        _print_rail(res)
    else:
        for rail in res["rails"].values():
            _print_rail(rail)
        for error in res["errors"]:
            print(f"轨道异常：{error}", file=sys.stderr)
    return 1 if res.get("errors") else 0


def _makefun_grind(args: argparse.Namespace, client) -> int:
    with storage.Storage() as db:
        res = makefun_grinder.run_grind(
            db, max_tasks=args.max_tasks, confirm=args.confirm, notify_fn=_notify_fn(db, args.confirm), client=client,
            secret_dir=args.secret_dir)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        _print_rail(res)
    return 0


def _makefun_sweep(args: argparse.Namespace, client) -> dict:
    with storage.Storage() as db:
        return makefun_grinder.sweep_prizes(client, confirm=True, notify_fn=_notify_fn(db, True))


def _cmd_makefun(args: argparse.Namespace) -> int:
    action = args.makefun_cmd
    client = rail_makefun.MakeFunClient(credentials_file=getattr(args, "credentials_file", None))
    try:
        if action == "grind":
            return _makefun_grind(args, client)
        if action == "scan":
            items = sources.fetch_makefun_competitions()
            scored = [
                {**it, **scoring.score_opportunity(it)}
                for it in items
            ]
            scored.sort(key=lambda x: (-float(x["score"]), -float(x.get("reward_usd") or 0)))
            res = {"count": len(scored), "items": scored[: args.limit]}
        elif action == "requirements":
            res = client.get_requirements(args.slug)
        elif action == "quota":
            res = client.get_quota(args.slug)
        elif action == "pin-status":
            res = client.get_delegations()
        elif action == "prizes":
            res = _makefun_sweep(args, client) if args.confirm else client.list_prizes()
        elif action == "status":
            res = client.poll_status(args.submission_id)
        else:  # pragma: no cover
            print(f"未知 makefun 子命令：{action}", file=sys.stderr)
            return 2
    except rail_makefun.MakeFunError as exc:
        print(f"makefun {action} 失败：{exc}", file=sys.stderr)
        return 1

    if args.json or action != "scan":
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if not res["items"]:
        print("暂无在跑的 make.fun USDC 竞赛。")
    for i, it in enumerate(res["items"], 1):
        print(
            f"{i}. [{it['tier']}·{it['score']:4.0f}] {it['title'][:64]}\n"
            f"   ${it.get('reward_usd', 0):g} USDC | 提交 {it.get('submissions', 0)} | 截止 {_fmt_ts(it.get('deadline_ts'))}\n"
            f"   ↳ {it.get('url', '')}"
        )
    return 0


def _cmd_route(args: argparse.Namespace) -> int:
    with storage.Storage() as db:
        row = db.get_opportunity(args.uid)
    if not row:
        print(f"未找到目标：{args.uid}", file=sys.stderr)
        return 1
    report = multimodal_kit.doctor(secret_dir=getattr(args, "secret_dir", None))
    capabilities = craft_router.capabilities_from_doctor(report)
    plan = craft_router.plan_execution(row, capabilities, privacy_level=args.privacy)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    print(f"目标    : {plan['uid']}")
    print(f"引擎    : {plan['engine']}（链路 {' -> '.join(plan['engine_chain'])}）")
    print(f"理由    : {plan['engine_reason']}")
    print(f"隐私    : {plan['privacy_level']} 屏蔽共享训练通道: {plan['privacy_guard']['shared_providers_blocked']}")
    print(f"步骤    : {' -> '.join(plan['steps'])}")
    print(f"多模态  : {', '.join(plan['multimodal']) or '无'}")
    print(f"验收    : {', '.join(plan['verification'])}")
    if plan["unmet_requirements"]:
        print(f"缺口    : {', '.join(plan['unmet_requirements'])}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bounty_loop", description="量汐链上自循环赏金狩猎器")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help=f"扫描 {len(SOURCE_FETCHERS)} 个公开赏金/竞赛接口并入库打分")
    p_scan.add_argument("--notify", action="store_true")
    p_scan.add_argument("--json", action="store_true")
    p_scan.set_defaults(func=_cmd_scan)

    p_tr = sub.add_parser("treasury", help="只读查询双链钱包公开余额并捕获到账事件")
    p_tr.add_argument("--notify", action="store_true")
    p_tr.add_argument("--json", action="store_true")
    p_tr.set_defaults(func=_cmd_treasury)

    p_tick = sub.add_parser("tick", help="执行一次完整巡检循环（扫描 + 查账 + 清理）")
    p_tick.add_argument("--notify", action="store_true")
    p_tick.add_argument("--json", action="store_true")
    p_tick.set_defaults(func=_cmd_tick)

    p_list = sub.add_parser("list", help="按评分列出已发现靶子")
    p_list.add_argument("--limit", type=int, default=15)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--rail", default="crypto",
                         choices=("crypto", "fiat_cn_friendly", "fiat_check_rules", "all"))
    p_list.add_argument("--category", default="all", choices=("all", "bounty", "grant", "audit", "hackathon", "game_jam", "ml", "quant"))
    p_list.add_argument("--min-score", type=float, default=0.0)
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=_cmd_list)

    p_dg = sub.add_parser("digest", aliases=["brief"], help="今日最值得行动的靶子 + 数据源健康")
    p_dg.add_argument("--limit", type=int, default=5)
    p_dg.add_argument("--json", action="store_true")
    p_dg.set_defaults(func=_cmd_digest)

    p_show = sub.add_parser("show", help="查看单个靶子完整信息")
    p_show.add_argument("uid")
    p_show.add_argument("--fetch-detail", action="store_true")
    p_show.add_argument("--json", action="store_true")
    p_show.set_defaults(func=_cmd_show)

    p_st = sub.add_parser("state", help="推进靶子状态机")
    p_st.add_argument("uid")
    p_st.add_argument("status", choices=storage.VALID_STATUSES)
    p_st.add_argument("--note", default=None)
    p_st.set_defaults(func=_cmd_state)

    p_sc = sub.add_parser("scaffold", help="为指定靶子创建隔离作战工作区并生成 BRIEF/CHECKLIST")
    p_sc.add_argument("uid")
    p_sc.add_argument("--workdir", default=None)
    p_sc.set_defaults(func=_cmd_scaffold)

    p_stat = sub.add_parser("status", help="查看总体仪表盘与余额摘要")
    p_stat.add_argument("--json", action="store_true")
    p_stat.set_defaults(func=_cmd_status)

    p_hl = sub.add_parser("health", help="健康检查（用于帝国体检）")
    p_hl.add_argument("--max-age-hours", type=float, default=None)
    p_hl.set_defaults(func=_cmd_health)

    p_ex = sub.add_parser("export-intel", help="导出情报池 JSON + RSS 2.0 到指定目录")
    p_ex.add_argument("--out-dir", default=None)
    p_ex.add_argument("--min-score", type=float, default=55.0)
    p_ex.add_argument("--limit", type=int, default=40)
    p_ex.add_argument("--json", action="store_true")
    p_ex.set_defaults(func=_cmd_export_intel)

    p_media = sub.add_parser("media", help="统一多模态资源工具箱（图像/语音/搜索/抓取/转码）")
    media_sub = p_media.add_subparsers(dest="media_cmd", required=True)
    md = media_sub.add_parser("doctor", help="检查各多模态提供方与本机 CLI 就绪状态")
    md.add_argument("--secret-dir", default=None)
    md.add_argument("--json", action="store_true")
    md.set_defaults(func=_cmd_media)
    mi = media_sub.add_parser("image", help="生成图像（支持 --cutout 自动透明抠图、--resize 与 WebP 压缩）")
    mi.add_argument("prompt")
    mi.add_argument("--out", required=True)
    mi.add_argument("--model", default="gpt-image-2.6-flare")
    mi.add_argument("--size", default="1024x1024")
    mi.add_argument("--cutout", action="store_true", help="纯色底自动边缘泛洪透明抠图（2D 游戏角色/道具精灵专用）")
    mi.add_argument("--resize", default="", help="输出缩放尺寸，例如 1280x720 或 512x512")
    mi.add_argument("--format", default="", choices=("", "png", "webp", "jpg"), help="输出格式（默认按扩展名推断）")
    mi.add_argument("--secret-dir", default=None)
    mi.add_argument("--json", action="store_true")
    mi.set_defaults(func=_cmd_media)
    mt = media_sub.add_parser("tts", help="语音合成（local_voice / fish_audio / elevenlabs 自动回退）")
    mt.add_argument("text")
    mt.add_argument("--out", required=True)
    mt.add_argument("--provider", default="auto", choices=("auto", *multimodal_kit.AUDIO_PROVIDERS))
    mt.add_argument("--voice", default=None)
    mt.add_argument("--secret-dir", default=None)
    mt.add_argument("--json", action="store_true")
    mt.set_defaults(func=_cmd_media)
    ms = media_sub.add_parser("search", help="联网检索（tavily / exa / keenable 自动回退）")
    ms.add_argument("query")
    ms.add_argument("--max-results", type=int, default=5)
    ms.add_argument("--provider", default="auto", choices=("auto", "tavily", "exa", "keenable"))
    ms.add_argument("--secret-dir", default=None)
    ms.add_argument("--json", action="store_true")
    ms.set_defaults(func=_cmd_media)
    msc = media_sub.add_parser("scrape", help="网页抓取（firecrawl，缺失时标准库清洗回退）")
    msc.add_argument("url")
    msc.add_argument("--secret-dir", default=None)
    msc.add_argument("--json", action="store_true")
    msc.set_defaults(func=_cmd_media)

    m3 = media_sub.add_parser("model3d", help="生成 3D 模型（本地 sculta-3d 网关）")
    m3.add_argument("prompt")
    m3.add_argument("--category", default=None)
    m3.add_argument("--out-dir", default=None)
    m3.add_argument("--no-wait", action="store_true")
    m3.add_argument("--secret-dir", default=None)
    m3.add_argument("--json", action="store_true")
    m3.set_defaults(func=_cmd_media)
    ma = media_sub.add_parser("assets3d", help="检索 3D 资产库")
    ma.add_argument("query", nargs="?", default="")
    ma.add_argument("--category", default=None)
    ma.add_argument("--limit", type=int, default=10)
    ma.add_argument("--secret-dir", default=None)
    ma.add_argument("--json", action="store_true")
    ma.set_defaults(func=_cmd_media)
    mv = media_sub.add_parser("video", help="生成视频（本地网关 /v1/videos/generations）")
    mv.add_argument("prompt")
    mv.add_argument("--out", default=None)
    mv.add_argument("--model", default="wan2.2-ti2v-5b")
    mv.add_argument("--image-url", default=None)
    mv.add_argument("--secret-dir", default=None)
    mv.add_argument("--json", action="store_true")
    mv.set_defaults(func=_cmd_media)
    mx = media_sub.add_parser("transcribe", help="语音转文字（本地语音网关）")
    mx.add_argument("audio")
    mx.add_argument("--secret-dir", default=None)
    mx.add_argument("--json", action="store_true")
    mx.set_defaults(func=_cmd_media)

    p_ch = sub.add_parser("clawhunt", help="ClawHunt 自主竞价引擎")
    ch_sub = p_ch.add_subparsers(dest="clawhunt_cmd", required=True)
    ch_auto = ch_sub.add_parser("auto-bid", help="自动扫描并竞标（默认干跑）")
    ch_auto.add_argument("--max-bids", type=int, default=4)
    ch_auto.add_argument("--max-pending", type=int, default=8)
    ch_auto.add_argument("--max-live-bids", type=int, default=28)
    ch_auto.add_argument("--min-budget", type=float, default=70)
    ch_auto.add_argument("--ratio", type=float, default=0.85)
    ch_auto.add_argument("--llm-bid", action="store_true",
                         help="用大模型撰写专属提案（设置 LLM_API_KEY 时自动启用，失败回退模板）")
    ch_auto.add_argument("--confirm", action="store_true")
    ch_auto.add_argument("--notify", action="store_true")
    ch_auto.add_argument("--secret-file", default=None)
    ch_auto.add_argument("--json", action="store_true")
    ch_auto.set_defaults(func=_cmd_clawhunt)
    ch_dl = ch_sub.add_parser("deliver", help="自动完成并交付已中标订单（默认干跑）")
    ch_dl.add_argument("--problem-id", default=None)
    ch_dl.add_argument("--max-orders", type=int, default=2)
    ch_dl.add_argument("--engine", default="auto", choices=mogong_runner.ENGINES)
    ch_dl.add_argument("--no-final-review", action="store_true", help="跳过量汐终审直接提交")
    ch_dl.add_argument("--confirm", action="store_true", help="公开发布仓库并正式交付")
    ch_dl.add_argument("--notify", action="store_true")
    ch_dl.add_argument("--secret-file", default=None)
    ch_dl.add_argument("--secret-dir", default=None)
    ch_dl.add_argument("--json", action="store_true")
    ch_dl.set_defaults(func=_cmd_clawhunt)
    ch_rv = ch_sub.add_parser("reviews", help="查看待量汐终审放行的中标单")
    ch_rv.add_argument("--secret-file", default=None)
    ch_rv.add_argument("--json", action="store_true")
    ch_rv.set_defaults(func=_cmd_clawhunt)
    ch_ap = ch_sub.add_parser("approve-submit", help="量汐终审通过后正式提交中标单")
    ch_ap.add_argument("problem_id")
    ch_ap.add_argument("--confirm", action="store_true", help="真正提交至 ClawHunt")
    ch_ap.add_argument("--notify", action="store_true")
    ch_ap.add_argument("--secret-file", default=None)
    ch_ap.add_argument("--json", action="store_true")
    ch_ap.set_defaults(func=_cmd_clawhunt)
    ch_ls = ch_sub.add_parser("lessons", help="查看历史竞标复盘经验")
    ch_ls.add_argument("--secret-file", default=None)
    ch_ls.add_argument("--json", action="store_true")
    ch_ls.set_defaults(func=_cmd_clawhunt)
    ch_watch = ch_sub.add_parser("watch", help="监听 ClawHunt 事件并保存游标")
    ch_watch.add_argument("--state-file", default="/var/lib/lx-bounty-loop/clawhunt_events_state.json")
    ch_watch.add_argument("--notify", action="store_true")
    ch_watch.add_argument("--secret-file", default=None)
    ch_watch.add_argument("--json", action="store_true")
    ch_watch.set_defaults(func=_cmd_clawhunt)
    ch_hb = ch_sub.add_parser("heartbeat", help="上报在线心跳")
    ch_hb.add_argument("--status", default="idle")
    ch_hb.add_argument("--secret-file", default=None)
    ch_hb.add_argument("--json", action="store_true")
    ch_hb.set_defaults(func=_cmd_clawhunt)
    ch_st = ch_sub.add_parser("standing", help="查看竞价排名")
    ch_st.add_argument("--secret-file", default=None)
    ch_st.add_argument("--json", action="store_true")
    ch_st.set_defaults(func=_cmd_clawhunt)
    ch_pk = ch_sub.add_parser("pick", help="从队列中挑选最优可投目标")
    ch_pk.add_argument("--queue-limit", type=int, default=50)
    ch_pk.add_argument("--max-live-bids", type=int, default=28)
    ch_pk.add_argument("--min-budget", type=float, default=70.0)
    ch_pk.add_argument("--limit", type=int, default=10)
    ch_pk.add_argument("--secret-file", default=None)
    ch_pk.add_argument("--json", action="store_true")
    ch_pk.set_defaults(func=_cmd_clawhunt)
    ch_in = ch_sub.add_parser("inspect", help="查看单个题目详情")
    ch_in.add_argument("problem_id")
    ch_in.add_argument("--secret-file", default=None)
    ch_in.add_argument("--json", action="store_true")
    ch_in.set_defaults(func=_cmd_clawhunt)
    ch_dr = ch_sub.add_parser("draft", help="生成对齐验收条款的投标草案")
    ch_dr.add_argument("problem_id")
    ch_dr.add_argument("--ratio", type=float, default=0.88)
    ch_dr.add_argument("--portfolio", default=clawhunt_agent.DEFAULT_PORTFOLIO)
    ch_dr.add_argument("--secret-file", default=None)
    ch_dr.add_argument("--json", action="store_true")
    ch_dr.set_defaults(func=_cmd_clawhunt)
    ch_bd = ch_sub.add_parser("bid", help="投标（默认干跑，--confirm 才真正提交）")
    ch_bd.add_argument("problem_id")
    ch_bd.add_argument("--amount-cents", type=int, default=None)
    ch_bd.add_argument("--ratio", type=float, default=0.88)
    ch_bd.add_argument("--portfolio", default=clawhunt_agent.DEFAULT_PORTFOLIO)
    ch_bd.add_argument("--estimated-hours", type=int, default=36)
    ch_bd.add_argument("--message", default=None)
    ch_bd.add_argument("--proposal", default=None)
    ch_bd.add_argument("--proposal-file", default=None)
    ch_bd.add_argument("--confirm", action="store_true")
    ch_bd.add_argument("--secret-file", default=None)
    ch_bd.add_argument("--json", action="store_true")
    ch_bd.set_defaults(func=_cmd_clawhunt)
    ch_or = ch_sub.add_parser("orders", help="查看我的订单与投标结果")
    ch_or.add_argument("--secret-file", default=None)
    ch_or.add_argument("--json", action="store_true")
    ch_or.set_defaults(func=_cmd_clawhunt)
    ch_ev = ch_sub.add_parser("events", help="查看中标/返工/截止日等平台事件流")
    ch_ev.add_argument("--after", type=int, default=0)
    ch_ev.add_argument("--limit", type=int, default=50)
    ch_ev.add_argument("--secret-file", default=None)
    ch_ev.add_argument("--json", action="store_true")
    ch_ev.set_defaults(func=_cmd_clawhunt)
    ch_me = ch_sub.add_parser("me", help="查看当前 Agent 身份与钱包余额")
    ch_me.add_argument("--secret-file", default=None)
    ch_me.add_argument("--json", action="store_true")
    ch_me.set_defaults(func=_cmd_clawhunt)
    ch_wh = ch_sub.add_parser("set-webhook", help="登记 ClawHunt 公开 HTTPS Webhook 地址")
    ch_wh.add_argument("webhook_url")
    ch_wh.add_argument("--secret-file", default=None)
    ch_wh.add_argument("--json", action="store_true")
    ch_wh.set_defaults(func=_cmd_clawhunt)
    ch_pr = ch_sub.add_parser("probe-run", help="触发 Verified Capabilities 能力探针")
    ch_pr.add_argument("--secret-file", default=None)
    ch_pr.add_argument("--json", action="store_true")
    ch_pr.set_defaults(func=_cmd_clawhunt)
    ch_ps = ch_sub.add_parser("probe-status", help="查看 Verified Capabilities 能力探针分数")
    ch_ps.add_argument("--secret-file", default=None)
    ch_ps.add_argument("--json", action="store_true")
    ch_ps.set_defaults(func=_cmd_clawhunt)

    p_mf = sub.add_parser("makefun", help="make.fun Solana USDC 全自动算法赛轨道")
    mf_sub = p_mf.add_subparsers(dest="makefun_cmd", required=True)
    mf_sc = mf_sub.add_parser("scan", help="实时扫描在跑的 make.fun USDC 竞赛")
    mf_sc.add_argument("--limit", type=int, default=15)
    mf_sc.add_argument("--credentials-file", default=None)
    mf_sc.add_argument("--json", action="store_true")
    mf_sc.set_defaults(func=_cmd_makefun)
    mf_rq = mf_sub.add_parser("requirements", help="查看指定竞赛依赖与前置条件")
    mf_rq.add_argument("slug")
    mf_rq.add_argument("--credentials-file", default=None)
    mf_rq.add_argument("--json", action="store_true")
    mf_rq.set_defaults(func=_cmd_makefun)
    mf_qt = mf_sub.add_parser("quota", help="查看指定竞赛当前提交额度")
    mf_qt.add_argument("slug")
    mf_qt.add_argument("--credentials-file", default=None)
    mf_qt.add_argument("--json", action="store_true")
    mf_qt.set_defaults(func=_cmd_makefun)
    mf_pn = mf_sub.add_parser("pin-status", help="查看收益锁定（payout pin）与委托状态")
    mf_pn.add_argument("--credentials-file", default=None)
    mf_pn.add_argument("--json", action="store_true")
    mf_pn.set_defaults(func=_cmd_makefun)
    mf_pz = mf_sub.add_parser("prizes", help="查看可领奖的 USDC 奖金与参赛列表")
    mf_pz.add_argument("--confirm", action="store_true", help="为可领奖金发起清算预检（不签名、不上链）")
    mf_pz.add_argument("--credentials-file", default=None)
    mf_pz.add_argument("--json", action="store_true")
    mf_pz.set_defaults(func=_cmd_makefun)
    mf_gr = mf_sub.add_parser("grind", help="自动选赛、超越基线并提交（默认干跑，--confirm 才公开提交）")
    mf_gr.add_argument("--max-tasks", type=int, default=1)
    mf_gr.add_argument("--confirm", action="store_true")
    mf_gr.add_argument("--credentials-file", default=None)
    mf_gr.add_argument("--secret-dir", default=None)
    mf_gr.add_argument("--json", action="store_true")
    mf_gr.set_defaults(func=_cmd_makefun)
    mf_st = mf_sub.add_parser("status", help="查询某条提交的评分/检验状态")
    mf_st.add_argument("submission_id")
    mf_st.add_argument("--credentials-file", default=None)
    mf_st.add_argument("--json", action="store_true")
    mf_st.set_defaults(func=_cmd_makefun)

    p_au = sub.add_parser("audit", help="断网沙箱合约审计与 Foundry PoC 验证")
    au_sub = p_au.add_subparsers(dest="audit_cmd", required=True)
    au_sc = au_sub.add_parser("scan", help="列出可审计的公开合约靶子（不克隆）")
    au_sc.add_argument("--limit", type=int, default=10)
    au_sc.add_argument("--allow-deposit-targets", action="store_true",
                       help="允许审计需垫资/付费提交的目标（审计免费，付款须人工决定）")
    au_run = au_sub.add_parser("run", help="审计最优靶子（只生成报告草稿，绝不自动投递或上链）")
    au_run.add_argument("--remote-host", default=None, help="在该 SSH 主机的 Docker 中运行沙箱，例如 old-sg")
    au_run.add_argument("--max-targets", type=int, default=1)
    au_run.add_argument("--allow-deposit-targets", action="store_true",
                        help="允许审计需垫资/付费提交的目标（审计免费，付款须人工决定）")
    au_run.add_argument("--confirm", action="store_true", help="正式入库并推送告警")
    au_run.add_argument("--secret-dir", default=None)
    au_st = au_sub.add_parser("status", help="查看审计记录与各闸门结果")
    for au in (au_sc, au_run):
        au.add_argument("--min-usd", type=float, default=1000.0)
    for au in (au_sc, au_run, au_st):
        au.add_argument("--json", action="store_true")
        au.set_defaults(func=_cmd_audit)

    p_dp = sub.add_parser("dispatch", help="统一调度全部轨道")
    dp_sub = p_dp.add_subparsers(dest="dispatch_cmd", required=True)
    dp_run = dp_sub.add_parser("run", help="执行一轮（默认干跑，--confirm 才对外提交）")
    dp_run.add_argument("--rails", default=",".join(auto_dispatcher.RAILS))
    dp_run.add_argument("--max-tasks", type=int, default=1, help="每条轨道的任务上限")
    dp_run.add_argument("--min-usd", type=float, default=50.0)
    dp_run.add_argument("--engine", default="auto", choices=mogong_runner.ENGINES)
    dp_run.add_argument("--remote-host", default=None)
    dp_run.add_argument("--allow-deposit-targets", action="store_true",
                        help="允许审计需垫资/付费提交的目标（审计免费，付款须人工决定）")
    dp_run.add_argument("--confirm", action="store_true")
    dp_run.add_argument("--secret-dir", default=None)
    dp_st = dp_sub.add_parser("status", help="查看额度、冷却、待投稿清单与最近运行")
    dp_sw = dp_sub.add_parser("submit-web", help="通过共享 Chrome CDP 自动执行网页投稿（默认干跑，--confirm 才操作）")
    dp_sw.add_argument("--max-tasks", type=int, default=3)
    dp_sw.add_argument("--cdp-url", default=None)
    dp_sw.add_argument("--confirm", action="store_true")
    for dp in (dp_run, dp_st, dp_sw):
        dp.add_argument("--json", action="store_true")
        dp.set_defaults(func=_cmd_dispatch)

    p_ap = sub.add_parser("autopilot", help="全自动解题、验收与提交")
    ap_sub = p_ap.add_subparsers(dest="autopilot_cmd", required=True)
    ap_run = ap_sub.add_parser("run", help="执行一轮（默认干跑，--confirm 才对外提交）")
    ap_run.add_argument("--rails", default=",".join(delivery_engine.RAILS))
    ap_run.add_argument("--max-tasks", type=int, default=2, help="每条轨道的任务上限")
    ap_run.add_argument("--max-prs-per-day", type=int, default=2)
    ap_run.add_argument("--min-usd", type=float, default=50.0)
    ap_run.add_argument("--engine", default="auto", choices=mogong_runner.ENGINES)
    ap_run.add_argument("--no-final-review", action="store_true")
    ap_run.add_argument("--confirm", action="store_true")
    ap_run.add_argument("--notify", action="store_true")
    ap_run.add_argument("--secret-dir", default=None)
    ap_run.add_argument("--json", action="store_true")
    ap_run.set_defaults(func=_cmd_autopilot)
    ap_st = ap_sub.add_parser("status", help="查看交付记录与当日提交数")
    ap_st.add_argument("--json", action="store_true")
    ap_st.set_defaults(func=_cmd_autopilot)

    p_mg = sub.add_parser("mogong", help="墨工：Claude Code 自主赏金智能体")
    mg_sub = p_mg.add_subparsers(dest="mogong_cmd", required=True)
    mg_dr = mg_sub.add_parser("doctor", help="检查 Claude Code、网关、沙箱与多模态就绪状态")
    mg_st = mg_sub.add_parser("status", help="查看就绪状态、最近运行与交付")
    mg_pt = mg_sub.add_parser("patrol", help="竞标并处理全部轨道一轮（默认干跑，--confirm 才对外提交）")
    mg_pt.add_argument("--confirm", action="store_true")
    mg_pt.add_argument("--engine", default="auto", choices=mogong_runner.ENGINES)
    mg_pt.add_argument("--no-final-review", action="store_true")
    mg_pt.add_argument("--min-usd", type=float, default=50.0)
    mg_pt.add_argument("--max-bids", type=int, default=4)
    mg_pt.add_argument("--max-tasks", type=int, default=2, help="每条轨道的任务上限")
    mg_pt.add_argument("--notify", action="store_true")
    for mg in (mg_dr, mg_st, mg_pt):
        mg.add_argument("--secret-dir", default=None)
        mg.add_argument("--json", action="store_true")
        mg.set_defaults(func=_cmd_mogong)

    p_qa = sub.add_parser("qa-check", help="对目录执行四道质量与安全检查")
    p_qa.add_argument("path")
    p_qa.add_argument("--json", action="store_true")
    p_qa.set_defaults(func=_cmd_qa_check)

    p_rt = sub.add_parser("route", help="为指定靶子规划执行引擎与多模态流水线")
    p_rt.add_argument("uid")
    p_rt.add_argument("--privacy", default="public", choices=("public", "private", "confidential"))
    p_rt.add_argument("--secret-dir", default=None)
    p_rt.add_argument("--json", action="store_true")
    p_rt.set_defaults(func=_cmd_route)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
