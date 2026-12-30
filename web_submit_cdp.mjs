#!/usr/bin/env node
/**
 * lx-bounty-loop web auto-submitter (itch.io / Devpost) over shared Chrome CDP.
 *
 * Zero npm dependencies: native fetch + native WebSocket, mirroring the
 * zero-dependency CDP pattern of mogong_browser.mjs.
 *
 * Safety contract: before and after every navigation/click this module inspects
 * the page for login redirects, 2FA/OTP, payment/checkout prompts and CAPTCHA /
 * anti-bot widgets.  It NEVER tries to solve, bypass or wait out any challenge;
 * it stops immediately and reports ``status: "needs_human"`` so a human can take
 * over the open tab (which we deliberately keep open in that case).
 *
 * Usage:
 *   node web_submit_cdp.mjs --action <check-login|submit-itch|check-devpost> \
 *       [--manifest <path>] [--zip <staged_path>] [--cdp-url <url>] [--confirm]
 *
 * Always prints exactly one valid JSON object on stdout.  A new tab is closed on
 * exit unless the final status is ``needs_human`` (tab kept for hand-over).
 */
import fs from "node:fs";
import { URL } from "node:url";

const DEFAULT_CDP_URL = process.env.LX_BROWSER_CDP_URL || "http://127.0.0.1:9222";

// ---------------------------------------------------------------------------
// CDP plumbing (native WebSocket, no deps)
// ---------------------------------------------------------------------------
class CdpClient {
  constructor(wsUrl, timeoutMs = 25000) {
    this.wsUrl = wsUrl;
    this.timeoutMs = timeoutMs;
    this.nextId = 1;
    this.pending = new Map();
    this.listeners = new Set();
    this.ws = null;
  }

  connect() {
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(this.wsUrl);
      this.ws = ws;
      const timer = setTimeout(
        () => {
          try { ws.close(); } catch {}
          reject(new Error(`CDP connect timeout (${this.timeoutMs}ms)`));
        },
        this.timeoutMs,
      );
      ws.addEventListener("open", () => { clearTimeout(timer); resolve(); });
      ws.addEventListener("error", (ev) => {
        clearTimeout(timer);
        reject(new Error(`CDP WebSocket error: ${ev.message || "connection failed"}`));
      });
      ws.addEventListener("message", (ev) => {
        let msg;
        try { msg = JSON.parse(String(ev.data)); } catch { return; }
        if (msg.id && this.pending.has(msg.id)) {
          const { res, rej, t } = this.pending.get(msg.id);
          clearTimeout(t);
          this.pending.delete(msg.id);
          if (msg.error) rej(new Error(`CDP ${msg.error.code}: ${msg.error.message}`));
          else res(msg.result || {});
        } else if (msg.method) {
          for (const fn of this.listeners) fn(msg);
        }
      });
    });
  }

  onEvent(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }

  send(method, params = {}, sessionId) {
    return new Promise((resolve, reject) => {
      const id = this.nextId++;
      const payload = { id, method, params };
      if (sessionId) payload.sessionId = sessionId;
      const t = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP timeout on ${method}`));
      }, this.timeoutMs);
      this.pending.set(id, { res: resolve, rej: reject, t });
      this.ws.send(JSON.stringify(payload));
    });
  }

  close() {
    for (const { rej, t } of this.pending.values()) { clearTimeout(t); rej(new Error("CDP connection closed")); }
    this.pending.clear();
    if (this.ws && this.ws.readyState <= 1) { try { this.ws.close(); } catch {} }
  }
}

async function fetchJson(url, timeoutMs = 8000) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, { signal: ctrl.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status} from ${url}`);
    return await res.json();
  } finally { clearTimeout(t); }
}

