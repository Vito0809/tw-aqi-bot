# 臺灣即時空氣品質 Telegram 機器人（@tw_aqi_helper_bot）

串接環境部開放資料平臺（`aqx_p_432`）的即時空氣品質查詢、視覺化圖表、每週定時推播、開源大模型問答與全系統自癒監控機器人，以 Docker 部署於 Render 24 小時穩定運行。

## 核心功能

- **即時空品與視覺化圖表**：支援依縣市、單一測站或 GPS 定位查詢 AQI、PM2.5、PM10、O3、NO2、SO2、CO 與風速風向，自動產出繁體中文 PNG 圖表（含 `Noto Sans CJK` 字型）。
- **多維度比較與排行**：提供全臺 22 縣市總覽圖（`/overview`）、紅黑榜 Top 5（`/rank`）、雙城 PK（`/compare`）、指定污染物排行（`/pollutant`）與個人關注縣市清單（`/fav`）。
- **每週定時推播**：透過 `/notify` 設定指定星期與時間（UTC+8），由背景排程引擎自動推播空品摘要。
- **開源大模型問答**：支援 `/ask` 單次提問與 `/chat` 連續對話，當問題涉及空氣品質時自動注入對應縣市或測站的即時數據。
- **全系統自動檢測與自我修復（Self-Healing）**：背景巡檢與執行期錯誤攔截涵蓋環境部 API、AI 模型、容器資料檔、Gist 雲端同步、Telegram Webhook 與背景工作迴圈。

## 系統架構與檔案說明

```text
tw-aqi-bot/
├── bot.py            # Telegram 機器人主程式、Webhook 入口、使用者查詢與背景巡檢迴圈
├── keyboards.py      # 所有 Telegram Inline 與 Reply 互動鍵盤選單
├── admin.py          # 管理員總控面板、診斷指令、廣播推播與全系統 7 大模組自癒
├── aqi_api.py        # 環境部 API 串接、記憶體與磁碟快照降級快取、HTML 卡片格式化
├── chart.py          # 繪圖排程介面（子程序渲染＋16MB 記憶體快取上限）
├── chart_render.py   # Matplotlib 實際繪圖實作（縣市、雙城、污染物、總覽、趨勢圖）
├── chart_worker.py   # 單次繪圖子程序（畫完即退出以釋放記憶體）
├── ai_chat.py        # AI 問答、模型熔斷冷卻、健康備援鎖定與主動探測修復
├── monitor.py        # 告警節流派送（Telegram / Resend / SMTP）、日誌緩衝匯總與模型清單檢測
├── cloud_sync.py     # GitHub Gist 雙向備份還原、失敗佇列重試與容器 JSON 損毀自癒
├── scheduler.py      # 每週定時通知、自訂 AQI 閾值主動預警與封鎖用戶自動停用
├── storage.py        # 使用者關注縣市與 AI 對話模式狀態持久化
├── stats.py          # UTC+8 匿名查詢統計、7 日趨勢與 CSV 報表匯出
├── test_stats.py     # 完整自動化單元測試（統計、排程、AI 自癒、全系統自癒）
├── Dockerfile        # Render 輕量非 root Docker 建置檔（含 fonts-noto-cjk）
├── .dockerignore     # 排除測試檔、文件、金鑰與暫存資料避免進入映像檔
├── requirements.txt  # Python 套件相依清單
└── .env.example      # 環境變數範本
```

## 全系統自動檢測與自我修復機制

系統每 30 分鐘執行一次背景巡檢，同時在即時請求與管理員手動觸發 `/heal` 時執行分層自癒：

