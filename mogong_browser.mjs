#!/usr/bin/env node
/**
 * Zero-dependency remote headless Chromium CLI for Mogong (墨工).
 *
 * Talks to an offloaded Chromium CDP endpoint (default http://127.0.0.1:18922,
 * tunneled to an idle worker node) and serves local build directories on
 * 127.0.0.1:18923 (reverse-tunneled to the worker) so zero Chromium RAM is
 * consumed on the main host.
 */
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { URL } from "node:url";

const DEFAULT_CDP_URL = process.env.MOGONG_CDP_URL || "http://127.0.0.1:18922";
const DEFAULT_PREVIEW_PORT = Number(process.env.MOGONG_PREVIEW_PORT || 18923);

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".htm": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8",
  ".cjs": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".gif": "image/gif",
  ".ico": "image/x-icon",
  ".wasm": "application/wasm",
  ".mp3": "audio/mpeg",
  ".ogg": "audio/ogg",
  ".wav": "audio/wav",
  ".mp4": "video/mp4",
  ".webm": "video/webm",
  ".woff2": "font/woff2",
  ".woff": "font/woff",
  ".ttf": "font/ttf",
  ".txt": "text/plain; charset=utf-8",
};

export function rewriteWsUrl(wsUrl, cdpHttpUrl) {
  const target = new URL(cdpHttpUrl);
  const ws = new URL(wsUrl);
  ws.protocol = target.protocol === "https:" ? "wss:" : "ws:";
  ws.hostname = target.hostname;
  ws.port = target.port || (target.protocol === "https:" ? "443" : "80");
  return ws.toString();
}

export function parseViewport(spec) {
  const m = /^(\d+)x(\d+)$/i.exec(String(spec || "1280x720").trim());
  if (!m) throw new Error(`Invalid viewport: ${spec} (expected WxH like 1280x720)`);
  const width = Math.max(240, Math.min(3840, Number(m[1])));
  const height = Math.max(240, Math.min(2160, Number(m[2])));
  return { width, height };
}

export function startStaticServer(rootDir, port = DEFAULT_PREVIEW_PORT) {
  const root = path.resolve(rootDir);
  return new Promise((resolve, reject) => {
    const server = http.createServer((req, res) => {
      try {
        const reqUrl = new URL(req.url || "/", "http://127.0.0.1");
        let rel = decodeURIComponent(reqUrl.pathname);
        if (rel.endsWith("/")) rel += "index.html";
        const filePath = path.resolve(root, "." + rel);
        if (filePath !== root && !filePath.startsWith(root + path.sep)) {
          res.writeHead(403, { "Content-Type": "text/plain" });
          res.end("Forbidden");
          return;
        }
        let targetPath = filePath;
        if (fs.existsSync(targetPath) && fs.statSync(targetPath).isDirectory()) {
          targetPath = path.join(targetPath, "index.html");
        }
        if (!fs.existsSync(targetPath) || !fs.statSync(targetPath).isFile()) {
          res.writeHead(404, { "Content-Type": "text/plain" });
          res.end("Not Found");
          return;
        }
        const ext = path.extname(targetPath).toLowerCase();
        res.writeHead(200, {
          "Content-Type": MIME[ext] || "application/octet-stream",
          "Cache-Control": "no-store",
        });
        fs.createReadStream(targetPath).pipe(res);
      } catch (err) {
        res.writeHead(500, { "Content-Type": "text/plain" });
        res.end(String(err.message || err));
      }
    });
    server.once("error", reject);
    server.listen(port, "127.0.0.1", () => {
      const addr = server.address();
      resolve({ server, port: addr.port });
    });
  });
}

