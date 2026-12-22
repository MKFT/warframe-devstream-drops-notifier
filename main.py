#!/usr/bin/env python3
import datetime
import json
import os
import re
import sys
import time
import urllib.request

WORLDSTATE_URL = "https://api.warframe.com/cdn/worldState.php"
WORLDSTATE_FALLBACK_URL = "https://api.warframestat.us/pc/news"
# 新聞來源會保留好幾年的舊公告；只看最近 30 天，避免第一次跑時把歷史公告全推一遍。
MAX_AGE_SECONDS = 30 * 24 * 60 * 60

TITLE_DEVSTREAM_PATTERN = re.compile(r"devstream", re.IGNORECASE)
# 掉寶活動帖：標題本身就點明 Twitch Drops / Drops Campaign
TITLE_DROP_PATTERN = re.compile(r"twitch\s*drops?|drops?\s+campaign", re.IGNORECASE)
# 每週例行週播表的標題有「Community Stream Schedule」也有「Community Stream & Twitch Drop Schedule」，
# 後者也含 Twitch Drop，不放寬成 stream + schedule 一起出現會誤報成掉寶活動。
SCHEDULE_PATTERN = re.compile(r"stream.*schedule|schedule.*stream", re.IGNORECASE)
TOPIC_ID_PATTERN = re.compile(r"/topic/(\d+)-")

# drop 偵測只用來「標註」訊息，不決定要不要發（每篇新 Devstream 都會通知）
KEYWORD_PATTERN = re.compile(r"twitch\s*drops?", re.IGNORECASE)
DROPS_PATTERN = re.compile(r"there will be drops", re.IGNORECASE)
# 只認領獎勵的句型（to earn / earn yourself / earn a|an|數字），避免吃到 "earned your trust" 之類
EARN_PATTERN = re.compile(r"to\s+earn|earn\s+yourself|earn\s+(?:an?\b|\d)", re.IGNORECASE)
NO_DROP_PATTERN = re.compile(r"\bno\s+(?:twitch\s*)?drops?\b", re.IGNORECASE)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0 Safari/537.36"
)

SEEN_PATH = os.environ.get("SEEN_PATH", os.path.join(os.path.dirname(__file__), "seen.json"))
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
HTTP_TIMEOUT = 30
HTTP_ATTEMPTS = 3
SEND_ATTEMPTS = 3
SEND_BACKOFF_SECONDS = 3


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def http_get(url):
    last_err = None
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return resp.read()
        except Exception as e:
            last_err = e
            if attempt < HTTP_ATTEMPTS:
                time.sleep(2 * attempt)
    raise last_err


