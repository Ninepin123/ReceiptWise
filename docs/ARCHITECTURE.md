# ReceiptWise 架構說明

雲帳 CloudLedger（ReceiptWise）：以台灣電子發票為核心的記帳網頁。手機和電腦都能用，資料存在雲端，可以跨裝置同步。

本文件是所有開發工作的共同規格。前端和後端都照這份文件的 API 規格實作；要改規格時，先改這份文件。

---

## 1. 整體架構

```
┌──────────────── 瀏覽器（手機 / 電腦）────────────────┐
│ Vue 3 + Vite（PWA，可安裝到手機桌面）                  │
│                                                       │
│  views/      頁面                                     │
│  stores/     Pinia：auth / ledger / lottery / notifications │
│  utils/      純函式：發票 QR 解析、期別換算、統計計算   │
│  api/        fetch 包裝（帶 JWT）                      │
│  localStorage：資料快取 + 離線待同步佇列（outbox）      │
└───────────────────────┬───────────────────────────────┘
                        │ /api/*（JSON，Bearer JWT）
                        │ 開發時由 Vite proxy 轉到 127.0.0.1:5000
┌───────────────────────▼───────────────────────────────┐
│ Flask 3 REST API                                       │
│  api/       auth / transactions / invoices / lottery /  │
│             notifications / carrier / ml                │
│  services/  lottery.py：抓財政部 RSS、對獎規則、產生通知 │
│  發票辨識   先用微信 CNN 模型找 QR Code，找不到才跑     │
│             RapidOCR（PP-OCRv5；選配，沒裝回 503）      │
│  消費分類   fastembed 句向量＋歷史紀錄＋關鍵字（4.8）   │
│  models.py  SQLAlchemy                                 │
│  SQLite（開發）→ 可用 DATABASE_URL 換 PostgreSQL        │
│  正式環境：Flask 同時提供 frontend/dist 靜態檔          │
└───────────────────────┬───────────────────────────────┘
                        │ 每 6 小時最多抓一次（有請求時才檢查）
                        ▼
        https://invoice.etax.nat.gov.tw/invoice.xml
        （財政部統一發票中獎號碼 RSS，最近 6 期）
```

### 設計決策

| 決策 | 原因 |
| --- | --- |
| 主鍵用前端產生的 UUID（`crypto.randomUUID()`） | 離線新增時不需要等伺服器給 id，離線佇列重送時也不會重複建立。 |
| 新增和修改都用 `PUT /api/<資源>/<id>`（upsert） | 重送同一個操作結果相同（idempotent），離線同步最簡單。 |
| `DELETE` 找不到資料也回 204 | 離線佇列重送刪除時不會卡住。 |
| 統計（月總覽、圓餅圖、趨勢）在前端用 `utils/stats.js` 計算 | 個人記帳資料量小，前端全量載入即可；離線時圖表也能顯示；計算邏輯只有一份。 |
| 對獎在後端做 | 抓 RSS 會被瀏覽器 CORS 擋住；新獎號公布時要能替所有使用者對獎並產生通知。 |
| 獎號來源用財政部 RSS，不用電子發票平台 API | RSS 免申請 AppID，內容有特別獎、特獎、頭獎，足以推算二獎到六獎。 |
| 沒有背景排程器，改成「有請求時檢查是否超過 6 小時」＋ CLI 指令 | 避免多個 worker 重複執行；需要時可用系統排程呼叫 `flask lottery-sync`。 |
| JWT 存在 localStorage，效期 30 天，不做 refresh token | 專案規模小，先求簡單。 |
| 中獎通知：App 內鈴鐺＋開著網頁時的瀏覽器通知（Notification API） | 需求是「推播或顯示」。關閉網頁也能收到的 Web Push 列為之後的擴充。 |

---

## 2. 目錄結構

```
ReceiptWise/
├── docs/ARCHITECTURE.md      ← 本文件
├── backend/
│   ├── requirements.txt
│   ├── .env.example
│   ├── wsgi.py               # from app import create_app; app = create_app()
│   ├── app/
│   │   ├── __init__.py       # create_app(config=None)
│   │   ├── config.py
│   │   ├── extensions.py     # db, jwt, cors
│   │   ├── models.py
│   │   ├── errors.py         # 統一錯誤格式
│   │   ├── utils.py          # 期別換算、驗證
│   │   ├── api/
│   │   │   ├── auth.py
│   │   │   ├── transactions.py
│   │   │   ├── invoices.py
│   │   │   ├── lottery.py
│   │   │   └── notifications.py
│   │   └── services/
│   │       └── lottery.py
│   └── tests/
│       ├── conftest.py
│       ├── fixtures/invoice.xml   # 真實 RSS 範本（2026-10 抓取）
│       └── test_*.py
└── frontend/
    ├── vite.config.js        # /api proxy、PWA
    └── src/
        ├── main.js / App.vue / router.js
        ├── constants.js      # 分類、分類顏色、localStorage key
        ├── api/client.js
        ├── stores/           # auth.js ledger.js lottery.js notifications.js
        ├── utils/            # einvoice.js period.js stats.js format.js（含 *.test.js）
        ├── components/
        ├── views/
        └── styles/
```

---

## 3. 資料模型（後端 SQLAlchemy）

金額一律用整數新台幣。日期欄位存 `YYYY-MM-DD` 字串或 `Date`，對外一律輸出 `YYYY-MM-DD`。時間戳記用 UTC，對外輸出 ISO 8601（結尾 `Z`）。

### User
| 欄位 | 型別 | 說明 |
| --- | --- | --- |
| id | int PK | |
| email | str(255) unique | 存小寫、去空白 |
| password_hash | str | `werkzeug.security.generate_password_hash` |
| display_name | str(50) | |
| created_at | datetime | |

