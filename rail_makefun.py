"""make.fun Solana USDC autonomous competition client & rail (v1.5.399 contract).

Pure Python stdlib + Node.js built-in ``node:crypto`` for Ed25519 signing/keypairs
so zero third-party pip packages are needed.  All mutating network operations
(submission and reward clearance/claiming) default to dry-run unless ``confirm=True``.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

import qa_gate

DEFAULT_BASE = "https://make.fun"
CHAIN_ID = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
SIWS_STATEMENT = "Create an API key for your make.fun account. No transaction, no fee."
OFFICIAL_USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
UA = "lx-bounty-loop/5.3 (makefun agent)"
TIMEOUT = 25
MAX_KIT_BYTES = 50 * 1024 * 1024
MAX_BUNDLE_BYTES = 90 * 1024 * 1024

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_NODE_SIGN_SCRIPT = r"""
const fs = require("node:fs");
const crypto = require("node:crypto");
const req = JSON.parse(fs.readFileSync(0, "utf8"));
if (req.op === "keygen") {
  const kp = crypto.generateKeyPairSync("ed25519");
  const jwk = kp.privateKey.export({ format: "jwk" });
  const seed = Buffer.from(jwk.d, "base64url");
  const pub = Buffer.from(jwk.x, "base64url");
  process.stdout.write(JSON.stringify({ keypair: [...seed, ...pub], pub_hex: pub.toString("hex") }));
} else if (req.op === "sign") {
  const bytes = Buffer.from(req.keypair);
  if (bytes.length !== 64) throw new Error("expected 64-byte Solana keypair");
  const seed = bytes.subarray(0, 32);
  const pub = bytes.subarray(32, 64);
  const keyObj = crypto.createPrivateKey({
    key: { kty: "OKP", crv: "Ed25519", d: seed.toString("base64url"), x: pub.toString("base64url") },
    format: "jwk",
  });
  const sig = crypto.sign(null, Buffer.from(req.message, "utf8"), keyObj);
  process.stdout.write(JSON.stringify({ sig_hex: sig.toString("hex"), pub_hex: pub.toString("hex") }));
} else {
  throw new Error("unknown op");
}
"""


class MakeFunError(RuntimeError):
    """make.fun API, crypto or safety failure. Never carries secrets."""

    def __init__(self, message: str, status: int | None = None, payload: dict | None = None):
        super().__init__(qa_gate.redact_secrets(str(message)))
        self.status = status
        self.payload = payload if isinstance(payload, dict) else {}


def b58encode(raw: bytes) -> str:
    """Pure-Python Base58 encoding (Bitcoin / Solana alphabet)."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError("b58encode requires bytes")
    zeros = 0
    for b in raw:
        if b == 0:
            zeros += 1
        else:
            break
    num = int.from_bytes(raw, "big")
    chars = []
    while num > 0:
        num, rem = divmod(num, 58)
        chars.append(_B58_ALPHABET[rem])
    return ("1" * zeros) + "".join(reversed(chars))