| 子系統 | 異常情境 | 自動修復策略 |
| --- | --- | --- |
| **環境部 API** (`aqi_api.py`) | 逾時、HTTP 5xx、冷啟動期間 API 斷線 | 最多重試 3 次（指數退避）；若仍失敗自動降級使用記憶體快取或 `<DATA_DIR>/aqi_cache_snapshot.json` 磁碟快照（3 小時內有效） |
| **AI 大模型** (`ai_chat.py` / `monitor.py`) | 429 限流、5xx、逾時、連線中斷、模型下線 | 立即熔斷異常模型（一般錯誤冷卻 10 分鐘、下線／404 冷卻 30 分鐘），切換並鎖定健康備援；主動解析 `/models` 並以 1-token 探測修復，冷卻期滿自動切回主模型；401 金鑰無效立即快速失敗並通知管理員 |
| **容器資料檔** (`cloud_sync.py`) | `favorites.json`、`usage_stats.json`、`schedules.json`、`alerts.json` 截斷損毀或格式錯誤 | 自動隔離損毀檔為 `*.corrupt.<timestamp>`，優先從 GitHub Gist 還原健康備份；若未啟用 Gist 則原子重建乾淨 JSON 結構並重置記憶體快取 |
| **雲端同步** (`cloud_sync.py`) | GitHub Gist 短暫失敗或逾時 | 保留未送出批次不遺失，重新排入佇列並以指數退避自動重試（最多 3 次），巡檢時主動補送殘留佇列 |
| **Telegram 連線與推播** (`bot.py` / `admin.py` / `scheduler.py`) | Webhook 失效或異常、用戶封鎖機器人、Polling 衝突 | 巡檢驗證 `get_webhook_info()` 異常時自動重新註冊 Webhook；推播遇 `Forbidden` 自動停用該用戶失效排程；忽略過期按鈕 `BadRequest`；Polling 連續衝突達上限時自動結束行程交由容器平台重啟 |
| **背景工作迴圈** (`bot.py`) | 排程迴圈或日誌匯總協程意外終止 | Watchdog 偵測協程結束時自動重新建立背景任務，無需整機重啟 |
| **容器記憶體** (`monitor.py` / `admin.py`) | 容器 RSS 接近 Render 512 MB 上限或暫存狀態堆積 | 自動清理逾期暫存狀態與 AI 閒置對話記憶體並觸發 `gc.collect()` 回收；若仍逼近臨界值立即通知管理員 |

## 指令一覽

### 一般使用者指令

| 指令 | 說明 |
| --- | --- |
| `/start`、`/help` | 開啟互動主選單與使用說明 |
| `/overview` | 全臺 22 縣市平均 AQI 總覽圖 |
| `/rank` | 全臺空氣品質最佳與最差 Top 5 排行 |
| `/compare` | 雙城空品對比（亦支援直接輸入「臺北 vs 高雄」） |
| `/pollutant` | 依指定污染物（PM2.5 / PM10 / O3 / NO2 / SO2 / CO）查詢 |
| `/fav` | 查看與管理關注縣市（最多 6 個） |
| `/notify` | 設定每週定時推播空品提醒 |
| `/alert` | 設定縣市或單一測站 AQI 超標主動預警（可自訂 1~500 門檻，支援 `/alert 臺中 101` 快速指令） |
| `/ask 問題` | 向開源 AI 大模型單次提問 |
| `/chat` | 開啟或退出 AI 連續對話模式 |
| `/guide`、`/privacy` | 空品 6 級標準百科與隱私說明 |
| `/myid` | 查詢自己的 Telegram 數字 `user_id` |

### 管理員指令（需設定 `ADMIN_USER_ID`）

| 指令 | 說明 |
| --- | --- |
| `/admin` | 開啟管理員總控面板（支援單鍵操作） |
| `/heal` | 執行全系統 7 大模組主動檢測與自我修復 |
| `/repair_llm` | 單獨執行 AI 大模型主動探測與備援切換 |
| `/health` | 檢視運行模式、快取、AI 狀態、Gist 佇列與背景引擎狀態 |
| `/stats`、`/trend`、`/export_stats` | 使用統計儀表板、近 7 日趨勢圖與 CSV 匯出 |
| `/ping_api`、`/refresh_cache` | 實測環境部 API 延遲、強制清除並刷新快取 |
| `/test_alert`、`/send_logs` | 測試 Telegram / Email 告警通道與立即寄送日誌匯總 |
| `/broadcast 內容`、`/maintenance` | 全體公告推播（含預覽確認）與切換維護模式 |
| `/reset_stats`、`/restart` | 清空統計資料或遠端重啟機器人（均含二次確認） |

## 環境變數設定

完整範本請參考 [`.env.example`](.env.example)：