### Transaction（收支）
| 欄位 | 型別 | 說明 |
| --- | --- | --- |
| id | str(36) PK | 前端產生的 UUID |
| user_id | FK User | |
| type | str | `expense` 或 `income` |
| title | str(100) | 必填 |
| category | str(20) | 必填 |
| amount | int | > 0 |
| date | date | |
| note | str(255) | 可空字串 |
| invoice_id | str(36) FK Invoice, nullable | 由發票建立的支出會連到發票 |
| created_at / updated_at | datetime | |

### Invoice（發票）
| 欄位 | 型別 | 說明 |
| --- | --- | --- |
| id | str(36) PK | 前端產生的 UUID |
| user_id | FK User | |
| number | str(10) | `^[A-Z]{2}\d{8}$`，不含連字號。(user_id, number) unique |
| date | date | 開立日期 |
| period | str(5) | 伺服器依 date 算出，例如 `11509`（見第 6 節） |
| amount | int | >= 0，含稅總額 |
| seller | str(100) | 店家名稱，可空 |
| seller_id | str(8) | 賣方統編，可空 |
| random_code | str(4) | `^\d{4}$` 或空字串 |
| items | JSON text | `[{"name": str, "qty": number, "price": number}]` |
| source | str | `qr` / `barcode` / `ocr` / `manual` / `carrier`（載具同步或 CSV 匯入，見 4.9） |
| prize_status | str | `pending`（尚未對獎）/ `not_won` / `won` |
| prize_name | str nullable | 例如 `六獎` |
| prize_amount | int | 未中獎為 0 |
| checked_at | datetime nullable | |
| created_at / updated_at | datetime | |

### LotteryDraw（每期獎號）
| 欄位 | 型別 | 說明 |
| --- | --- | --- |
| period | str(5) PK | 例如 `11507` |
| special | str(8) | 特別獎 |
| grand | str(8) | 特獎 |
| first | JSON text | 頭獎，3 組 8 碼 |
| extra_sixth | JSON text | 增開六獎（3 碼），目前 RSS 沒有，預設 `[]` |
| published_at | datetime nullable | RSS 的 pubDate |
| fetched_at | datetime | |

### Notification
| 欄位 | 型別 | 說明 |
| --- | --- | --- |
| id | int PK | |
| user_id | FK User | |
| type | str | 目前只有 `lottery_win` |
| title | str | |
| body | str | |
| invoice_id | str(36) nullable | |
| read | bool | 預設 False |
| created_at | datetime | |

### Carrier（手機條碼載具綁定，見 4.9）
| 欄位 | 型別 | 說明 |
| --- | --- | --- |
| id | int PK | |
| user_id | FK User, unique | 一個使用者最多綁一組 |
| card_no | str(8) | 手機條碼，`/` 開頭加 7 碼（數字、大寫字母與 `.` `+` `-`） |
| verify_code_encrypted | text | 驗證碼，Fernet 加密保存（金鑰由 `CARRIER_SECRET_KEY`／`SECRET_KEY` 推導），絕不輸出 |
| device_uuid | str(36) | 綁定時產生的 UUID，打財政部 API 的 `uuid` 參數，同一綁定固定 |
| last_synced_at | datetime nullable | 上次同步時間（冷卻判斷用） |
| last_sync_summary | text nullable | 上次同步摘要（JSON 字串：計數＋range） |
| created_at / updated_at | datetime | |

---

## 4. REST API 規格

- 前綴 `/api`，請求和回應都是 JSON，欄位用 camelCase。
- 除了 `/api/health`、`/api/auth/register`、`/api/auth/login`，其他都要 `Authorization: Bearer <token>`。
- 每個查詢都只能看到、改到自己的資料。id 屬於別的使用者時，一律當作不存在（404），不能洩漏資料存在與否。
- 錯誤格式一律是：`{"error": "<代碼>", "message": "<給使用者看的中文說明>"}`

| HTTP | error 代碼 | 情境 |
| --- | --- | --- |
| 400 | `validation_error` | 欄位格式錯誤。可多帶 `"fields": {"amount": "金額必須大於 0"}` |
| 401 | `unauthorized` | 沒帶 token、token 無效或過期（要改寫 Flask-JWT-Extended 預設的錯誤回應） |
| 401 | `invalid_credentials` | 登入帳密錯誤 |
| 404 | `not_found` | |
| 409 | `email_taken` | 註冊時 email 已存在 |
| 409 | `duplicate_invoice` | 同一使用者的另一筆發票已用了這個號碼 |
| 502 | `lottery_unavailable` | 抓不到 RSS，而且資料庫也沒有任何獎號 |

### 4.1 Auth

**POST `/api/auth/register`** `{ "email", "password", "displayName" }`
- email 要符合基本格式；password 至少 8 個字元；displayName 1–50 字，沒填就用 email 的 @ 前面那段。
- 201 → `{ "token": "...", "user": User }`

**POST `/api/auth/login`** `{ "email", "password" }` → 200 `{ "token", "user" }`

**GET `/api/auth/me`** → 200 `{ "user": User }`

User 物件：`{ "id": 1, "email": "a@b.com", "displayName": "小明", "createdAt": "..." }`

JWT identity 用 `str(user.id)`，效期 30 天。

### 4.2 Transactions

Transaction 物件：
```json
{
  "id": "6f1c...uuid",
  "type": "expense",
  "title": "午餐便當",
  "category": "餐飲",
  "amount": 120,
  "date": "2026-10-19",
  "note": "",
  "invoiceId": null,
  "createdAt": "2026-10-19T04:00:00Z",
  "updatedAt": "2026-10-19T04:00:00Z"
}
```

