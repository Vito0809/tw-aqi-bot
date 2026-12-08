# 專案使用的 Python 語法一覽

本文件整理此專案程式碼實際用到的 Python 語法與對應用途，供想閱讀原始碼、修改功能或自行架設的人快速查閱。

## 資料型別與結構

- `dict`：儲存測站欄位、API 快取、污染物對照表與使用者暫存狀態。
- `list`：儲存測站清單、排序結果與按鈕列。
- `set`：儲存不重複的管理員 ID 與勾選的星期。
- `tuple`：讓函式一次回傳多個值。
- `list[dict]` / `int | None`：標註參數與回傳值的型別。

## 字串與正規表達式

- `f"..."`（f-string）：組合動態字串，搭配 `:g` 去尾數零、`:,` 加千分位、`02d` 補零。
- `str.strip()` / `replace()` / `split()`：清理空白、轉換「台／臺」、拆解按鈕 `callback_data`。
- `re.match()`：比對「台北 vs 高雄」與 24 小時制時間格式。
- `re.findall()`：從環境變數擷取所有數字 ID。
- `html.escape()`：跳脫 HTML 特殊字元。

## 迴圈、篩選與排序

- 列表推導式 `[x for x in ... if ...]`：過濾有效測站、切分每 3 個按鈕一列。
- `next((...), None)`：找出第一筆符合條件的測站。
- `sorted(..., key=lambda ...)` / `max()` / `min()`：依數值或多個條件排序與取極值。
- 切片 `[::-1]`、`[:5]`：反轉圖表順序、取前 5 名。

## 檔案與資料格式

- `pathlib.Path`：組合路徑、讀寫檔案、建立資料夾。
- `json.loads()` / `json.dumps()`：解析 API 回傳內容與讀寫本機 JSON。
- `os.replace()`：將暫存檔取代原檔完成原子寫入。
- `io.BytesIO` / `io.StringIO`：在記憶體中暫存 PNG 圖檔與 CSV 文字。
- `csv.writer`：產生 CSV 統計報表。

## 函式、類別與裝飾器

- `def` / `return`：拆分 API、繪圖、統計、排程等模組功能。
- `class`：定義 HTTP 請求處理器（`BaseHTTPRequestHandler`、`RequestHandler`）與測試類別。
- `@_locked_plot`、`functools.wraps`：幫繪圖函式統一加上鎖定與關閉畫布的包裝。

## 例外處理

- `try / except`：攔截網路逾時、檔案讀寫失敗、格式轉換錯誤。
- `finally`：確保繪圖結束後執行 `plt.close("all")` 釋放記憶體。
- `raise`：缺少必要環境變數或 API 無快取可用時拋出錯誤。

## 非同步與多執行緒

- `async def` / `await`：處理 Telegram 訊息、按鈕與 Webhook 請求。
- `asyncio.to_thread()`：把同步的網路請求、繪圖與讀檔移到背景執行緒執行。
- `asyncio.create_task()`：啟動定時推播迴圈與背景統計紀錄。
- `asyncio.Event()`：等待系統關機訊號。
- `threading.Lock`（`with _lock:`）：保護快取、檔案寫入與 Matplotlib 繪圖不被多執行緒同時修改。
- `threading.Timer`：延遲 2 秒合併多次 Gist 同步請求。

## 時間、數學與系統

- `datetime` / `timezone` / `timedelta`：固定以 UTC+8 計算跨日統計與每週排程。
- `time.time()` / `time.monotonic()`：計算快取過期時間、API 耗時與運行時間。
- `math.radians` / `sin` / `cos` / `atan2` / `sqrt`：以 Haversine 公式計算 GPS 兩點距離。
- `os.getenv()`：讀取環境變數。
- `signal.SIGTERM` / `SIGINT`：接收關機訊號執行收尾。
- `hashlib.sha256`：產生 Webhook 驗證用密鑰。
- `uuid.uuid4()`：產生排程短 ID。

## 測試與模擬

- `unittest.TestCase`：撰寫自動化單元測試。
- `tempfile.TemporaryDirectory()`：建立測試用暫存目錄。
- `unittest.mock.patch`：模擬磁碟寫入失敗與 GitHub API 回應。