def load_seen():
    if not os.path.exists(SEEN_PATH):
        return set()
    try:
        with open(SEEN_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(str(x) for x in data.get("seen_ids", []))
    except (json.JSONDecodeError, OSError) as e:
        log(f"⚠ 無法讀取 {SEEN_PATH}（{e}），視為空清單")
        return set()


def save_seen(seen_ids):
    with open(SEEN_PATH, "w", encoding="utf-8") as f:
        json.dump({"seen_ids": sorted(seen_ids)}, f, ensure_ascii=False, indent=2)
        f.write("\n")


def select_kind(title):
    if SCHEDULE_PATTERN.search(title):
        return None
    if TITLE_DEVSTREAM_PATTERN.search(title):
        return "devstream"
    if TITLE_DROP_PATTERN.search(title):
        return "drop"
    return None


def classify_drop(text):
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    hits = [ln for ln in lines if KEYWORD_PATTERN.search(ln)
            or DROPS_PATTERN.search(ln) or EARN_PATTERN.search(ln)]
    if hits:
        status = "no" if any(NO_DROP_PATTERN.search(ln) for ln in hits) else "yes"
        return status, hits
    return "unknown", []


def build_message(title, link, status, lines, kind="devstream"):
    if kind == "drop":
        # DE 的掉寶公告標題/內文格式很隨便、歷年模板多變，硬解獎勵與時間易出錯，
        # 因此不解析內文，直接通知並導流到原文。
        section = "🎁 這是 Twitch Drop 活動，獎勵與時間請點進公告確認。"
    elif status == "unknown":
        section = "❓ 無法自動判斷是否有 Twitch Drop，請點進公告確認。"
    else:
        head = {
            "yes": "🎁 偵測到 Twitch Drop：",
            "no": "❌ 公告說明這次沒有 Twitch Drop：",
        }[status]
        body = "\n".join(f"> {s[:500]}" for s in lines) if lines else "> （無內文）"
        section = f"{head}\n{body}"
    heading = {
        "devstream": "🎮 **新 Devstream 公告**",
        "drop": "📣 **新 Twitch Drop 活動公告**",
    }[kind]
    content = (
        f"{heading}\n"
        f"**{title}**\n"
        f"{section}\n"
        f"🔗 {link}"
    )
    return content[:1900]


def send_discord(content):
    payload = json.dumps({"content": content}).encode("utf-8")

    last_err = None
    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(
                DISCORD_WEBHOOK_URL,
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                resp.read()
            return
        except Exception as e:
            last_err = e
            log(f"    · 發送第 {attempt}/{SEND_ATTEMPTS} 次失敗：{e}")
            if attempt < SEND_ATTEMPTS:
                time.sleep(SEND_BACKOFF_SECONDS * attempt)
    raise last_err


def _parse_iso_epoch(value):
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def _official_worldstate_events(raw):
    items = []
    for ev in raw.get("Events", []):
        message = next(
            (m.get("Message", "") for m in ev.get("Messages", []) if m.get("LanguageCode") == "en"),
            "",
        )
        # /Lotus/Language/... 是靜態字串 key（要對照語言檔），不是可直接顯示的公告標題
        if not message or message.startswith("/"):
            continue
        ms = (((ev.get("Date") or {}).get("$date") or {}).get("$numberLong"))
        if not ms:
            continue
        items.append(
            {
                "title": message.strip(),
                "link": (ev.get("Prop") or "").strip(),
                "date": int(ms) / 1000,
                "uid": ((ev.get("_id") or {}).get("$oid") or ""),
            }
        )
    return items


def _fallback_worldstate_events():
    data = json.loads(http_get(WORLDSTATE_FALLBACK_URL))
    items = []
    for n in data:
        title = (n.get("message") or "").strip()
        if not title or title.startswith("/"):
            continue
        date = _parse_iso_epoch(n.get("date") or "")
        if date is None:
            continue
        items.append(
            {
                "title": title,
                "link": (n.get("link") or "").strip(),
                "date": date,
                "uid": str(n.get("id") or ""),
            }
        )
    return items


def fetch_worldstate_events():
    try:
        events = _official_worldstate_events(json.loads(http_get(WORLDSTATE_URL)))
        if not events:
            raise ValueError("Events 沒有任何可用公告")
        return events
    except Exception as e:
        log(f"⚠ 官方 worldState 抓取失敗（{e}），改用 api.warframestat.us")
        return _fallback_worldstate_events()


def worldstate_candidates(cutoff):
    out = []
    for it in fetch_worldstate_events():
        if it["date"] < cutoff:
            continue
        kind = select_kind(it["title"])
        if not kind:
            continue
        link = it["link"]
        topic = TOPIC_ID_PATTERN.search(link)
        cid = topic.group(1) if topic else (f"ws:{it['uid']}" if it["uid"] else f"url:{link}")
        out.append(
            {
                "id": cid,
                "kind": kind,
                "title": it["title"],
                "link": link,
                "date": it["date"],
                "text": "",
            }
        )
    return out


def collect_candidates():
    cutoff = time.time() - MAX_AGE_SECONDS
    errors = []
    try:
        candidates = worldstate_candidates(cutoff)
    except Exception as e:
        candidates = []
        errors.append(f"worldState 抓取失敗：{e}")
        log(f"⚠ worldState 抓取失敗：{e}")
    return candidates, errors


def main():
    seen = load_seen()

    candidates, errors = collect_candidates()
    log(f"掃到 {len(candidates)} 篇符合條件的公告（Devstream + Twitch Drop 活動）")

    new_items = sorted(
        (it for it in candidates if it["id"] not in seen),
        key=lambda it: (it["date"], it["id"]),
    )
    if not new_items:
        log("沒有新的公告。")
        if errors:
            log("⚠ 有來源抓取失敗，以非零結束碼回報以便收到通知。")
            sys.exit(1)
        return

    if not DISCORD_WEBHOOK_URL:
        log("⚠ 未設定 DISCORD_WEBHOOK_URL，無法發送通知。")

    current_ids = {it["id"] for it in candidates}
    failures = 0
    try:
        for it in new_items:
            kind = it["kind"]
            log(f"新公告[{kind}]：{it['title']}（id={it['id']}）")
            status, lines = classify_drop(it.get("text") or "")

            if not DISCORD_WEBHOOK_URL:
                # 不標記，等設好 webhook 後仍會補送
                log(f"  · [{status}] 未設 webhook，保留待設定後再通知")
                continue

            try:
                send_discord(build_message(it["title"], it["link"], status, lines, kind))
                log(f"  · 已發送 Discord（{kind}/{status}）")
            except Exception as e:
                failures += 1
                log(f"  · {SEND_ATTEMPTS} 次都失敗，放棄這篇：{e}")
            seen.add(it["id"])
    finally:
        # 只留目前仍是候選的 ID；放 finally 確保中途出錯也寫回進度
        save_seen(seen & current_ids)

    log("完成。")
    if failures:
        log(f"⚠ 有 {failures} 篇發送失敗（已放棄），以非零結束碼回報以便收到通知。")
        sys.exit(1)
    if errors:
        log("⚠ 有來源抓取失敗（已用其他來源繼續），以非零結束碼回報以便收到通知。")
        sys.exit(1)


if __name__ == "__main__":
    main()