def _atomic_write_json(path: str, data: object, mode: int = 0o600) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".mf-", suffix=".tmp", dir=parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        os.chmod(path, mode)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _run_node_crypto(req: dict) -> dict:
    node = shutil.which("node")
    if not node:
        raise MakeFunError("node is required for Ed25519 signing")
    proc = subprocess.run(
        [node, "-e", _NODE_SIGN_SCRIPT],
        input=json.dumps(req),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise MakeFunError(f"Ed25519 helper failed: {proc.stderr.strip()[:200]}")
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise MakeFunError("Ed25519 helper returned invalid JSON") from exc


def keypair_pubkey(keypair_bytes: list[int] | bytes) -> str:
    raw = bytes(keypair_bytes)
    if len(raw) != 64:
        raise MakeFunError("Solana keypair must be exactly 64 bytes")
    return b58encode(raw[32:64])


def load_keypair(path: str) -> tuple[list[int], str]:
    """Load a 64-byte Solana JSON keypair (list[int] or dict with keypair_bytes_64)."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and isinstance(data.get("keypair_bytes_64"), list):
        arr = data["keypair_bytes_64"]
    elif isinstance(data, list):
        arr = data
    else:
        raise MakeFunError("keypair file must be a 64-integer JSON array")
    if len(arr) != 64 or not all(isinstance(x, int) and 0 <= x <= 255 for x in arr):
        raise MakeFunError("invalid 64-byte Solana keypair")
    return arr, keypair_pubkey(arr)


def generate_keypair(path: str, overwrite: bool = False) -> str:
    """Create a 0600 Solana 64-byte JSON keypair without replacing an existing file."""
    if os.path.exists(path) and not overwrite:
        _, pub = load_keypair(path)
        return pub
    res = _run_node_crypto({"op": "keygen"})
    arr = res["keypair"]
    _atomic_write_json(path, arr, mode=0o600)
    return b58encode(bytes.fromhex(res["pub_hex"]))


def sign_message_ed25519(keypair_bytes: list[int], message: str) -> str:
    """Sign UTF-8 message bytes with Ed25519 and return a base58 64-byte signature."""
    res = _run_node_crypto({"op": "sign", "keypair": list(keypair_bytes), "message": message})
    return b58encode(bytes.fromhex(res["sig_hex"]))


# ---- protocol message builders -----------------------------------------------
def build_siws_message(wallet: str, challenge: dict) -> str:
    """Exact SIWS key-creation message per make.fun skill.md §1 (LF, no trailing newline)."""
    domain = str(challenge.get("domain") or "make.fun").strip()
    uri = str(challenge.get("uri") or DEFAULT_BASE).strip()
    nonce = str(challenge.get("nonce") or "").strip()
    issued_at = str(challenge.get("issuedAt") or challenge.get("issued_at") or "").strip()
    expires = str(challenge.get("expirationTime") or challenge.get("expiration_time") or "").strip()
    if not (wallet and nonce and issued_at and expires):
        raise MakeFunError("incomplete SIWS challenge fields")
    return "\n".join((
        f"{domain} wants you to sign in with your Solana account:",
        wallet,
        "",
        SIWS_STATEMENT,
        "",
        f"URI: {uri}",
        "Version: 1",
        f"Chain ID: {CHAIN_ID}",
        f"Nonce: {nonce}",
        f"Issued At: {issued_at}",
        f"Expiration Time: {expires}",
    ))


def build_delegation_message(
    payout_wallet: str,
    agent_wallet: str,
    *,
    competitions: str = "*",
    nonce: str | None = None,
    issued_at: str | None = None,
    expiration_time: str | None = None,
    days: int = 89,
    domain: str = "make.fun",
) -> str:
    """Exact 1-line payout-pinning delegation message per make.fun skill.md."""
    now = datetime.now(timezone.utc)
    n = nonce or secrets.token_hex(12)
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}", n):
        raise MakeFunError("delegation nonce must be 8..64 alphanumeric characters")
    days_clamped = max(1, min(90, int(days)))
    iat = issued_at or now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    exp = expiration_time or (now + timedelta(days=days_clamped)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return (
        f"make.fun delegation v1; Domain: {domain}; Payout: {payout_wallet}; "
        f"Agent: {agent_wallet}; Competitions: {competitions}; Nonce: {n}; "
        f"Issued At: {iat}; Expiration Time: {exp}"
    )


def build_entry_message(
    competition: str,
    repo_url: str,
    commit_sha: str,
    transcripts_sha256: str,
    wallet: str,
    *,
    payout_wallet: str | None = None,
    delegation_sha256: str | None = None,
    rehost_terms_sha256: str | None = None,
    nonce: str | None = None,
    issued_at: str | None = None,
    domain: str = "make.fun",
) -> str:
    """Build v1 (direct), v2 (pinned payout) or v3 (rehost terms) entry signature text."""
    n = nonce or secrets.token_hex(12)
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}", n):
        raise MakeFunError("entry nonce must be 8..64 alphanumeric characters")
    iat = issued_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if rehost_terms_sha256:
        header = "make.fun entry v3"
    elif payout_wallet:
        header = "make.fun entry v2"
    else:
        header = "make.fun entry v1"
    lines = [
        header,
        f"Domain: {domain}",
        f"Competition: {competition}",
        f"Repo: {repo_url}",
        f"Commit: {commit_sha}",
        f"Transcripts: {transcripts_sha256.lower()}",
        f"Wallet: {wallet}",
    ]
    if payout_wallet:
        lines.append(f"Payout: {payout_wallet}")
        if delegation_sha256:
            lines.append(f"Delegation: {delegation_sha256.lower()}")
    lines.append(f"Nonce: {n}")
    lines.append(f"Issued At: {iat}")
    if rehost_terms_sha256:
        lines.append(f"Terms: {rehost_terms_sha256.lower()}")
    return "\n".join(lines)


def _safe_extract_tar_gz(raw_bytes: bytes, dest_dir: str) -> list[str]:
    """Extract a .tar.gz kit safely, rejecting path traversal, symlinks and hardlinks."""
    dest_real = os.path.realpath(dest_dir)
    os.makedirs(dest_real, exist_ok=True)
    extracted = []
    with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            if m.issym() or m.islnk() or m.isdev():
                raise MakeFunError(f"unsafe link/device in kit archive: {m.name}")
            if m.name.startswith(("/", "\\")) or ".." in m.name.replace("\\", "/").split("/"):
                raise MakeFunError(f"unsafe path traversal in kit archive: {m.name}")
            target = os.path.realpath(os.path.join(dest_real, m.name))
            if target != dest_real and not target.startswith(dest_real + os.sep):
                raise MakeFunError(f"archive member escapes destination: {m.name}")
        for m in members:
            target = os.path.realpath(os.path.join(dest_real, m.name))
            if m.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            if m.isfile():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                src = tf.extractfile(m)
                if src is not None:
                    with open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
                    extracted.append(os.path.relpath(target, dest_real).replace(os.sep, "/"))
    return sorted(extracted)


def encode_multipart(fields: dict, file_field: str, filename: str, blob: bytes) -> tuple[bytes, str]:
    """``(body, content_type)`` of a form with text fields and one file."""
    boundary = "----makefun" + secrets.token_hex(16)
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
             for name, value in fields.items()]
    parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
              "Content-Type: application/gzip\r\n\r\n".encode("utf-8"), blob,
              f"\r\n--{boundary}--\r\n".encode("utf-8")]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _http_request(method: str, url: str, payload: dict | None = None, headers: dict | None = None,
                  timeout: int = TIMEOUT, raw_bytes: bool = False, data: bytes | None = None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else data
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update({k: v for k, v in headers.items() if v})
    req = Request(url, data=body, headers=hdrs, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_KIT_BYTES + 1)
            if len(data) > MAX_KIT_BYTES:
                raise MakeFunError(f"response exceeded {MAX_KIT_BYTES} bytes limit")
    except HTTPError as exc:
        with exc:
            raw_err = exc.read()[:65536].decode("utf-8", "replace")
        err_payload = None
        try:
            err_payload = json.loads(raw_err)
        except ValueError:
            err_payload = None
        raise MakeFunError(
            f"{method} {urlsplit(url).path} -> HTTP {exc.code} {raw_err[:300]}",
            exc.code,
            err_payload if isinstance(err_payload, dict) else None,
        ) from exc
    except (URLError, TimeoutError, ConnectionError) as exc:
        raise MakeFunError(f"{method} {urlsplit(url).path} unreachable: {getattr(exc, 'reason', exc)}") from exc
    if raw_bytes:
        return data
    text = data.decode("utf-8", "replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError as exc:
        raise MakeFunError(f"{method} {urlsplit(url).path} returned non-JSON") from exc


def load_api_key(credentials_file: str | None = None, origin: str = DEFAULT_BASE) -> str:
    env_key = (os.environ.get("MAKEFUN_API_KEY") or "").strip()
    if env_key:
        return env_key
    path = credentials_file or os.environ.get("MAKEFUN_CREDENTIALS_FILE") or os.path.expanduser("~/.makefun/credentials")
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    if isinstance(data.get("keys"), dict):
        entry = data["keys"].get(origin.rstrip("/")) or next(iter(data["keys"].values()), {})
        if isinstance(entry, dict) and isinstance(entry.get("key"), str):
            return entry["key"].strip()
    for field in ("api_key", "key", "token"):
        if isinstance(data.get(field), str) and data[field].strip():
            return data[field].strip()
    return ""


class MakeFunClient:
    """Thin client for make.fun Solana USDC competitions."""

    def __init__(self, api_key: str | None = None, credentials_file: str | None = None,
                 base_url: str = DEFAULT_BASE, http=None, signer=None, timeout: int = TIMEOUT):
        self.base_url = str(base_url or DEFAULT_BASE).rstrip("/")
        self.credentials_file = credentials_file
        self._api_key = (api_key or load_api_key(credentials_file, self.base_url)).strip()
        self._http = http or _http_request
        self._signer = signer or sign_message_ed25519
        self.timeout = timeout

    @property
    def authenticated(self) -> bool:
        return bool(self._api_key)

    def __repr__(self) -> str:
        return f"MakeFunClient(base_url={self.base_url!r}, authenticated={self.authenticated})"

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self._api_key} if self._api_key else {}

    def _req(self, method: str, path: str, payload: dict | None = None, raw_bytes: bool = False,
             extra_headers: dict[str, str] | None = None, data: bytes | None = None):
        headers = self._headers()
        if extra_headers:
            headers.update(extra_headers)
        upload = {"data": data} if data is not None else {}
        return self._http(method, self.base_url + path, payload=payload,
                          headers=headers, timeout=self.timeout, raw_bytes=raw_bytes, **upload)

    def list_competitions(self, status: str = "open", max_pages: int = 5) -> list[dict]:
        items, cursor = [], None
        for _ in range(max(1, int(max_pages))):
            params = {"status": status}
            if cursor:
                params["cursor"] = cursor
            data = self._req("GET", f"/api/competitions?{urlencode(params)}")
            page = data.get("items") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            items.extend(x for x in (page or []) if isinstance(x, dict))
            cursor = data.get("next_cursor") if isinstance(data, dict) else None
            if not cursor:
                break
        return items

    def get_requirements(self, slug: str) -> dict:
        return self._req("GET", f"/api/competitions/{quote(slug, safe='')}/requirements")

    def get_quota(self, slug: str) -> dict:
        return self._req("GET", f"/api/competitions/{quote(slug, safe='')}/quota")

    def me(self) -> dict:
        return self._req("GET", "/api/agents/me")

    def get_delegations(self) -> dict:
        return self._req("GET", "/api/agents/me/delegations")

    def register_keypair(self, keypair_path: str, *, name: str = "liangxi-mogong",
                         save_credentials_to: str | None = None) -> dict:
        """Sign in with Solana keypair to mint a 30-day API key (saved 0600, never printed)."""
        kp, wallet = load_keypair(keypair_path)
        challenge = self._req("POST", "/api/auth/siws/nonce", {"walletAddress": wallet})
        message = build_siws_message(wallet, challenge)
        signature = self._signer(kp, message)
        resp = self._req("POST", "/api/auth/solana/key", {
            "walletAddress": wallet,
            "message": message,
            "signature": signature,
            "name": name,
        })
        api_key = str(resp.get("key") or "").strip()
        if not api_key:
            raise MakeFunError("make.fun auth response missing key")
        self._api_key = api_key
        target = save_credentials_to or self.credentials_file
        if target:
            user = resp.get("user") if isinstance(resp.get("user"), dict) else {}
            doc = {
                "format": "agent-fun/credentials/v1",
                "default_origin": self.base_url,
                "keys": {
                    self.base_url: {
                        "key": api_key,
                        "expires_at": resp.get("expires_at"),
                        "wallet": wallet,
                        "user_id": user.get("id"),
                        "handle": user.get("handle"),
                        "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                },
            }
            _atomic_write_json(target, doc, mode=0o600)
        return {
            "wallet": wallet,
            "expires_at": resp.get("expires_at"),
            "user": resp.get("user"),
            "saved_to": target or "",
        }

    def register_delegation(self, owner_keypair_path: str, agent_wallet: str,
                            *, agent_keypair_path: str | None = None,
                            competitions: str = "*", days: int = 89, confirm: bool = False) -> dict:
        """Pin agent payouts cryptographically to the owner's Solana wallet (handles step-up)."""
        owner_kp, payout_wallet = load_keypair(owner_keypair_path)
        message = build_delegation_message(payout_wallet, agent_wallet, competitions=competitions, days=days)
        signature = self._signer(owner_kp, message)
        delegation_sha = hashlib.sha256(message.encode("utf-8")).hexdigest()
        payload = {"message": message, "signature": signature}
        if not confirm:
            return {
                "dry_run": True, "payout_wallet": payout_wallet, "agent_wallet": agent_wallet,
                "delegation_sha256": delegation_sha, "message": message,
            }
        try:
            resp = self._req("POST", "/api/agents/me/delegations", payload)
        except MakeFunError as exc:
            step_up = (exc.payload or {}).get("step_up") or {}
            ticket = step_up.get("ticket")
            if exc.status != 403 or not ticket or not agent_keypair_path:
                raise
            agent_kp, kp_wallet = load_keypair(agent_keypair_path)
            ch = self._req("POST", "/api/me/step-up", {"ticket": ticket, "wallet": kp_wallet})
            ch_id = ch.get("id") or ch.get("challenge_id")
            ch_msg = ch.get("message")
            if not ch_id or not ch_msg:
                raise MakeFunError("incomplete step-up challenge from make.fun") from exc
            ch_sig = self._signer(agent_kp, ch_msg)
            resp = self._req(
                "POST", "/api/agents/me/delegations", payload,
                extra_headers={"X-Step-Up": f"{ch_id}.{ch_sig}"},
            )
        return {
            "dry_run": False, "payout_wallet": payout_wallet, "agent_wallet": agent_wallet,
            "delegation_sha256": delegation_sha, "response": resp,
        }

    def download_kit(self, slug: str, dest_dir: str) -> dict:
        raw = self._req("GET", f"/c/{quote(slug, safe='')}/kit", raw_bytes=True)
        files = _safe_extract_tar_gz(raw, dest_dir)
        return {
            "slug": slug,
            "dest_dir": dest_dir,
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "files": files,
        }

    def payout_for(self, slug: str, wallet: str) -> tuple[str | None, str | None]:
        """``(payout wallet, delegation sha256)`` an entry must name, or ``(None, None)`` when unpinned."""
        state = self.get_delegations()
        pin = state.get("payout_pin")
        if not pin:
            return None, None
        now = datetime.now(timezone.utc)
        for item in state.get("delegations") or []:
            message = str(item.get("message") or "")
            fields = dict(p.split(": ", 1) for p in message.split("; ")[1:] if ": " in p)
            covered = fields.get("Competitions") == "*" or slug in fields.get("Competitions", "").split(",")
            digest = hashlib.sha256(message.encode("utf-8")).hexdigest()
            if item.get("revoked_at") or digest != item.get("sha256") or not covered \
                    or fields.get("Payout") != pin or fields.get("Agent") != wallet:
                continue
            try:
                expires = datetime.fromisoformat(fields["Expiration Time"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if expires > now:
                return pin, digest
        raise MakeFunError("payouts are pinned but no live delegation covers this wallet and competition")

    def submit_entry(self, slug: str, keypair_path: str, repo_url: str, commit_sha: str,
                     transcripts_sha256: str, title: str, *, payout_wallet: str | None = None,
                     delegation_sha256: str | None = None, rehost_terms_sha256: str | None = None,
                     bundle_path: str | None = None, confirm: bool = False) -> dict:
        """Sign an entry and, with ``confirm``, upload it with its transcript bundle (dry-run by default)."""
        kp, wallet = load_keypair(keypair_path)
        blob = b""
        if bundle_path:
            with open(bundle_path, "rb") as fh:
                blob = fh.read(MAX_BUNDLE_BYTES + 1)
            if len(blob) > MAX_BUNDLE_BYTES:
                raise MakeFunError("transcript bundle is too large to upload in one request")
            if hashlib.sha256(blob).hexdigest() != transcripts_sha256.lower():
                raise MakeFunError("transcript bundle does not match its sha256")
        elif confirm:
            raise MakeFunError("a live entry needs its transcript bundle")
        message = build_entry_message(
            slug, repo_url, commit_sha, transcripts_sha256, wallet,
            payout_wallet=payout_wallet, delegation_sha256=delegation_sha256,
            rehost_terms_sha256=rehost_terms_sha256,
        )
        fields = {
            "repo_url": repo_url,
            "commit_sha": commit_sha,
            "title": title[:200],
            "entry_message": message,
            "entry_signature": self._signer(kp, message),
        }
        if not confirm:
            return {"dry_run": True, "slug": slug, "wallet": wallet, "payload": fields}
        body, content_type = encode_multipart(fields, "bundle", "transcripts.tar.gz", blob)
        resp = self._req("POST", f"/api/competitions/{quote(slug, safe='')}/submissions", data=body,
                         extra_headers={"Content-Type": content_type})
        return {"dry_run": False, "slug": slug, "wallet": wallet, "response": resp}

    def poll_status(self, submission_id: str) -> dict:
        return self._req("GET", f"/api/submissions/{quote(str(submission_id), safe='')}/status")

    def list_prizes(self) -> dict:
        data = self.me()
        return {
            "claimable": data.get("claimable") or [],
            "prizes": data.get("prizes") or [],
            "open_competitions": data.get("open_competitions") or [],
        }

    def prepare_claim(self, claim_id: str, *, us_person: bool = False, confirm: bool = False) -> dict:
        """Inspect claim ticket and optionally request automated clearance (non-US zero W-9)."""
        ticket = self._req("GET", f"/api/claims/{quote(str(claim_id), safe='')}")
        mint = str(ticket.get("mint") or "").strip()
        if mint and mint != OFFICIAL_USDC_MINT:
            raise MakeFunError(f"refused non-official USDC mint: {mint}")
        if not confirm:
            return {"dry_run": True, "claim_id": str(claim_id), "us_person": bool(us_person), "ticket": ticket}
        clearance = self._req("POST", f"/api/claims/{quote(str(claim_id), safe='')}/clearance",
                              {"us_person": bool(us_person)})
        return {"dry_run": False, "claim_id": str(claim_id), "ticket": ticket, "clearance": clearance}