export class CdpClient {
  constructor(wsUrl, timeoutMs = 20000) {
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
      const timer = setTimeout(() => {
        ws.close();
        reject(new Error(`CDP connect timeout (${this.timeoutMs}ms)`));
      }, this.timeoutMs);
      ws.addEventListener("open", () => {
        clearTimeout(timer);
        resolve();
      });
      ws.addEventListener("error", (ev) => {
        clearTimeout(timer);
        reject(new Error(`CDP WebSocket error: ${ev.message || "connection failed"}`));
      });
      ws.addEventListener("message", (ev) => {
        let msg;
        try {
          msg = JSON.parse(String(ev.data));
        } catch {
          return;
        }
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

  onEvent(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  send(method, params = {}, sessionId = undefined) {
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
    for (const { rej, t } of this.pending.values()) {
      clearTimeout(t);
      rej(new Error("CDP connection closed"));
    }
    this.pending.clear();
    if (this.ws && this.ws.readyState <= 1) this.ws.close();
  }
}

async function fetchJson(url, timeoutMs = 8000) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, { signal: ctrl.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status} from ${url}`);
    return await res.json();
  } finally {
    clearTimeout(t);
  }
}

export async function cmdStatus(cdpUrl = DEFAULT_CDP_URL) {
  const version = await fetchJson(`${cdpUrl.replace(/\/$/, "")}/json/version`);
  return {
    ok: true,
    cdp_url: cdpUrl,
    browser: version.Browser || "",
    protocol: version["Protocol-Version"] || "",
    preview_port: DEFAULT_PREVIEW_PORT,
  };
}

export async function cmdCheck(opts) {
  const cdpUrl = (opts.cdpUrl || DEFAULT_CDP_URL).replace(/\/$/, "");
  const viewport = parseViewport(opts.viewport || "1280x720");
  const waitMs = Math.max(0, Math.min(30000, Number(opts.waitMs ?? 1500)));
  const timeoutMs = Math.max(5000, Math.min(60000, Number(opts.timeoutMs ?? 25000)));
  const previewPort = Number(opts.previewPort ?? DEFAULT_PREVIEW_PORT);

  let staticSrv = null;
  let targetUrl = opts.target;
  if (!/^https?:\/\//i.test(targetUrl)) {
    const dir = path.resolve(targetUrl);
    if (!fs.existsSync(dir) || !fs.statSync(dir).isDirectory()) {
      throw new Error(`Target directory not found: ${dir}`);
    }
    staticSrv = await startStaticServer(dir, previewPort);
    const urlPath = (opts.urlPath || "/").startsWith("/") ? (opts.urlPath || "/") : `/${opts.urlPath}`;
    targetUrl = `http://127.0.0.1:${staticSrv.port}${urlPath}`;
  }

  const version = await fetchJson(`${cdpUrl}/json/version`, timeoutMs);
  if (!version.webSocketDebuggerUrl) {
    throw new Error("CDP /json/version missing webSocketDebuggerUrl");
  }
  const client = new CdpClient(rewriteWsUrl(version.webSocketDebuggerUrl, cdpUrl), timeoutMs);
  let contextId = null;

  const consoleErrors = [];
  const consoleWarnings = [];
  const pageErrors = [];
  const failedRequests = [];
  const requestUrls = new Map();

  try {
    await client.connect();
    const ctx = await client.send("Target.createBrowserContext", { disposeOnDetach: true });
    contextId = ctx.browserContextId;
    const tgt = await client.send("Target.createTarget", {
      url: "about:blank",
      browserContextId: contextId,
      width: viewport.width,
      height: viewport.height,
    });
    const { sessionId } = await client.send("Target.attachToTarget", {
      targetId: tgt.targetId,
      flatten: true,
    });

    let loadResolved = false;
    let resolveLoad = () => {};
    const loadPromise = new Promise((r) => {
      resolveLoad = () => {
        if (!loadResolved) {
          loadResolved = true;
          r();
        }
      };
    });

    client.onEvent((ev) => {
      if (ev.sessionId !== sessionId) return;
      const p = ev.params || {};
      if (ev.method === "Page.loadEventFired") {
        resolveLoad();
      } else if (ev.method === "Runtime.consoleAPICalled") {
        const text = (p.args || [])
          .map((a) => (a.value !== undefined ? String(a.value) : a.description || a.type || ""))
          .join(" ")
          .slice(0, 500);
        if (p.type === "error") consoleErrors.push(text);
        else if (p.type === "warning") consoleWarnings.push(text);
      } else if (ev.method === "Runtime.exceptionThrown") {
        const ex = p.exceptionDetails || {};
        const desc = ex.exception?.description || ex.text || "Uncaught exception";
        pageErrors.push(String(desc).slice(0, 500));
      } else if (ev.method === "Network.requestWillBeSent") {
        requestUrls.set(p.requestId, p.request?.url || "");
      } else if (ev.method === "Network.responseReceived") {
        const st = p.response?.status || 0;
        const url = p.response?.url || requestUrls.get(p.requestId) || "";
        if (st >= 400 && !url.endsWith("/favicon.ico")) {
          failedRequests.push({ url, status: st });
        }
      } else if (ev.method === "Network.loadingFailed") {
        const url = requestUrls.get(p.requestId) || "";
        if (!p.canceled && !url.endsWith("/favicon.ico")) {
          failedRequests.push({ url, error: p.errorText || "loadingFailed" });
        }
      }
    });

    await client.send("Page.enable", {}, sessionId);
    await client.send("Runtime.enable", {}, sessionId);
    await client.send("Network.enable", {}, sessionId);
    await client.send("Emulation.setDeviceMetricsOverride", {
      width: viewport.width,
      height: viewport.height,
      deviceScaleFactor: 1,
      mobile: viewport.width <= 500,
    }, sessionId);

    const nav = await client.send("Page.navigate", { url: targetUrl }, sessionId);
    if (nav.errorText) {
      throw new Error(`Navigation failed: ${nav.errorText}`);
    }
    await Promise.race([
      loadPromise,
      new Promise((r) => setTimeout(r, Math.min(timeoutMs, 12000))),
    ]);
    if (waitMs > 0) await new Promise((r) => setTimeout(r, waitMs));

    const titleRes = await client.send("Runtime.evaluate", {
      expression: "document.title",
      returnByValue: true,
    }, sessionId);

    let evalResult = undefined;
    if (opts.evalCode) {
      const evRes = await client.send("Runtime.evaluate", {
        expression: opts.evalCode,
        awaitPromise: true,
        returnByValue: true,
      }, sessionId);
      if (evRes.exceptionDetails) {
        pageErrors.push(String(evRes.exceptionDetails.exception?.description || evRes.exceptionDetails.text));
      } else {
        evalResult = evRes.result?.value;
      }
    }

    let screenshotPath = "";
    if (opts.out) {
      const shot = await client.send("Page.captureScreenshot", { format: "png" }, sessionId);
      const outPath = path.resolve(opts.out);
      fs.mkdirSync(path.dirname(outPath), { recursive: true });
      fs.writeFileSync(outPath, Buffer.from(shot.data, "base64"));
      screenshotPath = outPath;
    }

    const ok = consoleErrors.length === 0 && pageErrors.length === 0 && failedRequests.length === 0;
    return {
      ok,
      url: targetUrl,
      title: titleRes.result?.value || "",
      viewport: `${viewport.width}x${viewport.height}`,
      console_errors: consoleErrors,
      console_warnings: consoleWarnings,
      page_errors: pageErrors,
      failed_requests: failedRequests,
      ...(opts.evalCode ? { eval_result: evalResult } : {}),
      ...(screenshotPath ? { screenshot: screenshotPath } : {}),
    };
  } finally {
    if (contextId) {
      await client.send("Target.disposeBrowserContext", { browserContextId: contextId }).catch(() => {});
    }
    client.close();
    if (staticSrv) {
      await new Promise((r) => staticSrv.server.close(r));
    }
  }
}

function parseArgs(argv) {
  const cmd = argv[0];
  const pos = [];
  const flags = {};
  for (let i = 1; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith("--")) {
      const k = a.slice(2);
      const v = argv[i + 1] && !argv[i + 1].startsWith("--") ? argv[++i] : "1";
      flags[k] = v;
    } else {
      pos.push(a);
    }
  }
  return { cmd, pos, flags };
}

async function main() {
  const { cmd, pos, flags } = parseArgs(process.argv.slice(2));
  if (!cmd || cmd === "-h" || cmd === "--help" || cmd === "help") {
    console.log(
      "Usage:\n" +
      "  mogong-browser status\n" +
      "  mogong-browser check <dir-or-url> [--path /] [--viewport 1280x720] [--wait-ms 1500] [--out shot.png] [--eval '<js>']\n"
    );
    process.exit(0);
  }
  if (cmd === "status") {
    const res = await cmdStatus(flags["cdp-url"] || DEFAULT_CDP_URL);
    console.log(JSON.stringify(res, null, 2));
    return;
  }
  if (cmd === "check") {
    if (!pos[0]) {
      console.error("Missing <dir-or-url>");
      process.exit(2);
    }
    const res = await cmdCheck({
      target: pos[0],
      urlPath: flags.path || "/",
      viewport: flags.viewport || "1280x720",
      waitMs: flags["wait-ms"],
      timeoutMs: flags["timeout-ms"],
      out: flags.out || "",
      evalCode: flags.eval || "",
      cdpUrl: flags["cdp-url"] || DEFAULT_CDP_URL,
      previewPort: flags["preview-port"],
    });
    console.log(JSON.stringify(res, null, 2));
    if (!res.ok) process.exit(1);
    return;
  }
  console.error(`Unknown subcommand: ${cmd}`);
  process.exit(2);
}

const isMain = process.argv[1] && fs.realpathSync(process.argv[1]) === fs.realpathSync(new URL(import.meta.url).pathname);
if (isMain) {
  main().catch((err) => {
    console.error(JSON.stringify({ ok: false, error: String(err.message || err) }));
    process.exit(1);
  });
}
