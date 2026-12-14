#!/usr/bin/env node
// 抓 Livestreams RSS feed 到 stdout。
// 論壇自 2026-12 起對所有路徑（含 .xml）開啟 Cloudflare managed challenge：
// Python urllib、curl、curl_cffi、headless Chrome 都只會拿到 403 驗證頁，
// 只有 Xvfb 下的有頭 Chrome 會自動通過驗證並拿到 cf_clearance，
// 所以這裡先試直接抓，失敗才起 Chrome 用 CDP 在同源頁面 fetch。
import { spawn } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import net from "node:net";

const RSS_URL = process.argv[2] || "https://forums.warframe.com/forum/113-livestreams.xml";
const CHROME_TIMEOUT_MS = 60000;
const UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0 Safari/537.36";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function isFeed(text) {
  return typeof text === "string" && text.includes("<rss") && text.includes("</rss>");
}

async function directFetch() {
  try {
    const res = await fetch(RSS_URL, { headers: { "User-Agent": UA, Accept: "*/*" } });
    if (!res.ok) {
      console.error(`直接抓取失敗：HTTP ${res.status}`);
      return null;
    }
    const text = await res.text();
    return isFeed(text) ? text : null;
  } catch (e) {
    console.error(`直接抓取失敗：${e.message}`);
    return null;
  }
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

async function fetchWithChrome() {
  const port = await freePort();
  const profile = await mkdtemp(join(tmpdir(), "wf-rss-chrome-"));
  const base = `http://127.0.0.1:${port}`;
  let chromeLog = "";
  let proc;
  let ws;

  try {
    proc = spawn(
      "xvfb-run",
      [
        "-a",
        "google-chrome",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--no-default-browser-check",
        `--remote-debugging-port=${port}`,
        `--user-data-dir=${profile}`,
        "--window-size=1280,800",
        "about:blank",
      ],
      { detached: true, stdio: ["ignore", "ignore", "pipe"] },
    );
    proc.stderr.on("data", (d) => {
      chromeLog = (chromeLog + d.toString()).slice(-2000);
    });

    let ready = false;
    for (const deadline = Date.now() + 30000; Date.now() < deadline; await sleep(250)) {
      try {
        const res = await fetch(`${base}/json/version`);
        if (res.ok) {
          ready = true;
          break;
        }
      } catch {}
    }
    if (!ready) throw new Error(`Chrome 未在 30 秒內開啟 CDP：${chromeLog}`);

    const targetRes = await fetch(`${base}/json/new?about:blank`, { method: "PUT" });
    if (!targetRes.ok) throw new Error(`無法建立 Chrome 分頁：HTTP ${targetRes.status}`);
    const target = await targetRes.json();

    ws = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
      ws.onopen = resolve;
      ws.onerror = () => reject(new Error("Chrome CDP WebSocket 連線失敗"));
    });

    let nextId = 1;
    const pending = new Map();
    ws.onmessage = (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return;
      }
      const p = pending.get(msg.id);
      if (!p) return;
      pending.delete(msg.id);
      if (msg.error) p.reject(new Error(msg.error.message));
      else p.resolve(msg.result);
    };
    const send = (method, params = {}) =>
      new Promise((resolve, reject) => {
        const id = nextId++;
        pending.set(id, { resolve, reject });
        ws.send(JSON.stringify({ id, method, params }));
      });

    await send("Page.enable");
    await send("Runtime.enable");
    await send("Page.navigate", { url: RSS_URL });

    // 驗證通過前 fetch 只會拿到 challenge HTML；拿到真正的 <rss> 才算成功。
    const expr = `fetch(${JSON.stringify(RSS_URL)}, { cache: "no-store" }).then(r => r.text()).catch(e => "ERR:" + e)`;
    let lastText = "";
    const deadline = Date.now() + CHROME_TIMEOUT_MS;
    while (Date.now() < deadline) {
      await sleep(1500);
      const res = await send("Runtime.evaluate", {
        expression: expr,
        awaitPromise: true,
        returnByValue: true,
      });
      const text = res?.result?.value;
      if (isFeed(text)) return text;
      if (typeof text === "string") lastText = text.slice(0, 120);
    }
    throw new Error(`等待 Cloudflare 驗證逾時，最後回應：${lastText}`);
  } finally {
    try {
      ws?.close();
    } catch {}
    if (proc) {
      try {
        process.kill(-proc.pid, "SIGTERM");
      } catch {}
      await sleep(300);
      try {
        process.kill(-proc.pid, "SIGKILL");
      } catch {}
    }
    await rm(profile, { recursive: true, force: true }).catch(() => {});
  }
}

async function main() {
  const xml = (await directFetch()) || (await fetchWithChrome());
  process.stdout.write(xml.endsWith("\n") ? xml : `${xml}\n`);
}

main().catch((e) => {
  console.error(e.message);
  process.exit(1);
});
