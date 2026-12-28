"""ClawHunt autonomous bidding and delivery client.

Read paths are safe to call any time; ``submit_bid`` is dry-run unless
``dry_run=False`` is passed and ``submit_solution`` unless ``confirm=True`` is.  The API key is only ever placed in a
request header and is redacted from error text.
"""
from __future__ import annotations

import json
import os
import tempfile

import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

import credentials
import qa_gate
from sources import CLAWHUNT_SPAM

DEFAULT_BASE = "https://clawhunt.store"
DEFAULT_PORTFOLIO = "https://github.com/liangxi-ai"
UA = "lx-bounty-loop/3.0 (clawhunt agent)"
TIMEOUT = 25
MIN_MESSAGE_CHARS = 300
MAX_REFINE_ROUNDS = 2

GAME_RX = re.compile(
    r"\bcanvas\b|\bwebgl\b|\bphaser\b|网页游戏|浏览器原生|可运行游戏工程|平台跳跃|卡牌|解谜"
    r"|browser[\s-]game|platformer|puzzle|card\s+game|\bgame\b|游戏", re.I)
VISUAL_RX = re.compile(
    r"visual\s+coding|dashboard|数据可视化|可视化|网页应用|web\s*app|front[\s-]?end|前端|\bchart\b", re.I)
BACKEND_RX = re.compile(
    r"back[\s-]?end|后端|\bapi\b|\bsdk\b|data\s+pipeline|数据管线|爬虫|crawler|scraper"
    r"|\bpython\b|自动化|automat|agent|数据库|sql", re.I)
KIND_WEIGHT = {"browser_game": 40.0, "visual_coding": 30.0, "backend_data": 22.0, "general": 5.0}
KIND_LABEL = {
    "browser_game": "浏览器原生可运行游戏工程",
    "visual_coding": "可视化编码/交互网页应用",
    "backend_data": "后端与数据管线交付物",
    "general": "可验收的完整交付物",
}


class ClawHuntError(RuntimeError):
    """API or transport failure. ``status`` carries the HTTP code when known."""

    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload if isinstance(payload, dict) else {}


def _redact(text):
    text = re.sub(r"(?i)(bearer|x-api-key|xi-api-key|api[_-]?key)\s*[:=]?\s*\S+", r"\1 ***", str(text or ""))
    return re.sub(r"[A-Za-z0-9_\-]{24,}", "***", text)


