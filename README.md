# tw-aqi-bot

串接環境部開放資料的臺灣即時空氣品質查詢 Telegram 機器人（`@tw_aqi_helper_bot`）。

## 功能簡介

- 查詢全臺 22 縣市與 84 座測站即時 AQI、PM2.5、PM10、O3、NO2 等數據，並自動畫出統計圖表
- 可單獨選取不同污染物（PM2.5、PM10、O3、NO2、SO2、CO）查看全臺排行或單一縣市各測站圖表（`/pollutant`）
- 支援點選分區選單或直接輸入縣市／測站名稱（自動處理「台／臺」）
- 傳送 GPS 定位，利用 Haversine 公式計算距離並找出最近的 3 座測站
- 雙城空品比較（`/compare` 或輸入 `台北 vs 高雄`，也可直接用按鈕選縣市）
- 依即時空品與風速提供運動、曬衣、過敏、開窗等生活建議
- 全臺 22 縣市平均總覽（`/overview`）、紅黑榜（`/rank`）、個人關注清單（`/fav`）
- 支援自訂每週固定星期與時間的自動空品推播通知（`/notify`）
- 內建開源大模型 AI 問答與連續對話功能（`/ask`、`/chat`，結合即時環境部空品數據）
- 內建空品分級標準、6 大污染物與防護建議小百科（`/guide`）
- 管理員統計、自動巡檢與維護工具（`/admin`、`/stats`、`/trend`、`/export_stats`、`/test_alert`、`/send_logs`、`/restart` 等，支援異常告警與每 6 小時 Email 日誌匯總，需設定 `ADMIN_USER_ID`）

## 系統架構

```mermaid
flowchart LR
    U["使用者 (Telegram)"] <-->|"HTTPS Webhook"| TG["Telegram Bot API"]
    TG <-->|"POST /webhook + Secret Token"| R["Render Web Service (Docker)"]
    R <-->|"aqx_p_432 (60s 快取)"| MOENV["環境部開放資料平臺"]
    R <-->|"重啟自動備份還原"| GIST["GitHub Secret Gist"]
    UR["UptimeRobot (每 5 分鐘)"] -->|"GET / 健康檢查"| R
```

## 檔案說明

```text
tw-aqi-bot/
├── bot.py            # Telegram 機器人主程式（支援 Webhook / Polling）
├── aqi_api.py        # 環境部 API 串接、快取與資料整理
├── chart.py          # Matplotlib 繪圖
├── analyze.py        # pandas 資料分析腳本
├── storage.py        # 關注縣市儲存
├── stats.py          # 管理員匿名使用統計
├── scheduler.py      # 每週定時通知排程
├── cloud_sync.py     # GitHub Secret Gist 自動備份還原
├── ai_chat.py        # 開源大模型（OpenAI 相容 API）對話模組
├── monitor.py        # 背景健康巡檢與 Telegram／Email 異常告警
├── test_stats.py     # 單元測試
├── PYTHON_SYNTAX.md  # 專案使用的 Python 語法一覽
├── requirements.txt  # Python 套件清單
├── Dockerfile        # 雲端部署設定（含 Noto CJK 中文字型）
└── .env.example      # 環境變數範本
```

## 前置準備：申請金鑰

