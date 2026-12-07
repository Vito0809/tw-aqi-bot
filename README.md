# 🌏 臺灣空品專業監測 Telegram 機器人（@tw_aqi_helper_bot）

結合 **環境部環境資料開放平臺（`aqx_p_432`）**、**氣象擴散判讀**、**生活情境 5 星決策指數** 與 **深色科技儀表板圖表** 的 Telegram 即時空氣品質監測機器人。

---

## ✨ 主要特色

- **🎛️ 免打字互動選單**：依「北部／中部／南部／東部與離島」快速點選全臺 22 縣市，並支援縣市／測站名稱直接輸入（自動處理「台／臺」差異）。
- **📊 深色 3 合 1 儀表板圖表**：每次查詢即時繪製 AQI（依環境部官方 6 級著色＋全臺平均虛線）、PM2.5 與區域 4 大污染物（PM2.5 / PM10 / O₃ / NO₂）對比圖。
- **📡 GPS 定位找最近測站**：使用 Haversine 球面距離公式計算使用者與全臺 84 座國家級測站距離，回傳最近 3 座測站。
- **⚔️ 雙城空品 PK**：輸入 `台北 vs 高雄` 或 `/compare 台北 台中`，產出 5 項污染物雙色群組對比圖與勝出評語。
- **🧭 生活情境 5 星決策**：依 AQI、PM2.5、PM10、O₃、NO₂、風速綜合評分「戶外運動／陽台曬衣／過敏友善／開窗通風」。
- **🗺️ 全臺總覽與紅黑榜**：`/overview` 查看全臺 22 縣市平均 AQI 排行圖；`/rank` 查看空氣最佳／最差 Top 5。
- **⭐ 個人關注清單**：收藏常用縣市（`/fav`），一鍵掌握多地空品。
- **🛡️ 5 層逾時容錯設計**：60 秒快取、連線/讀取分離逾時與重試、API 異常時過期快取降級（Stale-While-Error）、`asyncio.to_thread` 非同步防阻塞、圖片上傳逾時降級純文字。

---

## 📁 專案結構

```text
tw_aqi_bot/
├── bot.py            # Telegram 機器人主程式（Polling 模式、指令與互動按鈕）
├── aqi_api.py        # 環境部 API 串接、快取容錯、GPS 距離、氣象與生活指數分析
├── chart.py          # Matplotlib 深色儀表板、雙城 PK、全臺總覽與紅黑榜圖表
├── analyze.py        # pandas 歷史／即時資料清理、groupby 統計與靜態分析圖表
├── storage.py        # 個人關注縣市輕量本機儲存（支援 DATA_DIR）
├── stats.py          # 管理員匿名使用統計（/stats、/myid，支援 UTC+8 與 DATA_DIR）
├── requirements.txt  # Python 套件清單
├── Dockerfile        # 雲端部署用映像檔（內建 Noto Sans CJK 中文字型）
├── Procfile          # Railway / Render Worker 啟動設定
└── .env.example      # 環境變數範本（實際金鑰請放 .env，勿上傳）
```

---

## 🚀 本機執行

1. 安裝套件：
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. 複製 `.env.example` 為 `.env` 並填入兩組金鑰：
   ```env
   MOENV_API_KEY=你的環境部APIKey
   TELEGRAM_TOKEN=你的TelegramBotToken
   ADMIN_USER_ID=你的TelegramUserID
   ```
3. 啟動機器人：
   ```bash
   python bot.py
   ```
4. 執行資料分析（產生統計 CSV 與圖表）：
   ```bash
   python analyze.py
   # 或分析歷史 CSV：
   python analyze.py history.csv
   ```

---

## ☁️ 雲端 24 小時部署（Railway / Render / Hugging Face Spaces）

本專案已內建 `Dockerfile`（預裝 `fonts-noto-cjk` 確保雲端圖表中文不亂碼）：

1. 將此專案推送到你的 GitHub 倉庫。
2. 在 **Render**（Web Service / Docker）或 **Railway** 選擇 **Deploy from GitHub repo**。
3. 平台會自動偵測 `Dockerfile` 建置並執行 `python bot.py`。
4. 在平台的 **Variables / Environment** 設定環境變數：
   - `MOENV_API_KEY`（必填）
   - `TELEGRAM_TOKEN`（必填）
   - `ADMIN_USER_ID`（選填，傳 `/myid` 給機器人即可查出，設定後可用 `/stats` 查看管理員儀表板）
   - `DATA_DIR`（選填，若平台有掛載持久化 Volume 可填入路徑如 `/data`）
5. 部署完成即可全天候 24 小時在線運作。

---

## 📄 資料來源

- 環境部環境資料開放平臺：[即時空氣品質指標 `aqx_p_432`](https://data.moenv.gov.tw/)（全臺 84 座國家級測站，每小時更新）