| 方法 | 路徑 | 說明 |
| --- | --- | --- |
| GET | `/api/transactions` | `{ "transactions": [...] }`，依 date 新到舊、再依 createdAt 新到舊。可選 `?month=YYYY-MM` |
| PUT | `/api/transactions/<id>` | upsert。body 是 Transaction（`id`、`createdAt`、`updatedAt` 會被忽略）。新建回 201，更新回 200，回 `{ "transaction": ... }` |
| DELETE | `/api/transactions/<id>` | 204。資料不存在也回 204 |

驗證：`id` 必須是 UUID 格式；`type` 只能是 expense/income；`title` 1–100 字；`category` 1–20 字；`amount` 為正整數；`date` 為合法日期；`note` 最多 255 字；`invoiceId` 必須是 null 或自己的發票 id。

### 4.3 Invoices

Invoice 物件：
```json
{
  "id": "uuid",
  "number": "AB12345678",
  "date": "2026-10-18",
  "period": "11509",
  "amount": 120,
  "seller": "好食光便當",
  "sellerId": "12345678",
  "randomCode": "1234",
  "items": [{ "name": "便當", "qty": 1, "price": 120 }],
  "source": "qr",
  "prizeStatus": "pending",
  "prizeName": null,
  "prizeAmount": 0,
  "checkedAt": null,
  "createdAt": "...",
  "updatedAt": "..."
}
```

| 方法 | 路徑 | 說明 |
| --- | --- | --- |
| GET | `/api/invoices` | `{ "invoices": [...] }`，依 date 新到舊。可選 `?period=11509` |
| PUT | `/api/invoices/<id>` | upsert，回 `{ "invoice": ... }`（201 或 200） |
| DELETE | `/api/invoices/<id>` | 204；同時把連到這張發票的 transaction 的 invoice_id 設為 null |

- `number` 收到時先去掉空白和 `-` 再轉大寫，然後驗證 `^[A-Z]{2}\d{8}$`。
- `period`、`prizeStatus`、`prizeName`、`prizeAmount`、`checkedAt` 由伺服器決定，輸入的值會被忽略。
- 新建，或 number／date 有改變時：重設對獎結果；如果資料庫已有該期獎號，立刻對獎（中獎就建立通知）。
- `source`：`qr`（左側 QR Code）／`barcode`（一維條碼）／`ocr`（後端文字辨識）／`manual`（手動輸入），由前端帶入、原封存起來，最近登錄清單會顯示對應圖示。

**POST `/api/invoices/ocr`** — 前端 zxing-wasm 讀不到 QR 時的救濟：把發票照片交給後端，先用微信開源的 CNN 模型（`cv2.wechat_qrcode`）再找一次 QR Code，找到左側 QR 就不跑 OCR（QR 內容是精確資料，OCR 會讀錯，欄位解析由前端 `utils/einvoice.js` 負責）；找不到才用 RapidOCR（`rapidocr==3.x`，PaddleOCR PP-OCRv5 mobile 的 ONNX 版）辨識印在發票上的文字。需 JWT Bearer，`multipart/form-data` 欄位 `image`（JPEG/PNG/WebP，≤ 8MB）。

200 回：
```json
{
  "result": {
    "number": "FL70604278",
    "date": "2026-10-10",
    "randomCode": "7596",
    "totalAmount": 70,
    "sellerId": "00087966",
    "period": "11509",
    "invoiceType": "electronic",
    "found": true,
    "missing": [],
    "elapsedMs": 2300,
    "method": "ocr",
    "qrTexts": [],
    "engines": { "qr": "wechat-cnn", "ocr": "PP-OCRv5" }
  }
}
```
- `method`：`"qr"`＝AI 模型讀到左側 QR（此時所有 OCR 欄位是 `null`、`missing: []`，前端改用 `qrTexts` 解析）；`"ocr"`＝文字辨識。
- `qrTexts`：模型解出的全部 QR 字串（可能空陣列；左右側都可能在裡面）。
- `engines`：`qr` 是 `"wechat-cnn"`（有 CNN 模型）、`"wechat"`（傳統模式）或 `null`（不可用）；`ocr` 有跑 OCR 時是版本字串（`PP-OCRv5`／`PP-OCRv4`），沒跑是 `null`。

讀不到的欄位是 `null`。錯誤格式統一為 `{ "error": code, "message": "中文說明" }`：`400 validation_error`（沒有圖檔等）、`413`（超過 8MB）、`503 ocr_unavailable`（伺服器沒裝 OCR 套件）、`401`（未登入）。

OCR 會讀錯，所以後端會驗證統編檢查碼、日期是否在期別內，讀不到就留 null，交給前端提示使用者補。QR 解析（號碼、日期、金額、品目）不在後端做，後端只回傳 QR 原始字串。

### 4.4 Lottery

**GET `/api/lottery/draws`** → 200
```json
{
  "draws": [
    {
      "period": "11507",
      "label": "115年 07-08月",
      "special": "89996565",
      "grand": "91098182",
      "first": ["54348835", "44991397", "06595111"],
      "extraSixth": [],
      "drawDate": "2026-09-25",
      "fetchedAt": "..."
    }
  ],
  "lastFetchedAt": "...",
  "nextDraw": { "period": "11509", "label": "115年 09-10月", "drawDate": "2026-11-25" }
}
```
`draws` 依 period 新到舊。回應前先呼叫 `ensure_fresh_draws()`。

