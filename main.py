#!/usr/bin/env python3
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.request

WORLDSTATE_URL = "https://api.warframe.com/cdn/worldState.php"
WORLDSTATE_FALLBACK_URL = "https://api.warframestat.us/pc/news"
# Steam 只用來查 Devstream 公告內文（判斷有沒有 Twitch Drop），不產生候選公告或 seen ID。
STEAM_NEWS_URL = (
    "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
    "?appid=230410&count=100&maxlength=0&format=json"
)
STEAM_FEED_NAME = "steam_community_announcements"
# 新聞來源會保留好幾年的舊公告；只看最近 30 天，避免第一次跑時把歷史公告全推一遍。
MAX_AGE_SECONDS = 30 * 24 * 60 * 60
# WorldState 和 Steam 不是同時發布（實測差幾秒到半小時）；查不到內文先 pending，下輪重試。
PENDING_MAX_AGE_SECONDS = 24 * 60 * 60

TITLE_DEVSTREAM_PATTERN = re.compile(r"devstream", re.IGNORECASE)
# 掉寶活動帖：標題本身就點明 Twitch Drops / Drops Campaign
TITLE_DROP_PATTERN = re.compile(r"twitch\s*drops?|drops?\s+campaign", re.IGNORECASE)
# 每週例行週播表的標題有「Community Stream Schedule」也有「Community Stream & Twitch Drop Schedule」，
# 後者也含 Twitch Drop，不放寬成 stream + schedule 一起出現會誤報成掉寶活動。
SCHEDULE_PATTERN = re.compile(r"stream.*schedule|schedule.*stream", re.IGNORECASE)
TOPIC_ID_PATTERN = re.compile(r"/topic/(\d+)-")
DEVSTREAM_NUMBER_PATTERN = re.compile(r"devstream\s*#?\s*(\d+)", re.IGNORECASE)
# Steam 官方公告裡的「Devstream 199 Overview」「Devstream 197 Showcase Video」是回顧/宣傳文，
# 不是「Coming Soon」公告；不過濾會讓同編號內文被回顧文蓋掉。
STEAM_DEVSTREAM_SKIP_PATTERN = re.compile(
    r"overview|showcase|after[- ]action|highlights?|recap", re.IGNORECASE
)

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
PENDING_PATH = os.environ.get("PENDING_PATH", os.path.join(os.path.dirname(__file__), "pending.json"))
WORLDSTATE_PROXY = os.environ.get("WORLDSTATE_PROXY", "")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
HTTP_TIMEOUT = 30
HTTP_ATTEMPTS = 3
SEND_ATTEMPTS = 3
SEND_BACKOFF_SECONDS = 3


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def http_get(url, proxy=""):
    last_err = None
    opener = None
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
            open_fn = opener.open if opener else urllib.request.urlopen
            with open_fn(req, timeout=HTTP_TIMEOUT) as resp:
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


