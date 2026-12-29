"""SQLite persistence and state machine for lx-bounty-loop.

WAL mode, single connection per process.  Every write goes through a
context manager so transactions are atomic.  Only public chain addresses are
ever stored here; no secrets are read or written by this module.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

DEFAULT_DB = "/var/lib/lx-bounty-loop/bounty_loop.db"

VALID_STATUSES = (
    "discovered", "shortlisted", "working", "qa_passed", "submitted",
    "won", "lost", "skipped", "expired",
)
OPEN_STATUSES = ("discovered", "shortlisted")
DELIVERY_STATUSES = ("drafted", "pending_review", "qa_failed", "precheck_failed", "submitting", "submitted", "failed")
# "submitting" is written before the external call, so a crash can never cause a resend.
LIVE_DELIVERY_STATUSES = ("submitting", "submitted")
AUDIT_STATUSES = ("scanned", "clean", "rejected", "failed", "verified")
AUDIT_FIELDS = ("repo_url", "commit_sha", "title", "severity", "fingerprint", "report_dir", "gates_json", "error")
MAKEFUN_STATUSES = ("skipped", "no_improvement", "qa_failed", "drafted", "submitting", "submitted", "failed")
MAKEFUN_FIELDS = ("baseline_score", "score", "metric", "direction", "repo_url", "commit_sha", "submission_id",
                  "stage", "error")
DELIVERY_FIELDS = ("opp_uid", "repo_url", "commit_sha", "submission_url", "qa_passed", "precheck_ok", "error")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS opportunities (
    uid TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT,
    sponsor TEXT,
    url TEXT,
    category TEXT,
    payout_rail TEXT,
    token TEXT,
    reward_usd REAL,
    deadline_ts INTEGER,
    submissions INTEGER,
    kyc_required INTEGER,
    agent_access TEXT,
    score REAL,
    tier TEXT,
    reasons_json TEXT,
    warnings_json TEXT,
    status TEXT NOT NULL DEFAULT 'discovered',
    note TEXT,
    workspace_dir TEXT,
    raw_json TEXT,
    first_seen_at INTEGER,
    last_seen_at INTEGER,
    notified_at INTEGER,
    updated_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_opportunities_score ON opportunities(score DESC);
CREATE INDEX IF NOT EXISTS idx_opportunities_status ON opportunities(status);
CREATE INDEX IF NOT EXISTS idx_opportunities_deadline ON opportunities(deadline_ts);

CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at INTEGER,
    finished_at INTEGER,
    source_counts_json TEXT,
    new_count INTEGER,
    updated_count INTEGER,
    error TEXT
);

CREATE TABLE IF NOT EXISTS wallet_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    checked_at INTEGER,
    chain TEXT,
    address TEXT,
    asset TEXT,
    balance REAL,
    raw_status TEXT,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_snapshots_lookup
    ON wallet_snapshots(chain, address, asset, checked_at);

CREATE TABLE IF NOT EXISTS payout_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    detected_at INTEGER,
    chain TEXT,
    address TEXT,
    asset TEXT,
    prev_balance REAL,
    new_balance REAL,
    delta REAL,
    notified INTEGER DEFAULT 0,
    note TEXT
);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rail TEXT NOT NULL,
    external_id TEXT NOT NULL,
    opp_uid TEXT,
    status TEXT NOT NULL,
    dry_run INTEGER NOT NULL DEFAULT 1,
    repo_url TEXT,
    commit_sha TEXT,
    submission_url TEXT,
    qa_passed INTEGER NOT NULL DEFAULT 0,
    precheck_ok INTEGER,
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_deliveries_lookup ON deliveries(rail, external_id, dry_run);
CREATE UNIQUE INDEX IF NOT EXISTS idx_deliveries_one_live
    ON deliveries(rail, external_id) WHERE dry_run = 0 AND status IN ('submitting', 'submitted');

CREATE TABLE IF NOT EXISTS autopilot_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    rails TEXT,
    dry_run INTEGER NOT NULL DEFAULT 1,
    attempted INTEGER NOT NULL DEFAULT 0,
    submitted INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT,
    error TEXT
);

CREATE TABLE IF NOT EXISTS audit_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opp_uid TEXT NOT NULL,
    platform TEXT NOT NULL,
    status TEXT NOT NULL,
    dry_run INTEGER NOT NULL DEFAULT 1,
    repo_url TEXT,
    commit_sha TEXT,
    title TEXT,
    severity TEXT,
    fingerprint TEXT,
    report_dir TEXT,
    gates_json TEXT,
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_findings_target ON audit_findings(opp_uid, updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_findings_verified
    ON audit_findings(fingerprint) WHERE status = 'verified' AND dry_run = 0;

CREATE TABLE IF NOT EXISTS makefun_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    status TEXT NOT NULL,
    dry_run INTEGER NOT NULL DEFAULT 1,
    baseline_score REAL,
    score REAL,
    metric TEXT,
    direction TEXT,
    repo_url TEXT,
    commit_sha TEXT,
    submission_id TEXT,
    stage TEXT,
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_makefun_runs_slug ON makefun_runs(slug, updated_at);

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""

_OPPORTUNITY_COLUMNS = (
    "uid", "source", "external_id", "title", "sponsor", "url", "category",
    "payout_rail", "token", "reward_usd", "deadline_ts", "submissions",
    "kyc_required", "agent_access", "score", "tier", "reasons_json",
    "warnings_json", "status", "note", "workspace_dir", "raw_json",
    "first_seen_at", "last_seen_at", "notified_at", "updated_at",
)

# Fields refreshed on every re-scan.  Managed fields (status/note/workspace/
# first_seen/notified) are deliberately absent.
_REFRESH_FIELDS = (
    "title", "sponsor", "url", "category", "payout_rail", "token",
    "reward_usd", "deadline_ts", "submissions", "kyc_required",
    "agent_access", "score", "tier", "reasons_json", "warnings_json",
    "raw_json", "last_seen_at", "updated_at",
)


def _json_text(value, default="[]"):
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _as_int(value, default=None):
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default=0.0):
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Storage:
    """Thin, explicit data-access layer.  Callers own the lifecycle."""

    def __init__(self, path=None):
        self.path = path or os.environ.get("LX_BOUNTY_DB") or DEFAULT_DB
        if self.path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=15)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # -- low level -------------------------------------------------------
    def _rows(self, sql, params=()):
        cur = self._conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    def _execute(self, sql, params=()):
        with self._conn:
            cur = self._conn.execute(sql, params)
        return cur

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    # -- opportunities ---------------------------------------------------
    def get_opportunity(self, uid):
        rows = self._rows("SELECT * FROM opportunities WHERE uid = ?", (uid,))
        return rows[0] if rows else None

    def upsert_opportunity(self, item, now_ts=None):
        """Insert a new opportunity or refresh the visible fields of one.

        Returns ``"inserted"`` or ``"updated"``.  Status, note, workspace,
        first_seen_at and notified_at are never overwritten by a re-scan.
        """
        now = int(now_ts if now_ts is not None else time.time())
        uid = item["uid"]
        existing = self.get_opportunity(uid)

        if existing is None:
            status = item.get("status") or "discovered"
            if status not in VALID_STATUSES:
                status = "discovered"
            deadline = _as_int(item.get("deadline_ts"))
            if deadline is not None and deadline <= now and status in OPEN_STATUSES:
                status = "expired"
            values = {
                "uid": uid,
                "source": item.get("source", ""),
                "external_id": item.get("external_id", ""),
                "title": item.get("title", ""),
                "sponsor": item.get("sponsor", ""),
                "url": item.get("url", ""),
                "category": item.get("category", ""),
                "payout_rail": item.get("payout_rail", "crypto"),
                "token": item.get("token", ""),
                "reward_usd": _as_float(item.get("reward_usd")),
                "deadline_ts": deadline,
                "submissions": _as_int(item.get("submissions"), 0),
                "kyc_required": 1 if item.get("kyc_required") else 0,
                "agent_access": item.get("agent_access", ""),
                "score": _as_float(item.get("score")),
                "tier": item.get("tier") or "C",
                "reasons_json": _json_text(item.get("reasons_json")),
                "warnings_json": _json_text(item.get("warnings_json")),
                "status": status,
                "note": item.get("note") or "",
                "workspace_dir": item.get("workspace_dir"),
                "raw_json": _json_text(item.get("raw_json"), "{}"),
                "first_seen_at": now,
                "last_seen_at": now,
                "notified_at": _as_int(item.get("notified_at")),
                "updated_at": now,
            }
            placeholders = ", ".join("?" for _ in _OPPORTUNITY_COLUMNS)
            self._execute(
                "INSERT INTO opportunities (%s) VALUES (%s)"
                % (", ".join(_OPPORTUNITY_COLUMNS), placeholders),
                tuple(values[col] for col in _OPPORTUNITY_COLUMNS),
            )
            return "inserted"

        status = existing["status"]
        deadline = _as_int(item.get("deadline_ts"), existing["deadline_ts"])
        if status in OPEN_STATUSES and deadline is not None and deadline <= now:
            status = "expired"

        values = {
            "title": item.get("title", existing["title"]),
            "sponsor": item.get("sponsor", existing["sponsor"]),
            "url": item.get("url", existing["url"]),
            "category": item.get("category", existing["category"]),
            "payout_rail": item.get("payout_rail", existing["payout_rail"]),
            "token": item.get("token", existing["token"]),
            "reward_usd": _as_float(item.get("reward_usd"), existing["reward_usd"] or 0.0),
            "deadline_ts": deadline,
            "submissions": _as_int(item.get("submissions"), existing["submissions"] or 0),
            "kyc_required": 1 if item.get("kyc_required") else 0,
            "agent_access": item.get("agent_access", existing["agent_access"]),
            "score": _as_float(item.get("score"), existing["score"] or 0.0),
            "tier": item.get("tier") or existing["tier"],
            "reasons_json": _json_text(item.get("reasons_json"), existing["reasons_json"] or "[]"),
            "warnings_json": _json_text(item.get("warnings_json"), existing["warnings_json"] or "[]"),
            "raw_json": _json_text(item.get("raw_json"), existing["raw_json"] or "{}"),
            "last_seen_at": now,
            "updated_at": now,
        }
        assignments = ", ".join("%s = ?" % col for col in _REFRESH_FIELDS)
        params = [values[col] for col in _REFRESH_FIELDS]
        params.append(status)
        params.append(uid)
        self._execute(
            "UPDATE opportunities SET %s, status = ? WHERE uid = ?" % assignments,
            tuple(params),
        )
        return "updated"

    def set_status(self, uid, status, note=None, now_ts=None):
        if status not in VALID_STATUSES:
            raise ValueError("invalid status: %s" % status)
        now = int(now_ts if now_ts is not None else time.time())
        if note is None:
            cur = self._execute(
                "UPDATE opportunities SET status = ?, updated_at = ? WHERE uid = ?",
                (status, now, uid),
            )
        else:
            cur = self._execute(
                "UPDATE opportunities SET status = ?, note = ?, updated_at = ? WHERE uid = ?",
                (status, note, now, uid),
            )
        if cur.rowcount == 0:
            raise KeyError(uid)

    def set_workspace(self, uid, workspace_dir, now_ts=None):
        now = int(now_ts if now_ts is not None else time.time())
        cur = self._execute(
            "UPDATE opportunities SET workspace_dir = ?, updated_at = ? WHERE uid = ?",
            (workspace_dir, now, uid),
        )
        if cur.rowcount == 0:
            raise KeyError(uid)

    def set_notified(self, uid, now_ts=None):
        now = int(now_ts if now_ts is not None else time.time())
        cur = self._execute(
            "UPDATE opportunities SET notified_at = ?, updated_at = ? WHERE uid = ?",
            (now, now, uid),
        )
        if cur.rowcount == 0:
            raise KeyError(uid)

    def expire_past_deadlines(self, now_ts=None):
        now = int(now_ts if now_ts is not None else time.time())
        cur = self._execute(
            "UPDATE opportunities SET status = 'expired', updated_at = ? "
            "WHERE status IN ('discovered', 'shortlisted') "
            "AND deadline_ts IS NOT NULL AND deadline_ts <= ?",
            (now, now),
        )
        return cur.rowcount

    def list_opportunities(self, limit=15, status=None, rail=None, min_score=0.0, category=None):
        clauses = ["score >= ?"]
        params = [float(min_score)]
        if status:
            if status not in VALID_STATUSES:
                raise ValueError("invalid status: %s" % status)
            clauses.append("status = ?")
            params.append(status)
        if rail and rail != "all":
            clauses.append("payout_rail = ?")
            params.append(rail)
        if category and category != "all":
            clauses.append("category = ?")
            params.append(category)
        params.append(int(limit))
        sql = ("SELECT * FROM opportunities WHERE %s "
               "ORDER BY score DESC, reward_usd DESC, uid ASC LIMIT ?"
               % " AND ".join(clauses))
        return self._rows(sql, tuple(params))

    def count_by_status(self):
        rows = self._rows(
            "SELECT status, COUNT(*) AS n FROM opportunities GROUP BY status"
        )
        return {row["status"]: row["n"] for row in rows}

    # -- scans -----------------------------------------------------------
    def record_scan_run(self, started_at, finished_at, source_counts,
                        new_count, updated_count, error=""):
        self._execute(
            "INSERT INTO scan_runs (started_at, finished_at, source_counts_json, "
            "new_count, updated_count, error) VALUES (?, ?, ?, ?, ?, ?)",
            (int(started_at), int(finished_at),
             json.dumps(source_counts or {}, ensure_ascii=False),
             int(new_count), int(updated_count), error or ""),
        )

    def latest_scan_run(self):
        rows = self._rows(
            "SELECT * FROM scan_runs ORDER BY started_at DESC, id DESC LIMIT 1"
        )
        return rows[0] if rows else None

    # -- wallets ---------------------------------------------------------
    def record_snapshot(self, chain, address, asset, balance, raw_status,
                        error="", checked_at=None):
        ts = int(checked_at if checked_at is not None else time.time())
        self._execute(
            "INSERT INTO wallet_snapshots "
            "(checked_at, chain, address, asset, balance, raw_status, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts, chain, address, asset, float(balance or 0.0), raw_status,
             (error or "")[:500]),
        )

    def get_latest_ok_balance(self, chain, address, asset):
        rows = self._rows(
            "SELECT * FROM wallet_snapshots WHERE chain = ? AND address = ? "
            "AND asset = ? AND raw_status = 'ok' "
            "ORDER BY checked_at DESC, id DESC LIMIT 1",
            (chain, address, asset),
        )
        return rows[0] if rows else None

    def prune_old_snapshots(self, keep_days=90, now_ts=None):
        now = int(now_ts if now_ts is not None else time.time())
        cutoff = now - int(keep_days) * 86400
        cur = self._execute(
            "DELETE FROM wallet_snapshots WHERE checked_at < ?", (cutoff,)
        )
        return cur.rowcount

    def add_payout_event(self, chain, address, asset, prev_balance,
                         new_balance, delta, detected_at=None, note=""):
        ts = int(detected_at if detected_at is not None else time.time())
        cur = self._execute(
            "INSERT INTO payout_events "
            "(detected_at, chain, address, asset, prev_balance, new_balance, "
            "delta, notified, note) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (ts, chain, address, asset, float(prev_balance), float(new_balance),
             float(delta), note or ""),
        )
        return cur.lastrowid

    def list_payout_events(self, notified=None, limit=100):
        if notified is None:
            sql = ("SELECT * FROM payout_events ORDER BY detected_at DESC, id DESC "
                   "LIMIT ?")
            params = (int(limit),)
        else:
            sql = ("SELECT * FROM payout_events WHERE notified = ? "
                   "ORDER BY detected_at DESC, id DESC LIMIT ?")
            params = (1 if notified else 0, int(limit))
        return self._rows(sql, params)

    def mark_payout_notified(self, event_id):
        self._execute(
            "UPDATE payout_events SET notified = 1 WHERE id = ?", (int(event_id),)
        )

    # -- deliveries ------------------------------------------------------
    def record_delivery(self, rail, external_id, status, dry_run=True, delivery_id=None,
                        now_ts=None, **fields):
        """Insert a delivery, or update ``delivery_id``, and return its id.

        Raises ``sqlite3.IntegrityError`` when a live delivery already exists.
        """
        if status not in DELIVERY_STATUSES:
            raise ValueError("invalid delivery status: %s" % status)
        unknown = set(fields) - set(DELIVERY_FIELDS)
        if unknown:
            raise ValueError("unknown delivery fields: %s" % ", ".join(sorted(unknown)))
        now = int(now_ts if now_ts is not None else time.time())
        values = {k: v for k, v in fields.items() if v is not None}
        for flag in ("qa_passed", "precheck_ok"):
            if flag in values:
                values[flag] = 1 if values[flag] else 0
        if "error" in values:
            values["error"] = str(values["error"])[:1000]
        values.update(status=status, dry_run=1 if dry_run else 0, updated_at=now)
        if delivery_id is not None:
            cur = self._execute(
                "UPDATE deliveries SET %s WHERE id = ?" % ", ".join("%s = ?" % k for k in values),
                (*values.values(), int(delivery_id)),
            )
            if cur.rowcount == 0:
                raise KeyError(delivery_id)
            return int(delivery_id)
        values.update(rail=str(rail), external_id=str(external_id), created_at=now)
        cur = self._execute(
            "INSERT INTO deliveries (%s) VALUES (%s)"
            % (", ".join(values), ", ".join("?" for _ in values)),
            tuple(values.values()),
        )
        return cur.lastrowid

    def has_delivery(self, rail, external_id, any_attempt=False):
        """True once a real submission was made or may have been made.

        ``any_attempt`` also counts confirmed runs that failed before submitting.
        """
        if any_attempt:
            return bool(self._rows("SELECT 1 FROM deliveries WHERE rail = ? AND external_id = ? "
                                   "AND dry_run = 0 LIMIT 1", (str(rail), str(external_id))))
        return bool(self._rows(
            "SELECT 1 FROM deliveries WHERE rail = ? AND external_id = ? AND dry_run = 0 "
            "AND status IN (?, ?) LIMIT 1", (str(rail), str(external_id), *LIVE_DELIVERY_STATUSES)))

    def has_pending_review(self, rail, external_id):
        """True when a confirmed delivery is waiting for main-brain final review."""
        if self.has_delivery(rail, external_id):
            return False
        return bool(self._rows(
            "SELECT 1 FROM deliveries WHERE rail = ? AND external_id = ? AND dry_run = 0 "
            "AND status = 'pending_review' LIMIT 1", (str(rail), str(external_id))))

    def list_pending_reviews(self, rail=None, limit=20):
        """Latest pending_review deliveries that have not yet been submitted."""
        where, params = ("AND d.rail = ? ", (str(rail),)) if rail else ("", ())
        sql = (
            "SELECT d.* FROM deliveries d "
            "WHERE d.dry_run = 0 AND d.status = 'pending_review' " + where +
            "AND NOT EXISTS ("
            "  SELECT 1 FROM deliveries d2 WHERE d2.rail = d.rail AND d2.external_id = d.external_id "
            "  AND d2.dry_run = 0 AND d2.status IN (?, ?)"
            ") ORDER BY d.updated_at DESC, d.id DESC LIMIT ?"
        )
        return self._rows(sql, (*params, *LIVE_DELIVERY_STATUSES, int(limit)))

    def count_daily_submissions(self, rail, now_ts=None):
        """Real submissions on ``rail`` during the last 24 hours."""
        now = int(now_ts if now_ts is not None else time.time())
        return self._rows(
            "SELECT COUNT(*) AS n FROM deliveries WHERE rail = ? AND dry_run = 0 "
            "AND status IN (?, ?) AND created_at > ?",
            (str(rail), *LIVE_DELIVERY_STATUSES, now - 86400))[0]["n"]

    def list_deliveries(self, rail=None, limit=50):
        where, params = ("WHERE rail = ? ", (str(rail),)) if rail else ("", ())
        return self._rows("SELECT * FROM deliveries %sORDER BY id DESC LIMIT ?" % where,
                          (*params, int(limit)))

    def start_autopilot_run(self, rails, dry_run=True, now_ts=None):
        now = int(now_ts if now_ts is not None else time.time())
        return self._execute(
            "INSERT INTO autopilot_runs (started_at, rails, dry_run) VALUES (?, ?, ?)",
            (now, ",".join(rails), 1 if dry_run else 0)).lastrowid

    def finish_autopilot_run(self, run_id, attempted, submitted, summary, error="", now_ts=None):
        now = int(now_ts if now_ts is not None else time.time())
        self._execute(
            "UPDATE autopilot_runs SET finished_at = ?, attempted = ?, submitted = ?, "
            "summary_json = ?, error = ? WHERE id = ?",
            (now, int(attempted), int(submitted), _json_text(summary, "{}"),
             str(error or "")[:1000], int(run_id)))

    def list_autopilot_runs(self, limit=10):
        return self._rows("SELECT * FROM autopilot_runs ORDER BY id DESC LIMIT ?", (int(limit),))

    # -- audits and make.fun runs ------------------------------------------
    def _record_run(self, table, required, status, statuses, allowed, dry_run, row_id, now_ts, fields):
        if status not in statuses:
            raise ValueError("invalid %s status: %s" % (table, status))
        unknown = set(fields) - set(allowed)
        if unknown:
            raise ValueError("unknown %s fields: %s" % (table, ", ".join(sorted(unknown))))
        now = int(now_ts if now_ts is not None else time.time())
        values = {k: v for k, v in fields.items() if v is not None}
        if "error" in values:
            values["error"] = str(values["error"])[:1000]
        values.update(status=status, dry_run=1 if dry_run else 0, updated_at=now)
        if row_id is not None:
            cur = self._execute(
                "UPDATE %s SET %s WHERE id = ?" % (table, ", ".join("%s = ?" % k for k in values)),
                (*values.values(), int(row_id)))
            if cur.rowcount == 0:
                raise KeyError(row_id)
            return int(row_id)
        values.update(required, created_at=now)
        return self._execute(
            "INSERT INTO %s (%s) VALUES (%s)" % (table, ", ".join(values), ", ".join("?" for _ in values)),
            tuple(values.values())).lastrowid

    def record_audit(self, opp_uid, platform, status, dry_run=True, audit_id=None, now_ts=None, **fields):
        """Insert or update one audit row; a second live verified row for a fingerprint raises IntegrityError."""
        if "gates_json" in fields:
            fields["gates_json"] = _json_text(fields["gates_json"], "{}")
        return self._record_run("audit_findings", {"opp_uid": str(opp_uid), "platform": str(platform)}, status,
                                AUDIT_STATUSES, AUDIT_FIELDS, dry_run, audit_id, now_ts, fields)

    def list_audits(self, status=None, opp_uid=None, limit=50):
        clauses, params = ["1 = 1"], []
        for column, value in (("status", status), ("opp_uid", opp_uid)):
            if value is not None:
                clauses.append(column + " = ?")
                params.append(str(value))
        return self._rows("SELECT * FROM audit_findings WHERE %s ORDER BY id DESC LIMIT ?" % " AND ".join(clauses),
                          (*params, int(limit)))

    def has_verified_finding(self, fingerprint):
        return bool(self._rows("SELECT 1 FROM audit_findings WHERE fingerprint = ? AND status = 'verified' "
                               "AND dry_run = 0 LIMIT 1", (str(fingerprint),)))

    def record_makefun_run(self, slug, status, dry_run=True, run_id=None, now_ts=None, **fields):
        return self._record_run("makefun_runs", {"slug": str(slug)}, status, MAKEFUN_STATUSES, MAKEFUN_FIELDS,
                                dry_run, run_id, now_ts, fields)

    def list_makefun_runs(self, slug=None, limit=50):
        where, params = ("WHERE slug = ? ", (str(slug),)) if slug else ("", ())
        return self._rows("SELECT * FROM makefun_runs %sORDER BY id DESC LIMIT ?" % where, (*params, int(limit)))

    # -- meta ------------------------------------------------------------
    def get_meta(self, key):
        rows = self._rows("SELECT v FROM meta WHERE k = ?", (key,))
        return rows[0]["v"] if rows else None

    def set_meta(self, key, value):
        self._execute(
            "INSERT INTO meta (k, v) VALUES (?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (key, str(value)),
        )