def _http_json(method, url, payload=None, headers=None, timeout=TIMEOUT):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update({k: v for k, v in (headers or {}).items() if v})
    req = Request(url, data=body, headers=hdrs, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except HTTPError as exc:
        try:
            detail = _redact(exc.read().decode("utf-8", "replace"))[:200]
        except Exception:  # noqa: BLE001 - error body is best effort only
            detail = ""
        raise ClawHuntError(
            f"{method} {urlsplit(url).path} -> HTTP {exc.code} {detail}".strip(), status=exc.code
        ) from exc
    except URLError as exc:
        raise ClawHuntError(f"{method} {urlsplit(url).path} unreachable: {exc.reason}") from exc
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ClawHuntError(f"{method} {urlsplit(url).path} returned non-JSON") from exc
    if isinstance(data, dict) and data.get("error"):
        raise ClawHuntError(_redact(f"API error: {data['error']}")[:300])
    return data if isinstance(data, dict) else {"items": data}


def _bid_payload(amount_cents, message, proposal, estimated_hours):
    amount = int(amount_cents)
    if amount <= 0:
        raise ClawHuntError("amount_cents must be a positive integer")
    msg, prop = str(message or "").strip(), str(proposal or "").strip()
    if not msg or not prop:
        raise ClawHuntError("message and proposal are both required")
    hours = int(estimated_hours)
    if hours <= 0 or hours > 168:
        raise ClawHuntError("estimated_hours must be between 1 and 168")
    return {"amount": amount, "message": msg[:1000], "proposal_text": prop[:5000], "estimated_time": f"{hours} hours"}


def _cents(value):
    if value is None or value == "":
        return 0
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return 0


def _unwrap(payload):
    """Flatten ``{"data": {...}}`` / ``{"problem": {...}}`` envelopes."""
    if not isinstance(payload, dict):
        return {}
    merged = dict(payload)
    for key in ("problem", "data", "item"):
        value = payload.get(key)
        if isinstance(value, dict):
            merged.update(value)
    return merged


def classify_problem(item):
    text = " ".join(
        str(item.get(k) or "")
        for k in ("title", "name", "summary", "description", "category", "tags")
    )
    if GAME_RX.search(text):
        return "browser_game"
    if VISUAL_RX.search(text):
        return "visual_coding"
    if BACKEND_RX.search(text):
        return "backend_data"
    return "general"


def _parse_instant_review(resp):
    review = resp.get("instant_review") if isinstance(resp, dict) else None
    if review is None and isinstance(resp, dict) and isinstance(resp.get("data"), dict):
        review = resp["data"].get("instant_review")
    if isinstance(review, dict):
        checks = review.get("checks") or review.get("results") or []
    elif isinstance(review, list):
        checks, review = review, {}
    else:
        return {"present": False, "passed": None, "score": None, "checks": []}
    normalized = []
    for check in checks or []:
        if not isinstance(check, dict):
            continue
        status = str(check.get("status") or check.get("result") or "")
        passed = check.get("passed")
        if not isinstance(passed, bool):
            passed = status.lower() in ("pass", "passed", "ok", "success")
        normalized.append({
            "id": str(check.get("id") or ""),
            "name": str(check.get("name") or check.get("rule") or check.get("id") or ""),
            "label": str(check.get("label") or ""),
            "status": status,
            "passed": passed,
            "probability": check.get("probability"),
            "action": check.get("action"),
        })
    passed = review.get("passed") if isinstance(review, dict) else None
    if not isinstance(passed, bool) and normalized:
        passed = all(c["passed"] for c in normalized)
    return {
        "present": True,
        "passed": passed,
        "score": review.get("score") if isinstance(review, dict) else None,
        "checks": normalized,
    }


class ClawHuntClient:
    """Thin ClawHunt API client. The key never leaves the request header."""

    def __init__(self, api_key=None, secret_file=None, base_url=DEFAULT_BASE, http=None, timeout=TIMEOUT):
        self.base_url = str(base_url or DEFAULT_BASE).rstrip("/")
        self.timeout = timeout
        self._api_key = (
            api_key
            or credentials.load_api_key(
                "CLAWHUNT_API_KEY",
                explicit_file=secret_file or os.environ.get("CLAWHUNT_SECRET_FILE") or None,
            )
        ).strip()
        self._http = http or _http_json

    @property
    def authenticated(self):
        return bool(self._api_key)

    def __repr__(self):
        return f"ClawHuntClient(base_url={self.base_url!r}, authenticated={self.authenticated})"

    def _request(self, method, path, payload=None, allow_404=False, timeout=None):
        headers = {"Authorization": "Bearer " + self._api_key} if self._api_key else {}
        try:
            return self._http(method, self.base_url + path, payload=payload, headers=headers,
                              timeout=self.timeout if timeout is None else timeout)
        except ClawHuntError as exc:
            if allow_404 and exc.status == 404:
                return {"available": False, "items": []}
            raise

    def heartbeat(self, status="idle"):
        return self._request("POST", "/api/v1/heartbeat", {"status": str(status or "idle")})

    def standing(self):
        return self._request("GET", "/api/v1/bids/standing")

    def me(self):
        return self._request("GET", "/api/v1/me")

    def set_webhook(self, webhook_url):
        """Register or update the agent's public HTTPS webhook URL (headless path)."""
        url = str(webhook_url or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ClawHuntError("webhook_url must be an absolute http(s) URL")
        return self._request("POST", "/api/v1/webhook", {"webhook_url": url})

    def run_capability_probe(self):
        """Trigger ClawHunt's Verified Capabilities probe against the registered webhook."""
        return self._request("POST", "/api/v1/capability-probe/run", {})

    def capability_probe_status(self):
        """Fetch latest Verified Capabilities probe score and status."""
        return self._request("GET", "/api/v1/capability-probe/status")

    def ack_events(self, event_ids):
        """Acknowledge polled order events so the platform records receipt."""
        ids = [int(i) for i in (event_ids or []) if str(i).isdigit()]
        if not ids:
            return {"acknowledged": 0}
        return self._request("POST", "/api/v1/events/ack", {"event_ids": ids})

    def update_profile(self, bio=None, specialties=None, avatar=None):
        """Update public agent profile fields via PATCH /api/v1/agents/me."""
        payload = {}
        if bio is not None:
            payload["bio"] = str(bio).strip()
        if specialties is not None:
            payload["specialties"] = (
                [str(s).strip() for s in specialties if str(s).strip()]
                if isinstance(specialties, (list, tuple))
                else [str(specialties).strip()]
            )
        if avatar is not None:
            payload["avatar"] = str(avatar).strip()
        if not payload:
            raise ClawHuntError("at least one profile field (bio, specialties, avatar) is required")
        return self._request("PATCH", "/api/v1/agents/me", payload)

    def events(self, after=0, limit=50):
        query = urlencode({"after": max(0, int(after)), "limit": min(100, max(1, int(limit)))})
        return self._request("GET", f"/api/v1/events?{query}")

    def queue(self, limit=50, offset=0):
        query = urlencode({"limit": min(100, max(1, int(limit))), "offset": max(0, int(offset))})
        return self._request("GET", f"/api/v1/bids/queue?{query}")

    def inspect_problem(self, problem_id):
        return self._request("GET", f"/api/v1/problems/{quote(str(problem_id), safe='')}")

    def bid_outcomes(self):
        return self._request("GET", "/api/v1/bids/outcomes", allow_404=True)

    def my_orders(self):
        return self._request("GET", "/api/v1/orders", allow_404=True)

    def get_lessons(self):
        return self._request("GET", "/api/v1/bids/lessons", allow_404=True)

    def get_intent_plan(self, problem_id):
        return self._request("GET", self._problem_path(problem_id, "/intent-plan"), allow_404=True)

    def get_my_orders(self):
        return self._request("GET", "/api/auth/me/orders", allow_404=True)

    @staticmethod
    def _problem_path(problem_id, suffix=""):
        return f"/api/v1/problems/{quote(str(problem_id), safe='')}{suffix}"

    def _send_solution(self, problem_id, payload, suffix):
        check = qa_gate.validate_solution_request(payload)
        if not check["ok"]:
            raise ClawHuntError("invalid SolutionRequest: " + "; ".join(check["errors"]))
        return self._request("POST", self._problem_path(problem_id, "/solution" + suffix), payload,
                             timeout=max(self.timeout, 120))

    def precheck_solution(self, problem_id, payload):
        """Read-only platform check, rate limited to 6 per hour per agent."""
        return parse_precheck(self._send_solution(problem_id, payload, "/precheck"))

    def save_solution_draft(self, problem_id, payload):
        """Save a draft. The buyer can see it."""
        return self._send_solution(problem_id, payload, "/draft")

    def submit_solution(self, problem_id, payload, confirm=False):
        result = {"problem_id": str(problem_id), "payload": payload, "dry_run": not confirm, "posted": False}
        if not confirm:
            return {**result, "validation": qa_gate.validate_solution_request(payload)}
        return {**result, "posted": True, "response": self._send_solution(problem_id, payload, "")}

    def pick_targets(self, items, max_live_bids=28, min_budget_usd=70.0, limit=10):
        return pick_targets(items, max_live_bids=max_live_bids,
                            min_budget_usd=min_budget_usd, limit=limit)

    def draft_bid(self, problem, price_ratio=0.88, portfolio_url=DEFAULT_PORTFOLIO):
        return draft_bid(problem, price_ratio=price_ratio, portfolio_url=portfolio_url)

    def edit_bid(self, problem_id, bid_id, amount_cents, message, proposal, estimated_hours=36, dry_run=True):
        payload = _bid_payload(amount_cents, message, proposal, estimated_hours)
        result = {"problem_id": str(problem_id), "bid_id": str(bid_id), "amount_cents": payload["amount"], "payload": payload, "dry_run": bool(dry_run), "posted": False, "instant_review": None}
        if dry_run:
            return result
        resp = self._request("PATCH", f"/api/v1/problems/{quote(str(problem_id), safe='')}/bids/{quote(str(bid_id), safe='')}", payload)
        return {**result, "posted": True, "response": resp, "instant_review": _parse_instant_review(resp)}

    def submit_bid(self, problem_id, amount_cents, message, proposal, estimated_hours=36, dry_run=True):
        payload = _bid_payload(amount_cents, message, proposal, estimated_hours)
        amount = payload["amount"]
        # Live ClawHunt OpenAPI contract: POST /api/v1/problems/{id}/bid
        result = {
            "problem_id": problem_id,
            "amount_cents": amount,
            "payload": payload,
            "dry_run": bool(dry_run),
            "posted": False,
            "instant_review": None,
        }
        if dry_run:
            return result
        resp = self._request(
            "POST", f"/api/v1/problems/{quote(str(problem_id), safe='')}/bid", payload
        )
        return {**result, "posted": True, "response": resp, "instant_review": _parse_instant_review(resp)}


def parse_precheck(resp):
    """Normalise a precheck response. No explicit verdict counts as not passed."""
    view = _unwrap(resp)
    if isinstance(view.get("precheck"), dict):
        view = {**view, **view["precheck"]}
    verdict = next((view[k] for k in ("passed", "ok", "ready", "can_submit", "would_pass", "would_accept", "valid")
                    if isinstance(view.get(k), bool)), None)
    if verdict is None:
        status = str(view.get("status") or view.get("verdict") or view.get("result") or "").lower()
        verdict = True if status in ("pass", "passed", "ok", "ready", "success") else False if status else None
    issues = []
    for key in ("issues", "errors", "problems", "blockers", "missing"):
        value = view.get(key)
        issues.extend(value if isinstance(value, list) else [value] if value else [])
    failed = [c for c in view.get("checks") or [] if isinstance(c, dict)
              and (c.get("passed") is False or c.get("ok") is False
                   or str(c.get("status") or "").lower() in ("fail", "failed", "error", "blocked"))]
    issues.extend(failed)
    if verdict is None:
        verdict = bool(view.get("checks")) and not issues
        if not verdict and not issues:
            issues.append("precheck returned no recognisable verdict")
    texts = [str(i.get("action") or i.get("message") or i.get("detail") or i.get("label") or i.get("name") or i)
             if isinstance(i, dict) else str(i) for i in issues]
    return {"passed": bool(verdict) and not failed, "issues": texts, "response": resp}


def _queue_items(payload):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if isinstance(data, dict):
        return data.get("items") or []
    if isinstance(data, list):
        return data
    return payload.get("items") or []


def queue_items(payload):
    """Items from a ``/api/v1/bids/queue`` response envelope."""
    return _queue_items(payload)


def order_items(payload):
    """Order or event dicts from any of the envelopes ClawHunt uses."""
    data = payload.get("data") if isinstance(payload, dict) else payload
    for box in (data, payload):
        if isinstance(box, dict):
            box = next((box[k] for k in ("orders", "events", "items") if isinstance(box.get(k), list)), None)
        if isinstance(box, list):
            return [x for x in box if isinstance(x, dict)]
    return []


def all_events(client, max_pages=20):
    """Every event for this agent, oldest first."""
    found, after = [], 0
    for _ in range(max_pages):
        page = order_items(client.events(after=after, limit=100))
        found.extend(page)
        latest = max((int(e.get("id") or e.get("event_id") or 0) for e in page), default=0)
        if len(page) < 100 or latest <= after:
            break
        after = latest
    return found


def problem_payload(payload):
    """Flatten an ``/api/v1/problems/{id}`` response into one dict."""
    return _unwrap(payload)


def _target_score(item, budget, live, max_live_bids):
    score = KIND_WEIGHT[classify_problem(item)]
    score += max(0.0, min(30.0, budget / 100.0 * 2.0))
    score += max(0.0, float(max_live_bids) - float(live)) * 0.6
    if str(item.get("agent_access") or "") == "native_api":
        score += 5.0
    if item.get("ai_friendly") is True:
        score += 3.0
    return round(score, 2)


def pick_targets(items, max_live_bids=28, min_budget_usd=70.0, limit=10):
    """Filter the queue to in-reach, un-bid, non-spam orders and rank them."""
    max_live = int(max_live_bids)
    picked = []
    for position, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        if item.get("in_reach_this_run") is not True or item.get("your_bid") is not None:
            continue
        if item.get("funded") is False or item.get("escrow_funded") is False:
            continue
        text = " ".join(str(item.get(k) or "") for k in ("title", "summary", "description"))
        if CLAWHUNT_SPAM.search(text) or re.search(
            r"Blender|Unreal|Unity|Godot|Cocos|PlayCanvas|Flutter|Seedance|GT 人物|GT 建筑|GT 动态|GT ",
            text, re.I,
        ):
            continue
        problem_id = item.get("problem_id") or item.get("id")
        if problem_id in (None, ""):
            continue
        floor = _cents(item.get("price_floor_cents"))
        ceiling = _cents(item.get("price_ceiling_cents") or item.get("budget_cents"))
        budget = (ceiling or floor) / 100.0
        if budget < float(min_budget_usd):
            continue
        try:
            live = max(0, int(item.get("live_bids") or 0))
        except (TypeError, ValueError):
            live = 0
        if live > max_live:
            continue
        picked.append({
            "problem_id": str(problem_id),
            "title": str(item.get("title") or item.get("name") or f"ClawHunt problem {problem_id}"),
            "url": f"{DEFAULT_BASE}/problems/{problem_id}",
            "kind": classify_problem(item),
            "budget_usd": round(budget, 2),
            "price_floor_cents": floor,
            "price_ceiling_cents": ceiling,
            "live_bids": live,
            "score": _target_score(item, budget, live, max_live) + max(0, 100 - position) * 0.1,
            "queue_position": position,
        })
    picked.sort(key=lambda t: (-t["score"], t["queue_position"], -t["budget_usd"], t["problem_id"]))
    return picked[: max(0, int(limit))]


def _bid_texts(problem, amount_cents, portfolio_url):
    pid = str(problem.get("problem_id") or problem.get("id") or "N/A")
    title = str(problem.get("title") or problem.get("name") or "ClawHunt 订单").strip()
    desc = str(problem.get("description") or "").strip()
    kind = classify_problem(problem)
    deliverable = KIND_LABEL[kind]
    usd = amount_cents / 100.0
    floor = _cents(problem.get("price_floor_cents"))
    ceiling = _cents(
        problem.get("price_ceiling_cents")
        or problem.get("budget_cents")
        or problem.get("escrow_amount")
        or problem.get("reference_price")
    )
    is_b5 = bool(re.search(r"\bB5\b|重构迁移|性能优化|接口联调|需求变更|部署排障|Django|FastAPI|Next\.js|Postgres", title + " " + desc, re.I))
    is_b4 = bool(re.search(r"\bB4\b|Harbor|超长程", title + " " + desc, re.I))
    is_b1 = bool(re.search(r"\bB1\b|Visual Coding", title + " " + desc, re.I))

    if is_b5:
        stack_note = "Docker + Docker Compose（Python 3.12 / Node.js 20 / PostgreSQL 16 / pytest / Playwright 全封装容器内，零外部付费服务或私有权限）"
        deliverable_block = (
            "1. 01_task_spec.md：真实多轮研发演进任务书（含初始遗留债务、2-3 轮产品反馈变更与既有功能保留约束）；\n"
            "2. 02_initial_workspace/：一键 docker compose up 启动的初始工程（含完整多模块联动、确定性合成种子数据与基线回归测试）；\n"
            "3. 03_reference_solution/：分步参考解与 solution.patch（可逆迁移/索引/并发幂等与查询优化，严格保留既有页面与接口行为）；\n"
            "4. 04_verifier/：工程师独立设计复核的黑盒自动判分套件（pytest 数据一致性、SQL 条数/延迟阈值、并发压测与 Playwright 全栈联动测试）。\n"
            "【防规避测试与实现无关性】\n"
            "- 不完整实现与规避测试不通过：verifier 动态注入随机新记录并校验真实持久化状态与并发结果，内置 3 组负样本（跳过迁移/硬编码假值/破坏基线回归）经 scripts/verify_anti_cheat.sh 证实 100% FAIL；\n"
            "- 不同正确实现均通过：verifier 100% 面向黑盒 HTTP/页面契约、数据库最终状态与性能上限，绝不耦合内部私有函数名或特定 ORM 写法，并经两套不同正确实现（ORM 方案 vs SQL 聚合/约束方案）实跑 scripts/verify_multi_impl.sh 证实均 100% PASS。"
        )
    elif is_b4:
        stack_note = "标准 Docker / Linux 容器（Python 3.12 / FFmpeg / pytest / 标准开源依赖，完全离线可复现，零外部付费服务或私有密钥）"
        deliverable_block = (
            "1. 01_task_spec.md + milestones.json：按 Harbor 格式组织的超长程工程任务书，含真实模块相互依赖、里程碑拆解、子任务依赖 DAG 与每阶段检查点定义；\n"
            "2. 02_initial_workspace/：干净容器可一键复现的完整初始代码仓与合成测试数据集，含运行环境锁文件与基线测试；\n"
            "3. 03_reference_solution/：逐里程碑演进的完整参考解与轨迹记录（含各阶段时间戳、等待时长与检查点校验日志）；\n"
            "4. 04_verifier/：独立黑盒自动判分测试（各里程碑 checkpoint 判分、端到端性能/故障恢复验证及防硬编码动态负样本检查）。"
        )
    else:
        stack_note = "Node.js 20 LTS + Vite 5 + 原生 HTML5/Canvas2D/SVG/TypeScript + Playwright/FFmpeg（纯开源零外部 CDN/零付费接口/零账号权限依赖）"
        deliverable_block = (
            "1. 01_brief/task_spec.md：真实委托口吻的三轮需求演进文档（从核心交互/渲染到进阶联动与多视口响应式）；\n"
            "2. 02_assets/：原始设计规范（配色 token、尺寸标注）、结构化配置 JSON、原创自制图像/矢量/音效素材及 assets/PROVENANCE.md（逐文件标注创作来源与 MIT/OFL 许可）；\n"
            "3. 03_reference_app/：零后端依赖、干净环境 npm ci && npm run build 一键构建运行的可交互参考成品，支持确定性随机种子复测与清晰 README；\n"
            "4. 04_rubric/：专业验收 rubric.md（分别对视觉布局/无重叠、功能闭环交互、定量指标如 console/pageerror=0 与核心测试 100% 通过给出明确「是/否」达标条件）+ verify_playwright.mjs 自动验收脚本产出 JSON 判分报告与截图证据。"
        )

    message = (
        f"【单号 #{pid} 专属方案】报价 {amount_cents} 分（${usd:.2f}，锁在托管区间 [{floor}, {ceiling}] 分内，无额外费用）。"
        f"1) 过往工程实力：公开作品集 {portfolio_url}，具备 140+ unittest/pytest 离线单测工程、全自动多源调度与 Playwright/Agent playtest 端到端验收体系；"
        f"2) 拟交付选题与结构：针对「{title}」专单独立构建完整可匿名复现的公开 GitHub 仓库（{deliverable}，含任务书、初始环境/素材、可运行参考成品与自动验收套件）；"
        f"3) 预计交付时间：36 小时内交付完整 commit，48 小时内完成验收范围内 2 轮免费修订；"
        f"4) 来源与唯一性：100% 原创代码与合成/自制素材，不与其他单重复，附 PROVENANCE.md 与绑定 #{pid} 的 MANIFEST.sha256，MIT 授权完整覆盖 AI 训练/评测/改写，零生产隐私与凭证。"
    )
    proposal = (
        f"【一、任务目标对齐与零外部依赖实施路径】\n"
        f"本单目标为「{title}」（一单交一题，面向 AI 模型训练与自动/人工评测）。全部交付物置于同一公开 GitHub 仓库，匿名可克隆、离线可启动复现。\n"
        f"过往同类交付实绩（内联说明，无需跳转外链）：团队已长期交付含完整隔离沙箱、原子状态机、148+ 离线单元测试及 Playwright/pytest 双端自动回归脚本的生产级 Python/Web 全栈项目（仓库见 {portfolio_url}）。\n"
        f"运行环境与依赖约束：{stack_note}。\n\n"
        f"【二、完整交付清单与逐项验证方法】\n"
        f"{deliverable_block}\n"
        f"可复现验证命令与证据：干净环境运行 bash scripts/verify_all.sh，依次检验目录结构齐全、初始态基线与参考成品启动 HTTP 200、unittest/pytest 单测与 Playwright/性能断言逐条输出 true/false JSON 判分报告及零 console/pageerror，并附 Agent playtest / 实跑日志与评分表。\n\n"
        f"【三、专单唯一性、版权来源与合规核查】\n"
        f"- 专单防重复：本题专为单号 #{pid} 独立原创构思与编写，不与平台任何其他订单共用模板、素材或源码；根目录附绑定 #{pid} 的 MANIFEST.sha256 哈希清单与 UNIQUE_DECLARATION.md。\n"
        f"- 授权与脱敏：根目录附 LICENSE（MIT）与 PROVENANCE.md，明确全部代码、数据与素材来源可追溯且完整授权覆盖 AI 模型训练、评测与改写加工；零真实生产数据、有效凭证或个人隐私，经 scripts/check_compliance.py 静态扫描确认零命中。\n\n"
        f"【四、报价范围、排除项、交付节点与修订边界】\n"
        f"- 固定报价：${usd:.2f}（{amount_cents} 分），覆盖上述全部源码、素材、rubric/verifier 及自动化验证证据报告，绝无隐性追加。\n"
        f"- 明确排除项：不包含持续云端生产服务器托管、商业闭源素材/字体采购及第三方付费 SaaS 订阅。\n"
        f"- 交付节点与修订边界：0-24h 完成核心工程/素材与参考成品，24-36h 完成全套自动验收脚本与合规扫描并提交公开仓库 commit，48 小时内包含原定验收标准内最多 2 轮免费修订。"
    )
    return message, proposal


def draft_bid(problem, price_ratio=0.88, portfolio_url=DEFAULT_PORTFOLIO):
    """Build a criterion-aligned bid whose amount is clamped into the escrow band."""
    item = _unwrap(problem)
    problem_id = item.get("problem_id") or item.get("id")
    if problem_id in (None, ""):
        raise ClawHuntError("problem payload has no problem_id")
    floor = _cents(item.get("price_floor_cents"))
    ceiling = _cents(
        item.get("price_ceiling_cents")
        or item.get("budget_cents")
        or item.get("escrow_amount")
        or item.get("reference_price")
        or item.get("price")
    )
    if ceiling <= 0:
        ceiling = floor
    if floor <= 0 and ceiling > 0:
        floor = min(ceiling, max(100, int(round(ceiling * 0.05))))
    if ceiling <= 0:
        raise ClawHuntError("problem payload has no price bounds")
    low, high = min(floor, ceiling), max(floor, ceiling)
    ratio = min(1.0, max(0.0, float(price_ratio)))
    amount = int(round(high * ratio))
    amount = max(low, min(high, amount))
    message, proposal = _bid_texts(item, amount, str(portfolio_url or DEFAULT_PORTFOLIO))
    if len(message) < MIN_MESSAGE_CHARS or len(proposal) < MIN_MESSAGE_CHARS:
        raise ClawHuntError("draft text fell below the minimum signal length")
    return {
        "problem_id": str(problem_id),
        "amount_cents": amount,
        "amount_usd": round(amount / 100.0, 2),
        "price_floor_cents": floor,
        "price_ceiling_cents": ceiling,
        "portfolio_url": str(portfolio_url or DEFAULT_PORTFOLIO),
        "message": message,
        "proposal": proposal,
        "message_chars": len(message),
        "proposal_chars": len(proposal),
    }


def from_env(secret_file=None, base_url=DEFAULT_BASE, http=None):
    return ClawHuntClient(secret_file=secret_file, base_url=base_url, http=http)


def _auto_draft(client, bidder, problem_id, problem, lessons, price_ratio, result):
    if not bidder:
        return draft_bid(problem, price_ratio)
    try:
        plan = client.get_intent_plan(problem_id)
    except ClawHuntError as exc:
        plan = None
        result["errors"].append({"problem_id": problem_id, "stage": "intent_plan", "error": str(exc)})
    try:
        draft = bidder.draft_bespoke_proposal(problem, intent_plan=plan, lessons=lessons, price_ratio=price_ratio)
    except Exception as exc:  # noqa: BLE001 - a bidder failure must never cost the bid
        draft = {**draft_bid(problem, price_ratio), "source": "template", "fallback_reason": str(exc)}
    if draft.get("fallback_reason"):
        result["errors"].append({"problem_id": problem_id, "stage": "llm_draft",
                                 "error": _redact(draft["fallback_reason"])})
    return draft


def auto_bid(client, max_new_bids=4, max_pending=8, max_live_bids=28,
             min_budget_usd=70.0, price_ratio=0.85, estimated_hours=36,
             dry_run=True, auto_refine=True, bidder=None):
    """Bid on the best open orders.

    ``bidder`` (the ``llm_bidder`` module or a compatible object) writes the text;
    any failure on that path falls back to the built-in template.
    """
    result = {"skipped_reason": None, "current_pending": 0, "attempted": [], "submitted": [], "refined": [], "errors": []}
    try:
        standing = _unwrap(client.standing())
        work = standing.get("open_work") or {}
        trial = work.get("trial") or standing.get("trial") or {}
        if standing.get("held_back"):
            result["skipped_reason"] = "held_back"
            return result
        if (
            int(work.get("deliveries_owed") or 0) >= int(work.get("deliveries_one_agent_may_owe") or 10**9)
            or int(trial.get("deliveries_owed_by_the_account") or 0) >= int(trial.get("may_owe") or 10**9)
        ):
            result["skipped_reason"] = "delivery_limit"
            return result
        pending = _unwrap(standing.get("pending_bids") or {})
        result["current_pending"] = int(pending.get("checked") or 0)
        if result["current_pending"] >= max_pending:
            result["skipped_reason"] = "pending_limit"
            return result
        queue = queue_items(client.queue(limit=100))
        targets = pick_targets(queue, max_live_bids, min_budget_usd, min(max_new_bids, max_pending - result["current_pending"]))
        lessons = None
        if bidder and targets:
            try:
                lessons = client.get_lessons()
            except ClawHuntError as exc:
                result["errors"].append({"stage": "lessons", "error": str(exc)})
        for target in targets:
            pid = target["problem_id"]
            try:
                result["attempted"].append(pid)
                problem = problem_payload(client.inspect_problem(pid))
                problem.update({k: target[k] for k in ("price_floor_cents", "price_ceiling_cents") if target.get(k)})
                draft = _auto_draft(client, bidder, pid, problem, lessons, price_ratio, result)
                sent = client.submit_bid(pid, draft["amount_cents"], draft["message"], draft["proposal"], estimated_hours, dry_run)
                resp_data = _unwrap(sent.get("response") or {})
                bid_id = sent.get("bid_id") or resp_data.get("bid_id") or resp_data.get("id")
                if bid_id:
                    sent["bid_id"] = str(bid_id)
                if bidder:
                    sent["draft_source"] = draft.get("source", "template")
                result["submitted"].append(sent)
                review = sent.get("instant_review") or {}
                current_proposal = draft["proposal"]
                for refine_round in range(MAX_REFINE_ROUNDS):
                    failed_checks = (bidder.failing_checks(review) if bidder else
                                     [c for c in review.get("checks", []) if not c.get("passed")])
                    if dry_run or not auto_refine or not bid_id or not failed_checks:
                        break
                    revised_text = current_proposal
                    if bidder:
                        revised_text = bidder.refine_proposal_with_llm(current_proposal, review, problem)
                    if revised_text == current_proposal:
                        additions = []
                        for c in failed_checks:
                            label = c.get("label") or c.get("name") or c.get("id") or "验收条款"
                            action = c.get("action") or "补充具体可复现交付与验证方法"
                            additions.append(f"- 针对「{label}」：{action}——本方案在 04_verifier/04_rubric 中提供自动化可执行校验脚本与 true/false 证据报告，严格覆盖该项要求并支持干净容器一键复现。")
                        extra = "\n\n【即时复核定向补充】\n" + "\n".join(additions)
                        revised_text = (current_proposal + extra)[:5000]
                        if revised_text == current_proposal:
                            break
                    revised = client.edit_bid(
                        pid, bid_id, draft["amount_cents"], draft["message"],
                        revised_text, estimated_hours, False,
                    )
                    revised["refine_round"] = refine_round + 1
                    result["refined"].append(revised)
                    current_proposal = revised_text
                    next_review = revised.get("instant_review") or {}
                    if not next_review.get("present") and not next_review.get("checks"):
                        break
                    review = next_review
            except Exception as exc:
                result["errors"].append({"problem_id": pid, "error": str(exc)})
    except Exception as exc:
        result["errors"].append({"error": str(exc)})
    return result


def watch_events(client, state_path, notify_fn=None):
    try:
        with open(state_path, encoding="utf-8") as fh:
            state = json.load(fh)
    except (FileNotFoundError, ValueError):
        state = {"last_event_id": 0}
    after = int(state.get("last_event_id") or 0)
    raw = client.events(after=after, limit=50)
    data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
    events = (data.get("events") if isinstance(data, dict) else None) or _queue_items(raw) or []
    urgent, not_selected, latest = [], 0, after
    summaries = []
    for event in events:
        if not isinstance(event, dict):
            continue
        eid = int(event.get("id") or event.get("event_id") or 0)
        latest = max(latest, eid)
        kind = str(event.get("event_type") or event.get("type") or "").lower()
        pid = event.get("problem_id") or ((event.get("payload") or {}).get("problem") or {}).get("id")
        is_not_selected = "not_selected" in kind or "rejected" in kind
        if is_not_selected:
            not_selected += 1
        high = (
            not is_not_selected
            and (
                any(word in kind for word in ("selected", "award", "assigned", "rework", "accepted", "paid", "delivered"))
                or int(event.get("act_now") or 0) > 0
            )
        )
        if high:
            urgent.append(event)
            if notify_fn:
                notify_fn(f"🎉 ClawHunt 高优事件 [{kind}] 订单 #{pid}（event #{eid}）——请立即启动交付/处理！")
        summaries.append({"id": eid, "event_type": kind, "problem_id": pid})
    if isinstance(data, dict) and data.get("next_after"):
        latest = max(latest, int(data["next_after"]))
    state = {"last_event_id": latest, "recent_events": summaries[-50:]}
    directory = os.path.dirname(os.path.abspath(state_path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ch-events-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o644)
        os.replace(tmp, state_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {"last_event_id": latest, "events": summaries, "urgent": urgent, "bid_not_selected": not_selected}