def load_pending():
    if not os.path.exists(PENDING_PATH):
        return {}
    try:
        with open(PENDING_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {
            str(it["id"]): it
            for it in data.get("pending", [])
            if isinstance(it, dict) and it.get("id")
        }
    except (json.JSONDecodeError, OSError, KeyError, TypeError) as e:
        log(f"⚠ 無法讀取 {PENDING_PATH}（{e}），視為空清單")
        return {}


def save_pending(pending):
    # 從來沒有 pending 時不建立檔案，避免第一次升級就產生無意義的 diff
    if not pending and not os.path.exists(PENDING_PATH):
        return
    with open(PENDING_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {"pending": [pending[k] for k in sorted(pending)]},
            f,
            ensure_ascii=False,
            indent=2,
        )
        f.write("\n")


def strip_markup(raw):
    text = re.sub(r"(?i)\[br\s*/?\]", "\n", raw)
    text = re.sub(r"(?i)\[/p\]", "\n", text)
    text = re.sub(r"(?is)\[img[^\]]*\]|\[/img\]", "", text)
    text = re.sub(r"(?is)\[url=[^\]]*\](.*?)\[/url\]", r"\1", text)
    text = re.sub(r"(?i)\[/?(?:p|b|i|u|quote|spoiler|h[1-6]|list|\*)\]", "", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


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
        # api.warframe.com 的 WAF 會擋雲端／GitHub runner IP，workflow 會透過 WARP proxy 抓
        events = _official_worldstate_events(
            json.loads(http_get(WORLDSTATE_URL, proxy=WORLDSTATE_PROXY))
        )
        if not events:
            raise ValueError("Events 沒有任何可用公告")
        return events
    except Exception as e:
        log(f"⚠ 官方 worldState 抓取失敗（{e}），改用 api.warframestat.us")
        return _fallback_worldstate_events()


def fetch_steam_devstream_bodies():
    data = json.loads(http_get(STEAM_NEWS_URL))
    bodies = {}
    for n in data.get("appnews", {}).get("newsitems", []):
        # Steam API 會混入第三方媒體轉載，只收 DE 自己發的 Community Announcements
        if n.get("feedname") != STEAM_FEED_NAME:
            continue
        title = (n.get("title") or "").strip()
        if not TITLE_DEVSTREAM_PATTERN.search(title) or STEAM_DEVSTREAM_SKIP_PATTERN.search(title):
            continue
        num = DEVSTREAM_NUMBER_PATTERN.search(title)
        if not num:
            continue
        bodies[num.group(1)] = strip_markup(n.get("contents") or "")
    return bodies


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
    pending = load_pending()

    candidates, errors = collect_candidates()
    cand_by_id = {it["id"]: it for it in candidates}
    for pid, item in pending.items():
        current = cand_by_id.get(pid)
        if current:
            item["title"] = current["title"]
            item["link"] = current["link"]
            item["date"] = current["date"]

    log(
        f"掃到 {len(candidates)} 篇符合條件的公告（Devstream + Twitch Drop 活動），"
        f"pending {len(pending)} 篇"
    )

    new_items = sorted(
        (it for it in candidates if it["id"] not in seen and it["id"] not in pending),
        key=lambda it: (it["date"], it["id"]),
    )
    if not new_items and not pending:
        log("沒有新的公告。")
        if errors:
            log("⚠ 有來源抓取失敗，以非零結束碼回報以便收到通知。")
            sys.exit(1)
        return

    if not DISCORD_WEBHOOK_URL:
        log("⚠ 未設定 DISCORD_WEBHOOK_URL，無法發送通知。")

    current_ids = set(cand_by_id)
    failures = 0
    steam_bodies = None

    def steam_body_for(title):
        nonlocal steam_bodies
        num = DEVSTREAM_NUMBER_PATTERN.search(title)
        if not num:
            return None
        if steam_bodies is None:
            try:
                steam_bodies = fetch_steam_devstream_bodies()
            except Exception as e:
                log(f"⚠ Steam 內文查詢失敗（{e}），下輪重試")
                steam_bodies = {}
        return steam_bodies.get(num.group(1))

    work = [dict(it, _pending=False) for it in new_items]
    for item in pending.values():
        work.append(dict(item, kind=item.get("kind", "devstream"), _pending=True))
    work.sort(key=lambda it: (it["date"], it["id"]))

    now = time.time()
    try:
        for it in work:
            cid = it["id"]
            kind = it["kind"]
            tag = "（pending 重試）" if it.get("_pending") else ""
            log(f"新公告[{kind}]{tag}：{it['title']}（id={cid}）")

            if not DISCORD_WEBHOOK_URL:
                # 不標記，等設好 webhook 後仍會補送；pending 維持原狀
                log("  · 未設 webhook，保留待設定後再通知")
                continue

            if kind == "devstream":
                has_number = DEVSTREAM_NUMBER_PATTERN.search(it["title"]) is not None
                body = steam_body_for(it["title"]) if has_number else None
                if body is None and has_number:
                    first_seen = float(it.get("first_seen") or now)
                    deadline = float(it.get("deadline") or (first_seen + PENDING_MAX_AGE_SECONDS))
                    if now < deadline:
                        pending[cid] = {
                            "id": cid,
                            "kind": kind,
                            "title": it["title"],
                            "link": it["link"],
                            "date": it["date"],
                            "first_seen": first_seen,
                            "deadline": deadline,
                        }
                        left_min = max(0, int((deadline - now) // 60))
                        log(f"  · Steam 尚未有對應內文，暫存 pending 下輪重試（剩約 {left_min} 分鐘）")
                        continue
                    log("  · 等待 Steam 內文已超過時限，改用無法判斷發送")
                status, lines = classify_drop(body or "")
            else:
                status, lines = "unknown", []

            try:
                send_discord(build_message(it["title"], it["link"], status, lines, kind))
                log(f"  · 已發送 Discord（{kind}/{status}）")
            except Exception as e:
                failures += 1
                log(f"  · {SEND_ATTEMPTS} 次都失敗，放棄這篇：{e}")
            seen.add(cid)
            pending.pop(cid, None)
    finally:
        # 只留目前仍是候選的 ID；放 finally 確保中途出錯也寫回進度
        save_seen(seen & current_ids)
        save_pending(pending)

    log("完成。")
    if failures:
        log(f"⚠ 有 {failures} 篇發送失敗（已放棄），以非零結束碼回報以便收到通知。")
        sys.exit(1)
    if errors:
        log("⚠ 有來源抓取失敗（已用其他來源繼續），以非零結束碼回報以便收到通知。")
        sys.exit(1)


if __name__ == "__main__":
    main()
