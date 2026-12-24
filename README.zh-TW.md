[English](README.md) | 繁體中文

# Warframe Devstream & Drops Notifier

定時檢查 Warframe 官方公告來源，有新的 **Devstream** 或 **Twitch Drop 活動**公告就發一則 Discord 通知。

只用 Python 標準庫，無需安裝套件，跑在 GitHub Actions 上。

> Discord 訊息是繁體中文。要改語言就改 `main.py` 的 `build_message`。

## 運作方式

每次排程觸發 `main.py`：

1. 抓官方 WorldState `Events`（`https://api.warframe.com/cdn/worldState.php`，官方端點失敗時退回 `api.warframestat.us/pc/news`）。官方端點的 WAF 會對雲端／GitHub runner IP 回 403，所以 workflow 會先起 Cloudflare WARP proxy 容器並透過 `WORLDSTATE_PROXY` 傳給程式；WARP 起不來時只記警告，仍會退回 mirror。這是 DE 的遊戲內新聞，會收錄「Coming Soon: Devstream #N」公告與 Twitch Drop 活動，且都連到論壇 topic。
2. 只取最近 30 天的公告，**依標題**篩選，並用連結裡的論壇 topic ID 去重：
   - 先排除每週例行的**週播表**（標題同時含 `stream` 與 `schedule`，例如 `Community Stream Schedule`、`Community Stream & Twitch Drop Schedule`）。
   - 標題含 `Devstream` → 視為 **Devstream 公告**。
   - 標題含 `Twitch Drops` / `Drops Campaign` → 視為 **Twitch Drop 活動公告**。
3. 每篇新公告都發一則 Discord 通知：
   - 🎮 **Devstream**：用標題的 `Devstream #N` 去官方 Steam Community Announcement 查同一場公告的內文，據此標註 drop 狀態（🎁 偵測到 Twitch Drop／❌ 公告說沒有／❓ 無法判斷）。WorldState 與 Steam 不是同時發布，若當下 Steam 還沒有這篇公告，會先存進 `pending.json`（在 `state` 分支）下輪重試，最多等 24 小時後改用 ❓ 發送，確保不會漏推。Steam 只用來查內文，不決定要不要發、也不產生 `seen` ID。
   - 📣 **Twitch Drop 活動**：直接通知並附原文連結，不解析內文。

### 為什麼用「標題」判斷，而不是看內文？

週播表的內文幾乎每篇都會提到 Twitch Drops（介紹本週哪些直播開了 drops、怎麼綁定帳號），所以**用內文判斷會把週播表全部誤判成掉寶活動**。相對地，標題非常乾淨：實測抓了 255 篇歷史文章，其中 165 篇週播表**沒有任何一篇**標題含 `Twitch Drops`。所以「標題決定要不要發、內文只負責標註」是最不會出錯的設計。

Twitch Drop 活動公告之所以不解析「獎勵與時間」：DE 歷年的公告模板換過好幾種、標題與內文都寫得很隨便，硬解極易出錯，因此只通知並導流到原文。

## 為什麼不用論壇 RSS / Steam？

2026 年 12 月起 Warframe 論壇對所有路徑（包含 `.xml` RSS）都套上 Cloudflare `managed` 驗證（HTTP 403）。純 HTTP 客戶端只會拿到驗證頁；用瀏覽器自動化（Xvfb 有頭 Chrome + Patchright + Cloudflare WARP proxy）只能間歇成功，WARP 出口碰到互動式 Turnstile 時反覆驗證失敗。因此改看 DE 官方的 WorldState `Events`：它是普通 JSON API，本身就收錄同樣的「Coming Soon: Devstream」公告與 Twitch Drop 活動（附論壇連結），去重 ID 跟舊的 `seen.json` 同一套。Steam 公告不當公告來源（避免重複發送與第二套 ID 空間），只用來查 Devstream 公告內文以標註 drop。

## 狀態與心跳（state 分支）

去重用的 `seen.json` 與重試佇列 `pending.json` 存在獨立的 `state` 分支，`main` 只放程式碼。每次跑先從 `state` 取回這兩個檔案，跑完連同心跳 `last_run.txt` commit 回去。

「偵測到新公告」的 commit 會保留下來，形成一份變更紀錄（時間戳可拿來看公告頻率）；純心跳的 commit 則用 force-push 滾動、不累積。所以 state 分支大致就是所有真變更 commit，加最多一個尾端心跳。

心跳是為了避開 GitHub「排程 60 天無活動自動停用」：新公告約月頻才更新 `seen.json`，活動太稀疏，所以每次跑都 commit 一次讓 repo 保持活動。commit message 會標明這次是真更新還是心跳。

`seen.json` 寫回時只保留目前在 30 天候選名單裡的 ID，過期的舊公告就丟掉，檔案不會無限長大。

## 部署

1. Fork 這個 repo。
2. 建 Discord webhook：頻道 → 編輯頻道 → 整合 → Webhook → 複製網址。
3. repo 設 secret `DISCORD_WEBHOOK_URL`：Settings → Secrets and variables → Actions。
4. 到 Actions 分頁啟用 workflow（fork 的 repo 排程預設停用，需手動 Enable）。

第一次跑會把最近 30 天內符合條件的公告全部推一次，順便確認運作正常；之後只推新公告。排程頻率在 `.github/workflows/check.yml` 的 `cron`。想重置已看過紀錄就刪掉 `state` 分支，下次跑會重建。

## 發送失敗

發送 Discord 最多重試 3 次，都失敗就放棄該篇、不再重試，並以非零碼結束讓該次 run 標記失敗、寄信通知你。單篇失敗不影響其他篇，已處理的進度照樣寫回。

## 本機測試

```bash
# 沒有 seen.json 時，會把最近 30 天內所有要追蹤的公告視為新公告
python3 main.py

# 不設 DISCORD_WEBHOOK_URL 只印偵測狀態、不發送；要實際發送就 export：
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
python3 main.py
```

| 環境變數 | 說明 |
|---|---|
| `DISCORD_WEBHOOK_URL` | 未設定則只印 log 不發送 |
| `SEEN_PATH` | `seen.json` 路徑，預設為程式同目錄 |
| `PENDING_PATH` | `pending.json` 路徑，預設為程式同目錄 |
| `WORLDSTATE_PROXY` | 可選的官方 worldState 請求 HTTP proxy（workflow 透過 WARP 設為 `http://127.0.0.1:1080`） |

## 已知限制

WorldState `Events` 只有標題與連結、沒有公告內文；Devstream 的 drop 標註來自對應的 Steam 官方公告內文。若 Steam 還沒發布，通知會先暫存在 `pending.json`（最多等 24 小時，逾時就用 ❓ 發送）；若 Steam 一直找不到對應公告，也會以 ❓ 發送而不是跳過。Twitch Drop 活動公告則一律只通知 + 附連結，不嘗試解析獎勵與時間。若 DE 某天沒把某個公告放進 WorldState `Events`，該公告就會漏掉；論壇 RSS 因 Cloudflare 已不再使用。