1. **申請環境部開放資料 API Key（`MOENV_API_KEY`）**
   - 前往 [環境部環境資料開放平臺](https://data.moenv.gov.tw/) 註冊並登入會員。
   - 進入右上角「會員中心」申請免費 API Key，複製該組金鑰備用（本專案呼叫的是每小時更新的即時空品資料集 `aqx_p_432`）。
2. **透過 BotFather 建立機器人（`TELEGRAM_TOKEN`）**
   - 在 Telegram 搜尋官方的 [@BotFather](https://t.me/BotFather)，輸入 `/newbot` 依指示設定名稱與帳號。
   - 建立完成後複製系統提供的 HTTP API Token（若忘記可隨時輸入 `/mybots` 查看）。

## 雲端 24 小時部署紀錄（Render + UptimeRobot）

本專案全程以雲端部署方式示範與運作（未於本機電腦長期執行），透過 GitHub 連動 Render 自動建置 Docker 容器：

1. **建立 Render Web Service**
   - 登入 [Render](https://render.com/) 後點選 **New → Web Service**（注意：Background Worker 為付費方案，只有 **Web Service** 提供 Free 方案）。
   - 連結此 GitHub 倉庫，Runtime 選擇 **Docker**（會自動使用專案內的 `Dockerfile` 並安裝 `fonts-noto-cjk`，避免雲端畫圖中文變方塊），Instance Type 選 **Free（$0/month）**。
   - **信用卡驗證說明**：Render 新帳號在啟用免費方案時會要求填寫信用卡號作為防濫用驗證，銀行端可能會出現一筆約 1 美元的「暫時預授權／圈存」，確認卡片有效後系統不會真的請款，數個工作天後會自動解除並退回額度；驗證完若擔心盜刷也可以直接關閉卡片的海外交易功能，不影響免費方案運作。

     <img src="assets/render_preauth.png" width="300" alt="Render 1 美元預授權驗證紀錄（已遮蔽敏感資訊）">
2. **設定環境變數**
   - 在 Render 的 **Environment Variables** 新增 `MOENV_API_KEY` 與 `TELEGRAM_TOKEN`。
   - 若要啟用管理員指令，部署後先傳 `/myid` 給機器人查出自己的數字 ID，再新增 `ADMIN_USER_ID`（需要多位管理員可直接新增 `ADMIN_USER_ID_2`、`ADMIN_USER_ID_3`…）。
   - 若要在免費版重啟後自動保留關注清單、統計與定時通知，可建立一個 GitHub Secret Gist 並新增 `GIST_ID` 與 `GIST_TOKEN`（僅需勾選 `gist` 權限），機器人開機時會自動還原資料。
   - 若要啟用 AI 問答，到 [Groq Console](https://console.groq.com/) 申請免費 API Key 後新增 `LLM_API_KEY`（`LLM_BASE_URL`、`LLM_MODEL` 可不填，預設使用 Groq 的 `openai/gpt-oss-120b`）。
3. **Webhook 模式與防休眠設定**
   - 初期使用 Polling 模式在 Render 免費版上容易遇到部署切換衝突或連線停擺，因此程式會自動偵測 Render 提供的 `RENDER_EXTERNAL_URL` 切換成 **Webhook 模式**（搭配 `X-Telegram-Bot-Api-Secret-Token` 驗證）。
   - Render 免費版連續 15 分鐘沒有 HTTP 請求會自動休眠；若休眠後有使用者傳訊，Webhook 會自動觸發喚醒，但首次冷啟動約需等待 **30～50 秒**，醒來後即恢復秒回。若希望隨時都能立即回應，可搭配免費免卡的 [UptimeRobot](https://uptimerobot.com/) 建立一個 `HTTP(s)` 監控，設定每 5 分鐘請求一次 Render 網址即可避免進入休眠、維持 24 小時在線。

## 隱私與資料安全

本專案以「最小資料蒐集」為原則保護使用者隱私：

- **不記錄個資與對話內容**：不會儲存使用者的姓名、Telegram 帳號（username）、手機號碼或任何輸入的訊息文字。
- **AI 問答例外說明**：使用 `/ask`、`/chat` 時，提問內容會傳送給第三方模型服務（預設 Groq）產生回覆；連續對話的上下文只暫存在記憶體，結束對話或重啟後即清除，不會寫入檔案。
- **GPS 定位即用即丟**：傳送的經緯度僅在記憶體中即時以 Haversine 公式計算與測站的距離，計算完即釋放，不會寫入檔案或留存歷史軌跡。
- **匿名使用統計**：僅紀錄匿名的數字 `user_id` 與縣市查詢次數作為系統統計與關注清單使用，無法對應到真實身分。
- **金鑰與連線保護**：所有 API Key、Bot Token 與管理員設定皆透過環境變數管理，不留存於程式碼；雲端 Webhook 全程透過 HTTPS 傳輸，並驗證 `X-Telegram-Bot-Api-Secret-Token` 防止偽造請求。

## 資料來源與第三方服務參考

- **環境部環境資料開放平臺**：[即時空氣品質指標 `aqx_p_432`](https://data.moenv.gov.tw/)（即時空品測站資料來源與免費 API Key 申請）
- **Telegram BotFather / Bot API**：[@BotFather](https://t.me/BotFather)（申請與管理機器人 Token）與 [Telegram Bot API](https://core.telegram.org/bots/api)（機器人介面與 Webhook 串接）
- **Render**：[Render](https://render.com/)（雲端 Docker 容器部署與 HTTPS 託管）
- **UptimeRobot**：[UptimeRobot](https://uptimerobot.com/)（定時健康檢查與防休眠監控）
- **專案語法對照**：[PYTHON_SYNTAX.md](PYTHON_SYNTAX.md)（整理本專案使用的 Python 語法與用途，供閱讀原始碼與自行架設參考）