**POST `/api/lottery/check`** → 對目前使用者的所有發票重新對獎（先 `ensure_fresh_draws()`）
```json
{
  "checked": 12,
  "newWins": [ Invoice, ... ],
  "summary": { "won": 1, "notWon": 8, "pending": 3 }
}
```

### 4.5 Notifications

| 方法 | 路徑 | 說明 |
| --- | --- | --- |
| GET | `/api/notifications` | `{ "notifications": [...], "unreadCount": 2 }`，新到舊，最多 50 筆 |
| POST | `/api/notifications/<id>/read` | 204 |
| POST | `/api/notifications/read-all` | 204 |

Notification 物件：`{ "id": 3, "type": "lottery_win", "title": "...", "body": "...", "invoiceId": "uuid", "read": false, "createdAt": "..." }`

### 4.6 其他

- **GET `/api/health`** → `{ "status": "ok" }`
- **CLI `flask --app wsgi lottery-sync`**：強制抓 RSS 並對獎，印出新增了哪些期別。
- 正式環境：設定 `FRONTEND_DIST`（預設 `../frontend/dist`）。資料夾存在時，非 `/api` 的路徑回傳靜態檔，找不到就回 `index.html`（SPA fallback）。

### 4.7 環境變數（`backend/.env.example`）

| 變數 | 預設 | 說明 |
| --- | --- | --- |
| `SECRET_KEY` / `JWT_SECRET_KEY` | 開發用固定字串（啟動時印警告） | 正式環境一定要設定 |
| `DATABASE_URL` | `sqlite:///<backend>/instance/receiptwise.db` | |
| `LOTTERY_RSS_URL` | `https://invoice.etax.nat.gov.tw/invoice.xml` | |
| `LOTTERY_REFRESH_HOURS` | `6` | |
| `CORS_ORIGINS` | `http://localhost:5173` | 開發走 proxy 時用不到 |
| `FRONTEND_DIST` | `../frontend/dist` | |
| `ML_MODEL_DIR` | `instance/models` | 機器學習模型檔的根目錄（`wechat_qrcode/`、`fastembed/`），見 4.8 |
| `OCR_MODEL_VERSION` | `PP-OCRv5` | RapidOCR 用的 PaddleOCR 版本；可設 `PP-OCRv4` |
| `CATEGORIZER_MODEL` | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | 消費分類的句向量模型（fastembed 支援的名稱）；空字串＝停用，只用歷史紀錄＋關鍵字 |
| `EINVOICE_APP_ID` | `""` | 財政部電子發票 API 的 AppID；空字串時載具同步停用（回 503），只能 CSV 匯入 |
| `EINVOICE_API_BASE` | `https://api.einvoice.nat.gov.tw` | 測試區改 `https://wwwtest-api.einvoice.nat.gov.tw` |
| `EINVOICE_TIMEOUT_SECONDS` | `15` | 呼叫財政部 API 的 timeout |
| `CARRIER_SECRET_KEY` | `""`（由 `SECRET_KEY` 推導） | 加密保存手機條碼驗證碼的金鑰；換金鑰舊綁定會解不開，需重新綁定 |
| `CARRIER_SYNC_COOLDOWN_SECONDS` | `60` | 同一使用者兩次同步的最小間隔（保護 AppID 不被限流） |
| `CARRIER_MAX_DETAILS` | `100` | 每次同步最多查幾張發票的明細（其餘只匯入表頭） |
| `CARRIER_DETAIL_DELAY_SECONDS` | `0.2` | 兩次明細查詢的間隔秒數 |

### 4.8 機器學習模型

後端內建三個現成模型（`ML_MODEL_DIR` 預設 `backend/instance/models/`，用 CLI 下載）：

| 模型 | 來源・授權 | 位置 | 用途 |
| --- | --- | --- | --- |
| WeChat QR Code（CNN 偵測＋超解析，Caffe） | WeChatCV/opencv_3rdparty（Apache-2.0） | `ML_MODEL_DIR/wechat_qrcode/`（4 檔） | 前端 zxing 讀不到 QR 時，後端照片辨識先再用 CNN 找一次 QR（`services/qr_detector.py`） |
| PaddleOCR PP-OCRv5（det＋rec mobile，ONNX） | PaddleOCR（Apache-2.0），經 RapidOCR 3 發佈 | rapidocr 套件目錄（首次使用自動下載） | 發票照片文字辨識（`services/invoice_ocr.py`）；`OCR_MODEL_VERSION` 可切 PP-OCRv4 |
| paraphrase-multilingual-MiniLM-L12-v2（ONNX） | sentence-transformers（Apache-2.0），經 fastembed 載入 | `ML_MODEL_DIR/fastembed/` | 消費分類的句向量模型（`services/categorizer.py`） |

- 下載／暖機：`flask --app wsgi ml-download`（微信模型逐一驗 MD5、先寫暫存檔再改名；已存在且正確就跳過；接著初始化 OCR 引擎與分類模型）。RapidOCR 與 fastembed 的模型第一次用到時也會自動下載。
- 停用時的行為：`cv2` 沒有 `wechat_qrcode` → QR 偵測回空陣列，照片辨識直接走 OCR；微信模型檔不齊 → 退回無 CNN 的傳統模式並記 warning；`import rapidocr` 失敗 → `/api/invoices/ocr` 回 503（但 QR 偵測照常，讀到左側 QR 時不需要 OCR）；`CATEGORIZER_MODEL` 是空字串或模型載入失敗 → 分類器只用歷史紀錄＋關鍵字（失敗只記一次 warning，程序重啟前不再重試）。
- 引擎都是 lazy singleton（第一次用到才載入，載入與推論都在鎖裡；dev server 是多執行緒）。