| 變數名稱 | 必填 | 預設值 | 說明 |
| --- | --- | --- | --- |
| `MOENV_API_KEY` | 是 | 無 | [環境部開放資料平臺](https://data.moenv.gov.tw/) 免費申請的 API Key（資料集 `aqx_p_432`） |
| `TELEGRAM_TOKEN` | 是 | 無 | 向 [@BotFather](https://t.me/BotFather) 申請的 Bot Token |
| `ADMIN_USER_ID` | 否 | 無 | 管理員數字 ID（可逗號分隔或新增 `ADMIN_USER_ID_2` 等） |
| `DATA_DIR` | 否 | 程式目錄 | 容器內資料檔與磁碟快照存放目錄 |
| `WEBHOOK_URL` | 否 | 自動偵測 | HTTPS 公開網址；於 Render 上會自動讀取 `RENDER_EXTERNAL_URL` 切換 Webhook 模式 |
| `GIST_ID`、`GIST_TOKEN` | 否 | 無 | GitHub Secret Gist ID 與具備 `gist` 權限的 Token，用於重啟還原與損毀自癒 |
| `LLM_API_KEY` | 否 | 無 | OpenAI 相容大模型金鑰（預設推薦 [Groq](https://console.groq.com/) 免費層） |
| `LLM_BASE_URL` | 否 | `https://api.groq.com/openai/v1` | 大模型 API Base URL |
| `LLM_MODEL` | 否 | `openai/gpt-oss-120b` | 主模型名稱 |
| `LLM_FALLBACK_MODELS` | 否 | Groq 內建備援池 | 自訂備援模型清單（以半形逗號分隔） |
| `ALERT_EMAIL_TO` | 否 | 無 | 系統告警與日誌匯總收件信箱（多筆以逗號分隔） |
| `RESEND_API_KEY` / `SMTP_*` | 否 | 無 | 寄信通道，優先使用 Resend API，其次為 SMTP |
| `LOG_DIGEST_HOURS` | 否 | `6` | 定期日誌匯總間隔小時數（設為 `0` 停用） |

## 雲端 24 小時部署（Render Docker + Webhook）

本專案全程於雲端運行（不需本機長期開機），透過 GitHub 連動 Render 自動建置 Docker 容器：

1. 在 [Render](https://render.com/) 建立 **New → Web Service**（Free 方案僅提供 Web Service，不選 Background Worker），連結此 GitHub 倉庫並選擇 **Docker**。
   - Render 新帳號啟用免費方案時會進行約 1 美元的信用卡暫時預授權驗證（不會實際請款，數個工作天後自動解除）：
   - <img src="assets/render_preauth.png" width="300" alt="Render 1 美元預授權驗證紀錄（已遮蔽敏感資訊）">
2. 於 **Environment Variables** 填入 `MOENV_API_KEY`、`TELEGRAM_TOKEN` 與所需選用變數（部署後傳 `/myid` 給機器人即可取得管理員 ID）。
3. 啟動後程式會自動偵測 `RENDER_EXTERNAL_URL` 啟用 HTTPS Webhook 模式（附 `X-Telegram-Bot-Api-Secret-Token` 驗證）。
4. 若要避免 Render Free 方案閒置 15 分鐘休眠造成 30～50 秒冷啟動，可至 [UptimeRobot](https://uptimerobot.com/) 建立每 5 分鐘請求一次 `https://<your-render-url>/health` 的 HTTP 監控。

## 自動化測試與 CI

每次推送至 `main` 或建立 PR 時，GitHub Actions（`.github/workflows/ci.yml`）會自動以 Python 3.12 執行語法編譯與完整單元測試（含 Matplotlib 繪圖測試）：

```bash
python3 -m unittest test_stats.py -v
```

測試涵蓋使用統計跨日與 CSV 匯出、每週排程、自訂縣市／測站 AQI 閾值預警與防洗版遲滯冷卻、AI 模型熔斷／備援／主動探測與主模型恢復、環境部 API 磁碟快照降級、容器 JSON 損毀隔離與 Gist 還原、Gist 失敗重排補送、容器記憶體 GC 自癒，以及封鎖用戶排程與預警自動停用。

### AI 檢查與修補提案（先確認再改 GitHub）

- **唯讀提案（`.github/workflows/ai_autofix.yml`）**：當 `CI` 失敗、Issue 加上 `ai-fix` 標籤，或手動觸發時，會由 `scripts/ai_autofix.py` 呼叫模型分析錯誤、於暫存環境套用最小修改並跑過完整測試。此流程僅有 `contents: read` 權限，**不會修改 GitHub 程式碼或自動推分支**，只將診斷與 diff 存為 artifact 並通知管理員。
- **人工確認套用（`.github/workflows/ai_apply_fix.yml`）**：確認提案內容沒問題後，手動執行 **Actions → AI Apply Fix**，填入提案的 `run_id` 與 `confirm: YES`，才會建立新分支並開啟 **Draft PR** 供最後審核合併（不直接推送 `main`）。
- **需設定的 GitHub Secrets**：`LLM_API_KEY`（必填）；選填 `LLM_BASE_URL`、`LLM_MODEL`、`TELEGRAM_TOKEN`、`ADMIN_USER_ID`。

## 隱私、資料安全與授權

- **最小資料蒐集**：不儲存姓名、Telegram 帳號、手機號碼或一般對話紀錄；GPS 經緯度僅於記憶體中即時計算距離後即釋放。
- **AI 問答資料邊界**：僅在使用 `/ask`、`/chat` 時將提問送往設定的模型供應商；對話上下文僅暫存於記憶體，結束或重啟即清除。
- **金鑰與傳輸保護**：所有金鑰由環境變數注入不進版控；Webhook 全程透過 HTTPS 與 Secret Token 驗證。
- **資料來源**：環境部環境資料開放平臺 `aqx_p_432`。
- **授權條款**：本專案採 [MIT License](LICENSE) 釋出。
