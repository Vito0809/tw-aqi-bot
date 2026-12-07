# tw-aqi-bot

串接環境部開放資料的臺灣即時空氣品質查詢 Telegram 機器人（`@tw_aqi_helper_bot`）。

## 功能簡介

- 查詢全臺 22 縣市與 84 座測站即時 AQI、PM2.5、PM10、O3、NO2 等數據，並自動畫出統計圖表
- 支援點選分區選單或直接輸入縣市／測站名稱（自動處理「台／臺」）
- 傳送 GPS 定位，利用 Haversine 公式計算距離並找出最近的 3 座測站
- 雙城空品比較（`/compare` 或輸入 `台北 vs 高雄`，也可直接用按鈕選縣市）
- 依即時空品與風速提供運動、曬衣、過敏、開窗等生活建議
- 全臺 22 縣市平均總覽（`/overview`）、紅黑榜（`/rank`）、個人關注清單（`/fav`）
- 管理員統計與維護工具（`/admin`、`/stats`、`/trend`、`/export_stats`、`/restart` 等，需設定 `ADMIN_USER_ID`）

## 檔案說明

```text
tw-aqi-bot/
├── bot.py            # Telegram 機器人主程式（支援 Webhook / Polling）
├── aqi_api.py        # 環境部 API 串接、快取與資料整理
├── chart.py          # Matplotlib 繪圖
├── analyze.py        # pandas 資料分析腳本
├── storage.py        # 關注縣市儲存
├── stats.py          # 管理員匿名使用統計
├── test_stats.py     # 單元測試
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

## 本機執行

1. 建立虛擬環境並安裝套件：
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. 複製 `.env.example` 為 `.env`，填入上述兩組金鑰：
   ```env
   MOENV_API_KEY=你的環境部APIKey
   TELEGRAM_TOKEN=你的TelegramBotToken
   ADMIN_USER_ID=你的TelegramUserID
   ```
3. 啟動機器人：
   ```bash
   python bot.py
   ```

## 雲端 24 小時部署紀錄（Render + UptimeRobot）

1. **建立 Render Web Service**
   - 登入 [Render](https://render.com/) 後點選 **New → Web Service**（注意：Background Worker 為付費方案，只有 **Web Service** 提供 Free 方案）。
   - 連結此 GitHub 倉庫，Runtime 選擇 **Docker**（會自動使用專案內的 `Dockerfile` 並安裝 `fonts-noto-cjk`，避免雲端畫圖中文變方塊），Instance Type 選 **Free（$0/month）**。
   - **信用卡驗證說明**：Render 新帳號在啟用免費方案時會要求填寫信用卡號作為防濫用驗證，銀行端可能會出現一筆約 1 美元的「暫時預授權／圈存」，確認卡片有效後系統不會真的請款，數個工作天後會自動解除並退回額度；驗證完若擔心盜刷也可以直接關閉卡片的海外交易功能，不影響免費方案運作。
2. **設定環境變數**
   - 在 Render 的 **Environment Variables** 新增 `MOENV_API_KEY` 與 `TELEGRAM_TOKEN`。
   - 若要啟用管理員指令，部署後先傳 `/myid` 給機器人查出自己的數字 ID，再新增 `ADMIN_USER_ID`（需要多位管理員可直接新增 `ADMIN_USER_ID_2`、`ADMIN_USER_ID_3`…）。
3. **Webhook 模式與防休眠設定**
   - 初期使用 Polling 模式在 Render 免費版上容易遇到部署切換衝突或連線停擺，因此程式會自動偵測 Render 提供的 `RENDER_EXTERNAL_URL` 切換成 **Webhook 模式**（搭配 `X-Telegram-Bot-Api-Secret-Token` 驗證）。
   - Render 免費版連續 15 分鐘沒有 HTTP 請求會自動休眠，因此搭配免費免卡的 [UptimeRobot](https://uptimerobot.com/) 建立一個 `HTTP(s)` 監控，設定每 5 分鐘請求一次 Render 網址即可維持 24 小時在線。

## 資料來源與第三方服務參考

- **環境部環境資料開放平臺**：[即時空氣品質指標 `aqx_p_432`](https://data.moenv.gov.tw/)（即時空品測站資料來源與免費 API Key 申請）
- **Telegram BotFather / Bot API**：[@BotFather](https://t.me/BotFather)（申請與管理機器人 Token）與 [Telegram Bot API](https://core.telegram.org/bots/api)（機器人介面與 Webhook 串接）
- **Render**：[Render](https://render.com/)（雲端 Docker 容器部署與 HTTPS 託管）
- **UptimeRobot**：[UptimeRobot](https://uptimerobot.com/)（定時健康檢查與防休眠監控）