**POST `/api/categorize`**（JWT）— 批次分類建議，掃描發票表單自動帶分類、載具大量匯入時用。
body：`{ "entries": [{ "seller": "全家便利商店", "items": ["鮮奶茶大杯"] }] }`（1–200 筆；seller 可省略、最多 100 字；items 可省略、取前 30 項、每項 100 字；不合法回 400 `validation_error`）。
200 → `{ "results": [{ "category": "餐飲", "confidence": 0.85, "method": "keyword" }, ...] }`，順序與 entries 一致。

分類邏輯（`services/categorizer.py`，依序，前一層有結果就用；method 名稱品項和店名的 keyword 都是 `"keyword"`）：
1. **keyword（品項）**：內建台灣常見品項關鍵字表（同層取命中數最多的分類），confidence 0.85。品項是最直接的線索，排在最前面：便利商店、量販店什麼都賣，「全聯／衛生紙」要照品目判成居家，不能被店名（關鍵字或歷史）蓋掉——載具匯入的自動分類交易又會回頭餵 history，店名先判會讓錯誤自我強化。關鍵字不能太短（`net` 會比到 netflix、`包` 會比到包子），比的動作先做 NFKC＋轉小寫。
2. **history**：該使用者過去的支出（type=expense、category 在支出分類內）。發票 seller 正規化後→最常見分類、交易 title 正規化後→最常見分類，兩張表比對 entry 的 seller。正規化＝NFKC、轉小寫、去空白與標點、去掉公司型態及其後的分店字樣（`統一超商股份有限公司台北市第一一七分公司`→`統一超商`）。confidence = min(0.99, 0.8 + 0.05 × 筆數)。
3. **keyword（店名）**：同一張關鍵字表的商家字（UNIQLO、中油、誠品等）只比店名，排在 history 之後，confidence 0.85。
4. **model**：fastembed 句向量。每個分類一段原型描述文字（模型載入後算好向量快取）；entry 文字＝`seller + 前 10 個品項`，與原型做 cosine similarity，另外把使用者最近 300 筆有分類的支出 title（去重）也嵌入做 kNN，最像的一筆相似度 ≥ 0.75 時以那筆的分類為準。confidence = max(0, min(1, (top − second) × 5 + 0.3))；最高相似度 < 0.2 → 交給下一層。句向量有模組層快取（文字→單位向量，上限 5000 筆、清最舊的、換模型清空）：kNN 標題幾乎都是重複文字，`/api/categorize` 又是每張發票都會打的 API，每次重嵌入 300 筆太慢。
5. **default**：`{ "category": "其他", "confidence": 0.0, "method": "default" }`（seller 和 items 都空的 entry 直接 default）。

**GET `/api/ml/status`**（JWT）→ `{ "qr": {"available": bool, "cnn": bool}, "ocr": {"available": bool, "version": "PP-OCRv5"}, "categorizer": {"available": bool, "model": str, "loaded": bool} }`。只查檔案與套件是否存在，不會真的載入模型。

### 4.9 電子發票載具（手機條碼）

使用者綁定台灣手機條碼（`/XXXXXXX`）後，可把存在雲端的載具發票同步進來；沒有申請 AppID 的伺服器也可以用財政部平台匯出的 CSV 匯入。匯入的發票 `source` 記成 `carrier`，並自動建立一筆支出（自動分類），儀表板就能分析花費。

| 方法 | 路徑 | 說明 |
| --- | --- | --- |
| GET | `/api/carrier` | `{ "carrier": Carrier \| null, "apiAvailable": bool }`；`apiAvailable` 表示伺服器有沒有設定 AppID |
| PUT | `/api/carrier` | body `{ "cardNo", "verifyCode" }`。cardNo 去空白轉大寫後需符合 `^/[0-9A-Z.+\-]{7}$`；verifyCode 1–16 字。有 AppID 時先用當月 1 號到今天查一次表頭驗證：驗證碼錯誤回 400 `invalid_carrier` 且不儲存、AppID 問題回 503、其他錯誤仍然儲存但 `verified: false`；成功 `verified: true`、沒有 API 時 `verified: null`。新建 201、更新 200（保留 device_uuid），回 `{ "carrier", "verified" }` |
| DELETE | `/api/carrier` | 204（不存在也 204）。刪除綁定與加密驗證碼；已匯入的發票不動 |
| POST | `/api/carrier/sync` | body 可省略 `{ "startDate", "endDate" }`（YYYY-MM-DD），預設上個月 1 號到今天（Asia/Taipei）。驗證 start ≤ end ≤ 今天、start ≥ 可查最早日。冷卻（`CARRIER_SYNC_COOLDOWN_SECONDS`）內回 429 `carrier_rate_limited`。成功 200 回 import 摘要（summary 內含 `range`） |
| POST | `/api/carrier/import` | multipart 欄位 `file`（CSV ≤ 2MB），不需要綁定、不需要 AppID。成功 200 回 import 摘要 |

摘要（sync 與 import 共用）：`{ "fetched", "imported", "transactionsCreated", "skippedExisting", "skippedVoid", "skippedInvalid", "enriched", "detailsFailed", "range" }` 加上 `invoices`／`transactions`（新建的）。規則：狀態含「作廢」略過；號碼不合法（捐贈發票被遮蔽成 `***`）略過；同批重複號碼只處理一次；已存在的發票不重複建立，但 seller／sellerId／items 缺空時補上（計 `enriched`）；金額 > 0 才建立支出（分類由 `services/categorizer.py` 建議，不在清單內時用「其他」，備註 `載具匯入：品名、品名…`）。

