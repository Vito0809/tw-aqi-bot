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

## 本機執行

1. 安裝套件：
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. 複製 `.env.example` 為 `.env`，填入環境部 API Key 與 Telegram Bot Token：
   ```env
   MOENV_API_KEY=你的環境部APIKey
   TELEGRAM_TOKEN=你的TelegramBotToken
   ADMIN_USER_ID=你的TelegramUserID
   ```
3. 啟動機器人：
   ```bash
   python bot.py
   ```

## 雲端部署（Render）

1. 在 Render 建立 **Web Service**（Runtime 選 **Docker**），連結此倉庫。
2. 在 Environment Variables 設定 `MOENV_API_KEY`、`TELEGRAM_TOKEN`（管理員功能可再加 `ADMIN_USER_ID`，多位管理員可用 `ADMIN_USER_ID_2`…）。
3. 部署完成後程式會自動偵測 `RENDER_EXTERNAL_URL` 切換為 Webhook 模式運行。

## 資料來源與第三方服務參考

- **環境部環境資料開放平臺**：[即時空氣品質指標 `aqx_p_432`](https://data.moenv.gov.tw/)（即時空品測站資料來源）
- **Telegram BotFather / Bot API**：[@BotFather](https://t.me/BotFather)（申請與管理機器人 Token）與 [Telegram Bot API](https://core.telegram.org/bots/api)（機器人介面與 Webhook 串接）
- **Render**：[Render](https://render.com/)（雲端 Docker 容器部署與 HTTPS 託管）
- **UptimeRobot**：[UptimeRobot](https://uptimerobot.com/)（定時健康檢查與防休眠監控）