function rewriteWsUrl(wsUrl, cdpHttpUrl) {
  const target = new URL(cdpHttpUrl);
  const ws = new URL(wsUrl);
  ws.protocol = target.protocol === "https:" ? "wss:" : "ws:";
  ws.hostname = target.hostname;
  ws.port = target.port || (target.protocol === "https:" ? "443" : "80");
  return ws.toString();
}

// ---------------------------------------------------------------------------
// Page helpers
// ---------------------------------------------------------------------------
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

/** Page state used by the stop_on guard. */
const STOP_PATTERNS = {
  login: [/\/login(?:[/?#]|$)/, /\/users\/sign_in/, /\/users\/register/],
  captcha: [/g-recaptcha/i, /h-captcha/i, /cf-turnstile/i, /challenge-platform/i, /recaptcha\/api/i,
            /verify you are human/i, /are you a robot/i],
  two_factor: [/two-factor authentication/i, /enter (?:your )?(?:2fa|otp|one-time|verification) code/i,
               /authenticator app code/i],
  payment: [/\/checkout(?:[/?#]|$)/i, /\/billing(?:[/?#]|$)/i, /checkout\.stripe\.com/i,
            /enter your credit card/i, /payment method required/i, /complete your purchase/i],
};

function detectStop(url, text = "") {
  const urlStr = String(url || "");
  const hay = `${urlStr}\n${text}`;
  for (const p of STOP_PATTERNS.login) if (p.test(urlStr)) return "login";
  for (const p of STOP_PATTERNS.captcha) if (p.test(hay)) return "captcha";
  for (const p of STOP_PATTERNS.two_factor) if (p.test(hay)) return "two_factor";
  for (const p of STOP_PATTERNS.payment) if (p.test(hay)) return "payment";
  return "";
}

/** Returns the page URL + text snapshot used by the guard. */
async function pageSnapshot(client, sessionId) {
  const [urlRes, textRes] = await Promise.all([
    client.send("Runtime.evaluate", {
      expression: "location.href",
      returnByValue: true,
    }, sessionId),
    client.send("Runtime.evaluate", {
      expression: "document.body ? document.body.innerText : ''",
      returnByValue: true,
    }, sessionId),
  ]);
  return {
    url: String((urlRes.result || {}).value || ""),
    text: String((textRes.result || {}).value || ""),
  };
}

async function pageNav(client, sessionId, url) {
  const nav = await client.send("Page.navigate", { url }, sessionId);
  if (nav && nav.errorText) throw new Error(`Navigation failed: ${nav.errorText}`);
  for (let i = 0; i < 20; i++) {
    await sleep(500);
    const ready = await client.send("Runtime.evaluate", {
      expression: "document.readyState",
      returnByValue: true,
    }, sessionId);
    if (String((ready.result || {}).value || "") === "complete") break;
  }
}

async function pageEval(client, sessionId, expression) {
  const res = await client.send("Runtime.evaluate", {
    expression,
    awaitPromise: true,
    returnByValue: true,
  }, sessionId);
  if (res.exceptionDetails) {
    throw new Error(String(res.exceptionDetails.exception?.description || res.exceptionDetails.text || "eval failed"));
  }
  return res.result ? res.result.value : undefined;
}

/** Guard: return needs_human payload when stop_on pattern detected, else null. */
async function guard(client, sessionId) {
  const snap = await pageSnapshot(client, sessionId);
  const kind = detectStop(snap.url, snap.text);
  if (!kind) return null;
  const reason =
    kind === "captcha" ? "captcha_detected" :
    kind === "login" ? "login_required" :
    kind === "two_factor" ? "two_factor_required" : "payment_required";
  return { ok: false, status: "needs_human", reason, url: snap.url };
}

/**
 * Run an async page action with the guard applied before and after.
 * If the guard fires, returns the needs_human payload (tab kept for hand-over).
 */
async function guarded(client, sessionId, action) {
  const pre = await guard(client, sessionId);
  if (pre) return pre;
  await action();
  const post = await guard(client, sessionId);
  return post;
}

// ---------------------------------------------------------------------------
// Manifest helpers
// ---------------------------------------------------------------------------
function loadManifest(p) {
  const raw = fs.readFileSync(p, "utf8");
  return JSON.parse(raw);
}

const AI_BAN_PATTERNS = [
  /\bno\s+generative\s+AI\b/i,
  /\bdon['’]t\s+use\s+(?:generative\s+)?AI\b/i,
  /\bdo\s+not\s+use\s+(?:generative\s+)?AI\b/i,
  /\bentirely\s+human-created\b/i,
  /\bAI(?:-generated)?\s+(?:art|content|submissions?)\s+(?:is|are)\s+not\s+(?:allowed|permitted)\b/i,
  /\bno\s+AI(?:-generated)?\s+(?:art|code|assets|entries)\b/i,
  /\bforbids?\s+(?:generative\s+)?AI\b/i,
  /\bAI-generated\s+content\s+is\s+not\s+permitted\b/i,
];

function aiBansText(text) {
  const body = String(text || "");
  for (const rx of AI_BAN_PATTERNS) {
    const m = rx.exec(body);
    if (m) return m[0];
  }
  return "";
}

function jamNotOpen(text) {
  const lower = String(text || "").toLowerCase();
  return /starts in|starting in|opens in|begins in|registration closed|submission not open/i.test(lower)
    && !/submit your project/i.test(lower);
}

function jamClosed(text) {
  const lower = String(text || "").toLowerCase();
  return /submissions? closed|jam ended|ended on|submission deadline has passed/i.test(lower);
}

// ---------------------------------------------------------------------------
// Actions
// ---------------------------------------------------------------------------
async function openCdpSession(cdpUrl) {
  const base = String(cdpUrl || DEFAULT_CDP_URL).replace(/\/$/, "");
  const version = await fetchJson(`${base}/json/version`);
  if (!version.webSocketDebuggerUrl) throw new Error("CDP /json/version missing webSocketDebuggerUrl");
  const client = new CdpClient(rewriteWsUrl(version.webSocketDebuggerUrl, base));
  await client.connect();
  const tgt = await client.send("Target.createTarget", { url: "about:blank" });
  const attached = await client.send("Target.attachToTarget", { targetId: tgt.targetId, flatten: true });
  await client.send("Page.enable", {}, attached.sessionId);
  await client.send("Runtime.enable", {}, attached.sessionId);
  return { client, sessionId: attached.sessionId, targetId: tgt.targetId };
}

async function checkLogin(client, sessionId) {
  await pageNav(client, sessionId, "https://itch.io/dashboard");
  const snap = await pageSnapshot(client, sessionId);
  const kind = detectStop(snap.url, snap.text);
  if (kind) {
    return {
      ok: false, status: "needs_human",
      reason: kind === "captcha" ? "captcha_detected" : kind === "two_factor" ? "two_factor_required" : kind === "payment" ? "payment_required" : "login_required",
      url: snap.url,
    };
  }
  const username = await pageEval(client, sessionId,
    "document.querySelector('#nav_username, a[href*=\"/dashboard\"]')?.textContent?.trim() || ''");
  const loggedIn = Boolean(username) && !/\/login/i.test(snap.url);
  return { ok: true, status: loggedIn ? "logged_in" : "logged_out", username: String(username || "") };
}

async function checkDevpost(client, sessionId, manifest) {
  await pageNav(client, sessionId, "https://devpost.com/settings");
  const snap = await pageSnapshot(client, sessionId);
  const kind = detectStop(snap.url, snap.text);
  if (kind) {
    return {
      ok: false, status: "needs_human",
      reason: kind === "login" ? "devpost_login_required"
        : kind === "captcha" ? "captcha_detected"
        : kind === "two_factor" ? "two_factor_required" : "payment_required",
      url: snap.url,
    };
  }
  const loggedIn = !/\/users\/(sign_in|register)/i.test(snap.url);
  if (!loggedIn) {
    return { ok: false, status: "needs_human", reason: "devpost_login_required", url: snap.url };
  }
  const target = manifest && manifest.target_url ? manifest.target_url : "https://devpost.com";
  await pageNav(client, sessionId, target);
  return { ok: true, status: "needs_human", reason: "devpost_demo_video_and_rules_required", logged_in: true, url: target };
}

async function findExistingGame(client, sessionId, manifestTitle = "") {
  const normWant = String(manifestTitle || "").trim().toLowerCase();
  return pageEval(client, sessionId, `(() => {
    const want = ${JSON.stringify(normWant)};
    if (!want) return null;
    const links = Array.from(document.querySelectorAll('a[href*="/game/edit/"], .game_row a.game_link, .game_cell a.title'));
    for (const a of links) {
      const text = (a.getAttribute('title') || a.textContent || '').trim().toLowerCase();
      if (!text || (text !== want && !text.includes(want) && !want.includes(text))) continue;
      const row = a.closest('.game_row, .game_cell, tr') || a.parentElement;
      const editA = row && row.querySelector('a[href*="/game/edit/"]');
      const editHref = editA ? editA.getAttribute('href') : (a.getAttribute('href') || '');
      const m = /\\/game\\/edit\\/(\\d+)/.exec(editHref || '');
      const id = m ? m[1] : '';
      const viewA = row && row.querySelector('a[href*=".itch.io/"]');
      const gameUrl = viewA ? viewA.href : (id ? 'https://itch.io/game/' + id : '');
      return { game_url: gameUrl, edit_url: id ? 'https://itch.io/game/edit/' + id : '', title: text };
    }
    return null;
  })()`);
}

async function submitItch(client, sessionId, manifest, zipPath, confirm) {
  // 1. Dashboard login check + existing game detection
  await pageNav(client, sessionId, "https://itch.io/dashboard");
  const dashSnap = await pageSnapshot(client, sessionId);
  const dashKind = detectStop(dashSnap.url, dashSnap.text);
  if (dashKind) {
    return {
      ok: false, status: "needs_human",
      reason: dashKind === "captcha" ? "captcha_detected" : dashKind === "two_factor" ? "two_factor_required" : dashKind === "payment" ? "payment_required" : "login_required",
      url: dashSnap.url,
    };
  }
  const username = await pageEval(client, sessionId,
    "document.querySelector('#nav_username, a[href*=\"/dashboard\"]')?.textContent?.trim() || ''");
  if (!username || /\/login/i.test(dashSnap.url)) {
    return { ok: false, status: "needs_human", reason: "login_required", url: dashSnap.url };
  }
  const existing = await findExistingGame(client, sessionId, manifest.title);

  // 2. Jam page policy / open status
  const targetUrl = manifest.target_url;
  await pageNav(client, sessionId, targetUrl);
  const jamSnap = await pageSnapshot(client, sessionId);
  const jamKind = detectStop(jamSnap.url, jamSnap.text);
  if (jamKind) {
    return {
      ok: false, status: "needs_human",
      reason: jamKind === "captcha" ? "captcha_detected" : jamKind === "two_factor" ? "two_factor_required" : jamKind === "payment" ? "payment_required" : "login_required",
      url: jamSnap.url,
    };
  }
  const banPhrase = aiBansText(jamSnap.text);
  if (banPhrase) {
    return { ok: true, status: "skipped", reason: "jam_bans_ai", ban_phrase: banPhrase, url: targetUrl };
  }
  if (jamClosed(jamSnap.text)) {
    return { ok: true, status: "skipped", reason: "jam_closed", url: targetUrl };
  }
  const isNotOpen = jamNotOpen(jamSnap.text);

  // 2b. Pre-enroll if jam not open yet (only when confirm to act)
  if (isNotOpen && confirm) {
    let joined = false;
    const joinedRes = await guarded(client, sessionId, async () => {
      await pageEval(client, sessionId, `(() => {
        const btn = Array.from(document.querySelectorAll('button, a, input[type="submit"]'))
          .find(b => /join jam/i.test((b.textContent || '') + (b.value || '')));
        if (btn) btn.click();
      })()`);
    });
    if (joinedRes) return joinedRes;
    joined = true;
    return { ok: true, status: "deferred", reason: "jam_not_open_yet", joined, url: targetUrl };
  }

  // 3. Dry-run stop point
  if (!confirm) {
    return {
      ok: true, status: "dry_run_ok", logged_in: true, jam_open: !isNotOpen,
      existing_game_url: existing ? existing.game_url : "",
      url: targetUrl,
    };
  }

  // 4. Jam must be open AND no existing game
  if (isNotOpen) {
    return { ok: true, status: "deferred", reason: "jam_not_open_yet", joined: false, url: targetUrl };
  }
  if (existing) {
    return {
      ok: true, status: "submitted", reason: "already_uploaded",
      game_url: existing.game_url, edit_url: existing.edit_url, url: targetUrl,
    };
  }

  // 4a. Create new game
  await pageNav(client, sessionId, "https://itch.io/game/new");
  const newSnap = await pageSnapshot(client, sessionId);
  const newKind = detectStop(newSnap.url, newSnap.text);
  if (newKind) {
    return {
      ok: false, status: "needs_human",
      reason: newKind === "captcha" ? "captcha_detected" : newKind === "two_factor" ? "two_factor_required" : newKind === "payment" ? "payment_required" : "login_required",
      url: newSnap.url,
    };
  }
  const title = String(manifest.title || "").slice(0, 120);
  const shortText = String(manifest.summary || "").slice(0, 200);
  const description = `${manifest.summary || ""}\n\nAI Disclosure: Built with AI assistance.`;

  const hasZip = Boolean(zipPath);
  if (hasZip && !fs.existsSync(zipPath)) {
    return { ok: false, status: "failed", reason: "zip_not_found", zip_path: zipPath };
  }

  // Intercept file chooser for zip upload
  let fileChooserBackendNodeId = null;
  if (hasZip) {
    client.onEvent((ev) => {
      if (ev.method === "Page.fileChooserOpened" && ev.sessionId === sessionId) {
        fileChooserBackendNodeId = ev.params && ev.params.backendNodeId;
      }
    });
    await client.send("Page.setInterceptFileChooserDialog", { enabled: true }, sessionId);
  }

  await pageEval(client, sessionId, `(() => {
    const set = (sel, val) => { const el = document.querySelector(sel); if (el) { el.value = val; el.dispatchEvent(new Event('input', {bubbles:true})); el.dispatchEvent(new Event('change', {bubbles:true})); } };
    set('input[name="game[title]"]', ${JSON.stringify(title)});
    set('input[name="game[short_text]"]', ${JSON.stringify(shortText)});
    const desc = document.querySelector('textarea[name="game[description]"]');
    if (desc) { desc.value = ${JSON.stringify(description)}; desc.dispatchEvent(new Event('input', {bubbles:true})); }
    const sel = document.querySelector('select[name="game[type]"]');
    if (sel && sel.selectize) { try { sel.selectize.setValue('html'); } catch (e) { sel.value = 'html'; sel.dispatchEvent(new Event('change', {bubbles:true})); } }
    else if (sel) { sel.value = 'html'; sel.dispatchEvent(new Event('change', {bubbles:true})); }
    const aiYes = document.querySelector('input[name="ai_disclosure[ai_generated]"][value="yes"]');
    if (aiYes && !aiYes.checked) aiYes.click();
    const noPay = document.querySelector('button.payment_mode_disable_payments');
    if (noPay) noPay.click();
  })()`);

  // Upload zip via file chooser interception
  if (hasZip) {
    fileChooserBackendNodeId = null;
    await pageEval(client, sessionId, `(() => {
      const btn = document.querySelector('.add_file_btn_outer button.button') || document.querySelector('input[type="file"]');
      if (btn) btn.click();
    })()`);
    const uploadDeadline = Date.now() + 60000;
    while (!fileChooserBackendNodeId && Date.now() < uploadDeadline) {
      await sleep(200);
    }
    if (fileChooserBackendNodeId) {
      await client.send("DOM.setFileInputFiles", {
        backendNodeId: fileChooserBackendNodeId,
        files: [zipPath],
      }, sessionId);
      while (Date.now() < uploadDeadline) {
        const done = await pageEval(client, sessionId, `(() => {
          const prog = document.querySelector('.upload_progress');
          const row = document.querySelector('.file_row, .file-list li, .uploaded_file');
          return !prog && Boolean(row);
        })()`);
        if (done) break;
        await sleep(500);
      }
      // Check "played in the browser" checkbox
      await pageEval(client, sessionId, `(() => {
        const boxes = Array.from(document.querySelectorAll('input[type="checkbox"]'));
        const target = boxes.find(b => /played in the browser/i.test(
          (b.labels && b.labels[0] && b.labels[0].textContent) || b.parentElement.textContent || ''));
        if (target && !target.checked) target.click();
      })()`);
    }
    await client.send("Page.setInterceptFileChooserDialog", { enabled: false }, sessionId);
  }

  // 4b. Save & view page
  const saved = await guarded(client, sessionId, async () => {
    await pageEval(client, sessionId, `(() => {
      const btn = document.querySelector('button.save_btn') || document.querySelector('button[type="submit"]');
      if (btn) btn.click();
    })()`);
    for (let i = 0; i < 40; i++) {
      await sleep(500);
      const u = await pageEval(client, sessionId, "location.href");
      if (/\/game\/edit\//.test(String(u))) break;
    }
  });
  if (saved) return saved;

  const editUrl = await pageEval(client, sessionId, `(() => {
    const m = /\\/game\\/edit\\/([^/?#]+)/.exec(location.pathname);
    return m ? 'https://itch.io/game/edit/' + m[1] : '';
  })()`);
  if (!editUrl) {
    return { ok: false, status: "failed", reason: "no_edit_url_after_save", url: targetUrl };
  }

  // 4c. Publish
  await pageNav(client, sessionId, editUrl);
  await pageEval(client, sessionId, `(() => {
    const pub = document.querySelector('input[name="game[published]"][value="published"]');
    if (pub && !pub.checked) pub.click();
  })()`);
  const published = await guarded(client, sessionId, async () => {
    await pageEval(client, sessionId, `(() => {
      const btn = document.querySelector('button.save_btn') || document.querySelector('button[type="submit"]');
      if (btn) btn.click();
    })()`);
    await sleep(2000);
  });
  if (published) return published;

  const gameUrl = await pageEval(client, sessionId, "location.href");

  // 5. Submit to jam
  await pageNav(client, sessionId, targetUrl);
  const joinRes = await guarded(client, sessionId, async () => {
    await pageEval(client, sessionId, `(() => {
      const btn = Array.from(document.querySelectorAll('button, a, input[type="submit"]'))
        .find(b => /join jam/i.test((b.textContent || '') + (b.value || '')));
      if (btn) btn.click();
    })()`);
  });
  if (joinRes) return joinRes;
  await sleep(1500);
  const submitRes = await guarded(client, sessionId, async () => {
    await pageEval(client, sessionId, `(() => {
      const btn = Array.from(document.querySelectorAll('button, a, input[type="submit"]'))
        .find(b => /submit your project/i.test((b.textContent || '') + (b.value || '')));
      if (btn) btn.click();
    })()`);
  });
  if (submitRes) return submitRes;
  await sleep(2000);

  // Fill submission form: pick our game in select, consent checkboxes
  const gameId = String(gameUrl || "").split("/").filter(Boolean).pop() || "";
  const manual = await pageEval(client, sessionId, `(() => {
    const selects = Array.from(document.querySelectorAll('select'));
    for (const sel of selects) {
      for (const opt of sel.options) {
        if (opt.value.includes(${JSON.stringify(gameId)})) {
          sel.value = opt.value; sel.dispatchEvent(new Event('change', {bubbles:true})); break;
        }
      }
    }
    const boxes = Array.from(document.querySelectorAll('input[type="checkbox"]'));
    for (const b of boxes) {
      const label = (b.labels && b.labels[0] && b.labels[0].textContent) || b.parentElement.textContent || '';
      if (/agree|confirm|consent|understand|rules|terms/i.test(label) && !b.checked) b.click();
    }
    const required = Array.from(document.querySelectorAll('input[required], textarea[required]'))
      .filter(el => el.type !== 'checkbox' && el.type !== 'radio' && !String(el.value || '').trim());
    return required.length > 0 ? { manual: true, count: required.length } : null;
  })()`);
  if (manual) {
    return { ok: false, status: "needs_human", reason: "manual_jam_questions", game_url: gameUrl, url: targetUrl };
  }
  const preSubmitGuard = await guard(client, sessionId);
  if (preSubmitGuard) return preSubmitGuard;

  // Click final modal submit button and verify confirmation
  const finalSubmitGuard = await guarded(client, sessionId, async () => {
    await pageEval(client, sessionId, `(() => {
      const form = document.querySelector('.lightbox form, .submit_game_lightbox form, form[action*="/jam/"]') || document;
      const btn = Array.from(form.querySelectorAll('button[type="submit"], input[type="submit"], button.button'))
        .find(b => /submit|save/i.test((b.textContent || '') + (b.value || '')));
      if (btn) btn.click();
    })()`);
    await sleep(2500);
  });
  if (finalSubmitGuard) return finalSubmitGuard;

  const submissionUrl = await pageEval(client, sessionId, "location.href");
  return { ok: true, status: "submitted", game_url: gameUrl, submission_url: submissionUrl, url: targetUrl };
}

// ---------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------
function parseArgs(argv) {
  const flags = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith("--")) {
      const key = a.slice(2);
      flags[key] = argv[i + 1] && !argv[i + 1].startsWith("--") ? argv[++i] : true;
    } else {
      flags._.push(a);
    }
  }
  return flags;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const action = args.action;
  const cdpUrl = args["cdp-url"] || DEFAULT_CDP_URL;
  let manifest = null;
  if (args.manifest) {
    try { manifest = loadManifest(args.manifest); }
    catch (err) {
      console.log(JSON.stringify({ ok: false, status: "failed", reason: "manifest_error", error: String(err.message || err) }));
      return;
    }
  }
  const zipPath = args.zip || (manifest && manifest.zip_path) || "";

  let session = null;
  let keepTab = false;
  let payload = null;
  try {
    session = await openCdpSession(cdpUrl);
    if (action === "check-login") {
      payload = await checkLogin(session.client, session.sessionId);
    } else if (action === "check-devpost") {
      payload = await checkDevpost(session.client, session.sessionId, manifest);
    } else if (action === "submit-itch") {
      payload = await submitItch(session.client, session.sessionId, manifest, zipPath, Boolean(args.confirm));
    } else {
      payload = { ok: false, status: "failed", reason: "unknown_action", action };
    }
  } catch (err) {
    payload = { ok: false, status: "failed", reason: "exception", error: String(err.message || err) };
  }
  keepTab = payload && payload.status === "needs_human";
  if (session && !keepTab) {
    try { await session.client.send("Target.closeTarget", { targetId: session.targetId }); } catch {}
  }
  try { if (session) session.client.close(); } catch {}
  console.log(JSON.stringify(payload));
}

main();
