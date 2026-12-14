#!/usr/bin/env python3
"""抓 Livestreams RSS feed 到 stdout。

論壇自 2026-12 起對所有路徑（含 .xml）開啟 Cloudflare managed challenge：
urllib、curl、curl_cffi、headless Chrome 都只會拿到 403 驗證頁。
Xvfb 下的有頭 Chrome 在一般網路可以自動過，但 GitHub runner 的資料中心 IP
還會偵測 CDP 痕跡（Runtime.enable），所以用 Patchright（有 patch 掉 CDP leak
的 Playwright fork）並讓瀏覽器走 workflow 起的 Cloudflare WARP proxy。
"""
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.request

RSS_URL = sys.argv[1] if len(sys.argv) > 1 else "https://forums.warframe.com/forum/113-livestreams.xml"
RSS_PROXY = os.environ.get("RSS_PROXY", "")
CHROME_TIMEOUT_SECONDS = 75
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0 Safari/537.36"


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def is_feed(text):
    return isinstance(text, str) and "<rss" in text and "</rss>" in text


def direct_fetch():
    req = urllib.request.Request(RSS_URL, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
    except Exception as e:
        log(f"直接抓取失敗：{e}")
        return None
    return body if is_feed(body) else None


PAGE_STATE_JS = """() => {
  const iframes = [];
  const visit = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.tagName === 'IFRAME') {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          iframes.push({src: el.src || '', x: r.x, y: r.y, w: r.width, h: r.height});
        }
      }
      if (el.shadowRoot) visit(el.shadowRoot);
    }
  };
  visit(document);
  return {title: document.title, href: location.href, iframes};
}"""

FETCH_FEED_JS = """(url) => fetch(url, {cache: 'no-store'}).then(r => r.text()).catch(e => 'ERR:' + e)"""

TRACE_JS = """() => fetch('/cdn-cgi/trace', {cache: 'no-store'}).then(r => r.text()).catch(e => 'ERR:' + e)"""


def fetch_with_browser():
    from patchright.sync_api import sync_playwright

    profile = tempfile.mkdtemp(prefix="wf-rss-chrome-")
    try:
        with sync_playwright() as p:
            launch_kwargs = dict(
                user_data_dir=profile,
                channel="chrome",
                headless=False,
                no_viewport=True,
                args=[
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--window-size=1280,800",
                ],
            )
            if RSS_PROXY:
                launch_kwargs["proxy"] = {"server": RSS_PROXY}
            context = p.chromium.launch_persistent_context(**launch_kwargs)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                try:
                    page.goto(RSS_URL, wait_until="domcontentloaded", timeout=30000)
                except Exception as e:
                    log(f"初始導覽：{e}")

                started = time.time()
                clicks = 0
                last_click_at = 0.0
                last_text = ""
                last_state = ""
                while time.time() - started < CHROME_TIMEOUT_SECONDS:
                    try:
                        text = page.evaluate(FETCH_FEED_JS, RSS_URL)
                    except Exception as e:
                        text = f"ERR:{e}"
                    if is_feed(text):
                        return text
                    if isinstance(text, str):
                        last_text = text[:120]

                    try:
                        state = page.evaluate(PAGE_STATE_JS)
                    except Exception as e:
                        state = {"error": str(e)}
                    last_state = json.dumps(state, ensure_ascii=False)[:500]

                    # 資料中心 IP 可能要求互動式 Turnstile；用真實滑鼠點 iframe 裡的 checkbox。
                    iframes = state.get("iframes") or []
                    cf = next(
                        (
                            f
                            for f in iframes
                            if "challenges.cloudflare.com" in str(f.get("src", ""))
                            and f.get("w", 0) > 0
                            and f.get("h", 0) > 0
                        ),
                        None,
                    )
                    now = time.time()
                    if cf and now - started > 4 and clicks < 4 and now - last_click_at > 6:
                        x = cf["x"] + min(30, cf["w"] / 4)
                        y = cf["y"] + cf["h"] / 2
                        try:
                            page.mouse.move(x, y)
                            time.sleep(0.12)
                            page.mouse.click(x, y)
                            clicks += 1
                            last_click_at = now
                            log(f"嘗試點擊 Turnstile 驗證框（第 {clicks} 次，座標 {round(x)},{round(y)}）")
                        except Exception as e:
                            log(f"點擊失敗：{e}")
                    time.sleep(1.5)

                try:
                    trace = page.evaluate(TRACE_JS)
                    fields = ("ip", "warp", "loc", "colo")
                    trace_text = " ".join(
                        line for line in str(trace).splitlines() if line.split("=")[0] in fields
                    )
                except Exception as e:
                    trace_text = f"ERR:{e}"
                raise RuntimeError(
                    f"等待 Cloudflare 驗證逾時（點擊 {clicks} 次），最後回應：{last_text}；"
                    f"頁面狀態：{last_state}；出口：{trace_text}"
                )
            finally:
                try:
                    context.close()
                except Exception:
                    pass
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def main():
    xml = None
    if not RSS_PROXY:
        xml = direct_fetch()
    if not xml:
        xml = fetch_with_browser()
    sys.stdout.write(xml if xml.endswith("\n") else xml + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(str(e))
        sys.exit(1)