**財政部 API 重點**（電子發票應用 API 規格 v2.0，113/5/31；實作在 `services/carrier_api.py`）：
- 端點 `POST {EINVOICE_API_BASE}/PB2CAPIVAN/invServ/InvServ`，`application/x-www-form-urlencoded`。表頭查詢 `action=carrierInvChk`（`version=0.6`，`cardType=3J0002`，`onlyWinningInv=N`，日期 `yyyy/MM/dd`）；明細查詢 `action=carrierInvDetail`（`version=0.5`，`invDate` 用 `yyyy/MM/dd`）。這兩個 action 不需要 `signature`。
- 回應碼 `code`：`200` 成功；`996` 筆數超過上限要 `page` +1 下一頁；`919`／`953` 手機條碼或驗證碼錯；`998` AppID 停權或未申請；`429`／`950` 查詢太頻繁；`951`／`500`／`999` 其他平台錯誤。
- `invDate` 是 Java Date 序列化：`year` 是西元年 − 1900、`month` 從 0 起算、`time` 是毫秒 epoch（用 `time` 換算 Asia/Taipei 最可靠）。
- 查詢範圍限制：本月是奇數月可查近 9 個月（往前推 8 個月）、偶數月可查近 8 個月（往前推 7 個月），從那個月 1 號起（`earliest_query_date()`）。`iter_headers()` 會把區間依日曆月份切段、每段從 page 1 開始、用 invNum 去重。
- 安全：驗證碼（`cardEncrypt`）只存在記憶體與加密欄位，絕不寫進 log、例外訊息或 API 回應。

**CSV 兩種格式**（`services/carrier_csv.py`，輸出與 API 表頭一致的正規化格式）：
1. 每月寄送的消費發票彙整檔：`|` 分隔，`M|` 列是發票（載具名稱、載具號碼、發票日期、商店統編、商店店名、發票號碼、總金額、發票狀態）、`D|` 列是明細（發票號碼、小計、品項名稱），每行以 `|` 結尾；有 `表頭=`／`明細=` 行時用它的欄位名稱決定欄位位置。品名內含換行時（停車場發票）下一行會接上來（換行換成空白）。D 列小計可能是負數（折扣）。
2. 整合服務平台網頁下載的明細：逗號分隔、中文標題列，一列一個品項，依發票號碼分組；總金額欄位有值就用它，沒有就加總小計。

編碼依序試 `utf-8-sig`、`cp950`；日期接受 `YYYYMMDD`、`YYYY/MM/DD`、`YYYY-MM-DD` 與民國年（年 < 1911 時 +1911）；不合法的列略過、不整檔失敗。

**驗證碼加密**：`services/carrier_secret.py` 用 Fernet 對稱加密，金鑰 = `base64.urlsafe_b64encode(sha256((CARRIER_SECRET_KEY or SECRET_KEY)))`。

**AppID 申請**：到電子發票整合服務平台（登入 > 電子發票API申請）提出申請，財政部財政資訊中心審查後核發 AppID／APIKey；把 AppID 設到 `EINVOICE_APP_ID` 即啟用同步功能（本專案只用 AppID，這兩個 action 不需要簽章）。

---

## 5. 統一發票對獎規則

比對的是發票號碼的 **8 碼數字**（英文字軌不比對）。

| 獎別 | 條件 | 獎金 |
| --- | --- | --- |
| 特別獎 | 8 碼與特別獎號碼完全相同 | 10,000,000 |
| 特獎 | 8 碼與特獎號碼完全相同 | 2,000,000 |
| 頭獎 | 8 碼與任一組頭獎號碼完全相同 | 200,000 |
| 二獎 | 末 7 碼與任一組頭獎相同 | 40,000 |
| 三獎 | 末 6 碼與任一組頭獎相同 | 10,000 |
| 四獎 | 末 5 碼與任一組頭獎相同 | 4,000 |
| 五獎 | 末 4 碼與任一組頭獎相同 | 1,000 |
| 六獎 | 末 3 碼與任一組頭獎相同 | 200 |
| 增開六獎 | 末 3 碼與任一組增開六獎相同（目前已停辦，RSS 有才比對） | 200 |

一張發票只取最高的獎。只拿發票所屬期別（period）的獎號來比對。

### RSS 格式（`tests/fixtures/invoice.xml` 是真實範本）

```xml
<item>
  <title><![CDATA[115年 07~08月]]></title>
  <link><![CDATA[https://www.etax.nat.gov.tw/etw-main/ETW183W2_11507]]></link>
  <pubDate>Fri, 25 Sep 2026 05:00:33 GMT</pubDate>
  <description><![CDATA[<p>特別獎：89996565</p><p>特獎：91098182</p><p>頭獎：54348835、44991397、06595111</p>]]></description>
</item>
```
- 期別從 title 解析：`115年 07~08月` → `11507`。
- 號碼之間用全形頓號 `、` 分隔，冒號是全形 `：`。解析時也要容忍半形 `:` 和 `,`。
- 如果 description 有 `增開六獎：` 就解析到 extra_sixth。
- 抓取要設 timeout（10 秒）和 User-Agent。失敗時記 log，繼續用資料庫裡的舊資料。

### 對獎流程（`services/lottery.py`）

1. `ensure_fresh_draws(force=False)`：沒有任何獎號，或上次抓取已超過 `LOTTERY_REFRESH_HOURS`，就抓 RSS。把新期別寫入 LotteryDraw，回傳新增的期別。
2. 每個新增的期別：對所有使用者在該期的發票執行對獎。
3. 對獎時，如果發票從「非 won」變成 `won`，就建立 Notification：
   - title：`恭喜中獎！115年 09-10月 六獎`
   - body：`發票 AB-12345678（好食光便當）對中六獎 NT$200，請在領獎期限內兌領。`
