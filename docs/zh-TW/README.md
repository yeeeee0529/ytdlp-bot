# yt-dlp Bot — 營運手冊（繁體中文）

## 概要

自架 Telegram / Discord 媒體下載機器人。使用者提交公開 HTTP(S) 網址；服務產出影片（MOV/MP4/MKV/WEBM）或 MP3（或播放清單 ZIP）、回報進度、支援取消與狀態查詢，在平台上傳上限內直接上傳，否則簽發可重複使用的範圍下載連結。

## 需求

- 具備 Docker 與 Docker Compose 的 Linux 主機
- 開發需 CPython 3.13 與 [uv](https://github.com/astral-sh/uv)
- FFmpeg / ffprobe、Deno 與 yt-dlp EJS challenge solver（部署映像已內建）
- 由營運者依主機磁碟選擇 `capacity_bytes`

## 開發快速開始

```bash
uv sync --all-extras --frozen
uv run ruff format --check
uv run ruff check
uv run pyright
uv run pytest
```

## 設定

將 `config.example.toml` 複製到安全路徑。密鑰僅透過：

- `env:變數名稱`
- `file:/run/secrets/...`

重點：

- `storage.capacity_bytes` — 必須由營運者設定（範例值僅供示意）
- 容量不足時會先清除過期成品，再依 `ready_at` 最舊優先回收未在 HTTP 串流／平台上傳中的成品；仍不足才拒絕新預約
- `artifacts.public_base_url` — HTTPS，不可含 query/fragment/結尾斜線
- `artifacts.signing_secret_ref` — 至少 32 位元組熵
- 選用的 `media.cookie_file_ref` — 指向營運者管理之 Netscape 格式 Cookie
  檔案的絕對 `file:` reference
- `media.default_video_format` — `/ytdl` 未指定格式時的影片容器（預設 `mov`）
- 至少啟用一個平台並提供 token
- 靜態 `access.administrators` 無法透過聊天指令變更

### 選用的登入媒體支援

若要讓 yt-dlp 使用營運者管理的登入 session，請將 Netscape 格式 Cookie
檔案放入既有的唯讀 secrets 掛載：

```text
secrets/youtube_cookies.txt
```

在主機上設定嚴格的檔案權限，再於 `config.toml` 啟用：

```toml
[media]
cookie_file_ref = "file:/run/secrets/youtube_cookies.txt"
```

系統只接受絕對 `file:` reference。Cookie 內容不會載入
`EffectiveConfig`、送入 worker protocol、開放聊天指令設定，或出現在啟動
摘要中；worker 只接收 Cookie 檔案路徑，並由 yt-dlp 在處理工作時開啟該
唯讀檔案。yt-dlp 的 Cookie jar 回寫功能已停用；更新或輪替掛載檔案時應
採用受控部署流程。

下載會先嘗試不帶 Cookie 的匿名模式。只有 yt-dlp 明確判定來源需要登入
時，才會驗證並使用營運者 Cookie 檔案重試一次。這可降低帳號 session
使用量，並避免公開媒體受到登入專用 YouTube client 的格式限制。部署映像
包含 yt-dlp 官方建議的 Deno runtime 與版本相容的 `yt-dlp-ejs`，以處理
YouTube JavaScript challenge；更新 yt-dlp 時應一併更新並重新鎖定這些
元件。

請使用權限最小化的專用帳號。所有獲授權的 Bot 使用者都可能間接使用該
帳號的媒體權益，大量下載也可能造成帳號受限。若 session 疑似外洩，請
立即撤銷或輪替 Cookie 檔案。Cookies 可改善需要帳號權限的內容，但無法
讓已刪除、無權存取、受 DRM 保護或本身不可用的媒體變得可下載。

#### 使用瀏覽器建立 YouTube Cookie 檔

選用的主機端工具可建立 Netscape Cookie 檔；它不會開啟日常瀏覽器
profile，也不會要求輸入帳號密碼：

```bash
uv sync --extra login
uv run ytdlp-youtube-login
```

使用 Chrome、Edge 或 Brave 時，工具會先用全新的暫存 profile 啟動一般
瀏覽器程序，此階段不帶自動化或 remote-debugging 參數。請自行完成
Google / YouTube 登入；若網站要求 CAPTCHA 或 2FA，也由你在瀏覽器內手動
完成。確認登入後回到終端機按 Enter，工具會關閉瀏覽器，再以僅綁定
loopback 的 CDP endpoint 短暫重開同一個暫存 profile，只匯出 Google /
YouTube Cookies，以原子操作將 `secrets/youtube_cookies.txt` 寫成 `0600`
權限，最後移除暫存 profile。

常用選項：

```bash
uv run ytdlp-youtube-login --browser chrome
uv run ytdlp-youtube-login --output secrets/youtube_cookies.txt --timeout 900
```

可指定的瀏覽器為 `chrome`、`edge`、`brave`、`firefox`。Firefox 是最後
手段的 Playwright fallback，Google 可能拒絕自動化 Firefox 的登入；需要
時請先安裝瀏覽器執行檔：

```bash
uv run playwright install firefox
uv run ytdlp-youtube-login --browser firefox
```

工具不會自動輸入憑證、處理 CAPTCHA 或繞過 2FA。請只在受信任的營運者
工作站執行；複製或掛載前先確認輸出位置，並在 session 過期或疑似外洩時
重新產生 Cookie 檔。

## 部署

```bash
docker compose config
docker compose build
# 啟動前將密鑰檔放入 ./secrets
docker compose up -d
```

健康檢查：私有 `/healthz`、`/readyz`。公開下載僅提供 `/v1/artifacts/{id}/{name}`。

## 安全

- 必須強制控制出口網路；僅 URL 驗證不足。
- 日誌不得出現 bot token、簽章密鑰、完整 bearer URL 或敏感來源 URL 元件。
- 登入 Cookie 檔案應視同帳號憑證：不得提交版本控制、寫入映像，或設為
  world-writable。
- 應用程式以非 root、唯讀根檔案系統期望執行。

## 告警與操作手冊

| 訊號 | 意義 | 操作 |
| --- | --- | --- |
| `/readyz` 未就緒 | 拒絕接單 | 檢查 recovery/egress/storage 日誌與設定 |
| 容量拒絕增加 | 儲存逼近上限且無可回收成品（或皆有 active lease） | 調高 `capacity_bytes`、清磁碟，或等待下載中的連結結束後再試 |
| cleanup 錯誤 | 刪除重試卡住 | 檢查檔案權限與 artifact lease |
| worker 啟動失敗 | 媒體管線異常 | 確認映像內 FFmpeg/yt-dlp；CI 才使用 fixture mode |
| `SOURCE_ACCESS_DENIED`／HTTP 401 或 403 | 來源拒絕媒體請求；可能與過期的 yt-dlp player client、出口 IP 信譽、VPN／proxy 或來源端限流有關 | 先使用目前 lockfile 重建映像並以受控公開網址重試；若持續發生，再檢查出口網路、proxy 與 IP 條件 |

備份：停止寫入後複製 `state/` 下 SQLite 與 WAL/SHM，以及 `data/artifacts/`。還原至空 volume 後再啟動。

升級：拉取或重建映像、執行 `docker compose up -d --force-recreate`、確認 `/readyz`、核對執行中映像的 yt-dlp 版本，再執行受控即時煙霧測試。

## 即時煙霧測試（手動）

需真實憑證（不納入例行 CI）：於兩平台送出 `/ytdl`、`/ytmp3`，驗證進度、取消、狀態、上限內上傳、上限外簽章連結與重啟對帳。

發行驗收：決定性閘道見 `.github/workflows/ci.yml`；本地 agent 現況見 `doc/current_progress.md`；歷史 AC 勾選帳本見 `doc/archive/tasks/progress.md`（已封存，非未完成工作）。