4. 同一張發票、同一期不會重複產生通知。

---

## 6. 期別（period）換算

- 民國年 = 西元年 − 1911。
- period 是 5 碼字串：3 碼民國年 + 該期**第一個月（奇數月）**，例如 2026-10-18 → `11509`（115 年 9–10 月）。
- 顯示名稱：`115年 09-10月`。
- 開獎日：該期結束後的下個月 25 日。`11509` → `2026-11-25`；`11511` → `2027-01-25`。
- 領獎期間（前端顯示用，標註「以財政部公告為準」）：開獎次月 6 日起，約 3 個月。

前端 `utils/period.js` 和後端 `app/utils.py` 各有一份實作，行為要一致。

---

## 7. 電子發票條碼格式（前端 `utils/einvoice.js`）

### 左側 QR Code（主要資訊）
前 77 碼是固定長度欄位：

| 位置（0 起算） | 長度 | 內容 |
| --- | --- | --- |
| 0–9 | 10 | 發票字軌號碼，例如 `AB12345678` |
| 10–16 | 7 | 開立日期，民國 `yyyMMdd`，例如 `1151018` |
| 17–20 | 4 | 隨機碼 |
| 21–28 | 8 | 銷售額（未稅），16 進位 |
| 29–36 | 8 | 總計額（含稅），16 進位 → 記帳金額用這個 |
| 37–44 | 8 | 買方統編，沒有買方時是 `00000000` |
| 45–52 | 8 | 賣方統編 |
| 53–76 | 24 | 加密驗證資訊 |

第 77 碼起，用 `:` 分隔：`:<營業人自行使用區 10 碼>:<本 QR 記載的品目筆數>:<交易品目總筆數>:<中文編碼參數>:<品名>:<數量>:<單價>:<品名>:<數量>:<單價>...`

- 中文編碼參數：`0` = Big5、`1` = UTF-8、`2` = Base64（UTF-8）。掃描器讀到的文字如果是 Big5 可能會亂碼，品名只當參考，解析不到不算錯誤。
- 品名可能含有 `:` 以外的任何字；數量和單價可能是小數。

### 右側 QR Code
以 `**` 開頭，後面接續品目：`**<品名>:<數量>:<單價>:...`。不含發票號碼和金額，單獨掃到時要提示使用者改掃左側 QR Code。

### 一維條碼（Code 39，19 碼）
`<年期別 5 碼><字軌號碼 10 碼><隨機碼 4 碼>`，例如 `11510AB123456781234`。
- 年期別是民國年 + 該期**第二個月（偶數月）**：`11510` 代表 115 年 9–10 月 → period `11509`。
- 沒有日期和金額，使用者要自己補填。

---

## 8. 前端狀態管理與離線同步

### localStorage keys（定義在 `src/constants.js`）

| key | 內容 |
| --- | --- |
| `receiptwise-token` | JWT |
| `receiptwise-user` | 目前使用者 JSON（讓重新整理時能立刻顯示名字） |
| `receiptwise-cache-<userId>` | `{ transactions, invoices, savedAt }` |
| `receiptwise-outbox-<userId>` | 待同步操作陣列 |

啟動時刪除舊版展示模式留下的 `cloudledger-*` key。

### Stores

- **auth**：`token`、`user`、`isLoggedIn`；`login()`、`register()`、`fetchMe()`、`logout()`。
- **ledger**：`transactions`、`invoices`、`status`（`idle` / `syncing` / `offline` / `error`）、`pendingCount`、`lastSyncedAt`、`lastError`。
  - `load()`：先讀快取立刻顯示 → `flush()` 送出待同步操作 → 佇列清空後才從伺服器重抓兩個清單（避免蓋掉還沒送出的修改）→ 寫回快取。
  - `saveTransaction(data)`、`deleteTransaction(id)`、`saveInvoice(data)`、`deleteInvoice(id)`：沒有 id 就用 `crypto.randomUUID()` 產生；先更新畫面和快取（樂觀更新），再加入 outbox，然後呼叫 `flush()`。
  - `flush()`：依序送出 outbox。網路錯誤（fetch 失敗）→ 停止、保留佇列、狀態設為 `offline`。4xx 錯誤 → 丟掉這筆操作，記錄錯誤訊息到 `lastError`，最後重抓伺服器資料修正畫面。成功 → 用伺服器回傳的物件更新本機資料（例如發票的 period、prizeStatus）。
  - 監聽 `window` 的 `online` 事件自動 `flush()`；同一時間只能有一個 flush 在跑。
- **lottery**：`draws`、`nextDraw`、`lastCheck`；`fetchDraws()`、`checkNow()`。
- **notifications**：`items`、`unreadCount`；`fetch()`、`markRead(id)`、`markAllRead()`；有新的未讀中獎通知，而且使用者已允許瀏覽器通知時，用 `new Notification()` 顯示。
- **carrier**：`carrier`（綁定資訊）、`apiAvailable`、`loading`、`lastResult`（同步／匯入結果）、`error`；`fetch()`、`bind(cardNo, verifyCode)`、`unbind()`、`sync({ startDate, endDate })`、`importFile(file)`。同步／匯入成功後重抓 ledger，收支、發票與儀表板立刻更新。

### api/client.js
- `request(method, path, body?)`，base 是 `/api`，自動帶 Bearer token。
- 成功回 JSON（204 回 null）。
- 伺服器錯誤丟 `ApiError { status, code, message, fields }`；fetch 本身失敗丟 `NetworkError`。
- 收到 401 `unauthorized` 時，清掉登入狀態並導向 `/login`。

---

## 9. 前端頁面

| 路由 | 頁面 | 重點 |
| --- | --- | --- |
| `/login` | 登入／註冊 | 兩個分頁；顯示伺服器回傳的錯誤訊息 |
| `/` | 儀表板 | 月份切換；當月收入、支出、結餘、發票張數；支出分類圓餅圖（金額＋百分比）；近 6／12 個月收支趨勢，標出開銷高峰月份；和上個月比較；消費店家排行（前 5 名：次數、金額、佔比長條）；還沒有載具發票時的載具匯入提示卡；最近交易 |
| `/transactions` | 收支 | 新增、編輯、刪除、搜尋、篩選；`?new=1` 直接打開新增視窗 |
| `/invoices` | 發票 | 清單、編輯、刪除；顯示對獎狀態（待開獎／未中獎／中獎＋獎別金額）；頁首「載具匯入」入口；載具來源的發票顯示手機條碼圖示 |
| `/scanner` | 掃描／補登 | 相機掃描（QR＋一維條碼）、拍照或上傳圖片解析、手動輸入；確認後同時建立發票和一筆支出；後端 AI 模型解出 QR 時走原本 QR 流程；表單填好後的 AI 自動分類建議 |
| `/carrier` | 載具匯入 | 手機條碼綁定／解除、雲端發票同步（範圍選擇，預設上個月到今天）、CSV 匯入；結果摘要（新增發票、建立支出、略過、作廢等）與分類小計 |
| `/lottery` | 對獎 | 最近幾期獎號、下次開獎日、我的發票對獎結果（依期別分組）、「立即對獎」 |
| `/settings` | 設定 | 帳號資訊、同步狀態與「立即同步」、電子發票載具綁定狀態、辨識模型狀態（QR 偵測／文字辨識／自動分類）、開啟中獎瀏覽器通知、清除本機快取、登出 |

### 手機版（寬度 ≤ 600px）
- 底部導覽 5 格：總覽、收支、**掃描（中間凸起的主要按鈕）**、發票、對獎。設定從頂部頭像進入。
- 頂部列顯示同步狀態（已同步／同步中／離線，N 筆待同步）和通知鈴鐺。

### 相機與條碼解析注意事項
- 條碼解碼引擎是 `zxing-wasm`（`src/utils/barcodeReader.js` 包裝，讀 QR Code 與 Code 39）。wasm 檔由 Vite 打包輸出、跟著 PWA 預快取（不打 CDN），離線也能掃；瀏覽器支援原生 `BarcodeDetector` 時（Android Chrome）優先用原生偵測，zxing-wasm 當備援。
- 相機（`components/QrScanner.vue`）用 `getUserMedia` 要求 1920×1080 與後鏡頭，畫面以**原始解析度**畫進 canvas 再解碼（電子發票的 QR Code 很密，縮成掃描框的 CSS 尺寸會解不出來）；支援時開啟連續自動對焦與手電筒切換。
- 相機解碼邏輯在 `src/utils/scanSession.js`：讀到左側 QR 立即採用（右側 QR 品目同一個只合併一次）；只讀到右側 QR 時暫存品目（同一個取代、不累加）繼續掃；只讀到一維條碼時給 **1500ms 寬限期**找左側 QR，等不到才用一維條碼（沒有金額、日期用猜的）。
- 拍照・上傳（`src/utils/imageScan.js`）用**原圖解析度**解（最長邊超過 4000 才縮，避免 48MP 照片吃光記憶體），失敗時依序重試：對比加強（第 2／98 百分位灰階拉伸）、裁左右半邊、縮到最長邊 2000。
- 熱感紙的摺痕或捲曲會讓 QR Code 變形，標準解碼器都假設 QR 是平的、讀不出變形的圖，所以要引導使用者先把發票攤平再拍。
- 條碼真的讀不到時（摺痕、反光）改用後端文字辨識（`src/utils/invoiceOcr.js`）：拍照模式解不到左側 QR 就自動送 OCR；相機模式按「讀不到？拍下來辨識文字」截圖送 OCR。圖先縮到最長邊 2400 再上傳；一維條碼與右側 QR 有解到就優先用（條碼比 OCR 可靠），右側 QR 的品目也會一併帶入。結果經 `buildOcrForm` 合併後填表，`source` 記成 `ocr`，並提示沒讀到或推測（日期從期別推）的欄位、聚焦第一個缺的欄位——**OCR 會讀錯，一律要使用者核對後再儲存**。OCR 失敗但同張圖有一維條碼時退回條碼結果。
- 傳統統一發票（收銀機、手開）**沒有條碼**，掃不到是正常的，只能手動補登。
- `getUserMedia` 只能在 HTTPS 或 localhost 使用。手機用區網 IP（http）開啟時，相機掃描無法使用，要改用 `<input type="file" accept="image/*" capture="environment">` 拍照解析。
- 離開頁面時一定要停止相機（停掉所有 track）。

---

## 10. 開發與測試

```bash
# 後端（第一次）
cd backend
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # macOS/Linux 用 .venv/bin/python
.venv/Scripts/python -m flask --app wsgi ml-download       # 下載機器學習模型（見 4.8；不下載也能跑，功能自動降級）
.venv/Scripts/python -m pytest
.venv/Scripts/python -m flask --app wsgi run --port 5000

# 前端
cd frontend
npm install
npm test          # vitest，測 utils
npm run dev       # http://localhost:5173，/api 轉到 127.0.0.1:5000
npm run build
```

時區一律用 `Asia/Taipei`（Windows 需要 `tzdata` 套件，已列在 requirements.txt）。
