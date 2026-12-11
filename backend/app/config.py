"""應用程式設定：從環境變數讀取，沒設定就用開發用預設值。"""
import os
from datetime import timedelta

# backend/ 目錄（config.py 位於 backend/app/ 下）
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")


def _float_env(name: str, default: float) -> float:
    """讀取環境變數並轉 float，轉失敗就用預設值。"""
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY") or "receiptwise-dev-secret-key-change-me-in-production"
    JWT_SECRET_KEY = os.environ.get("JWT_SECRET_KEY") or "receiptwise-dev-jwt-key-change-me-in-production"

    JWT_ACCESS_TOKEN_EXPIRES = timedelta(days=30)

    # multipart 請求上限 10MB（發票 OCR 圖片本身再限制 8MB，留點頭尾空間）
    MAX_CONTENT_LENGTH = 10 * 1024 * 1024

    SQLALCHEMY_DATABASE_URI = os.environ.get("DATABASE_URL") or (
        "sqlite:///" + os.path.join(INSTANCE_DIR, "receiptwise.db").replace("\\", "/")
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    LOTTERY_RSS_URL = os.environ.get(
        "LOTTERY_RSS_URL", "https://invoice.etax.nat.gov.tw/invoice.xml"
    )
    LOTTERY_REFRESH_HOURS = _float_env("LOTTERY_REFRESH_HOURS", 6.0)

    CORS_ORIGINS = [
        o.strip()
        for o in os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(",")
        if o.strip()
    ]

    FRONTEND_DIST = os.environ.get("FRONTEND_DIST") or os.path.normpath(
        os.path.join(BASE_DIR, "..", "frontend", "dist")
    )

    # ---- 機器學習模型 ----
    # 模型檔放這裡（wechat_qrcode/、fastembed/），用 `flask --app wsgi ml-download` 下載
    ML_MODEL_DIR = os.environ.get("ML_MODEL_DIR") or os.path.join(INSTANCE_DIR, "models")
    # RapidOCR 用的 PaddleOCR 版本：PP-OCRv5（預設）或 PP-OCRv4
    OCR_MODEL_VERSION = os.environ.get("OCR_MODEL_VERSION", "PP-OCRv5")
    # 消費分類用的句向量模型（fastembed 支援的名稱）；設成空字串就只用歷史紀錄＋關鍵字
    CATEGORIZER_MODEL = os.environ.get(
        "CATEGORIZER_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    )

    # ---- 財政部電子發票整合服務平台（手機條碼載具）----
    # AppID 向財政部財政資訊中心申請；沒設定時載具同步停用，只能用 CSV 匯入
    EINVOICE_APP_ID = os.environ.get("EINVOICE_APP_ID", "")
    # 測試區：https://wwwtest-api.einvoice.nat.gov.tw
    EINVOICE_API_BASE = os.environ.get("EINVOICE_API_BASE", "https://api.einvoice.nat.gov.tw")
    EINVOICE_TIMEOUT_SECONDS = _float_env("EINVOICE_TIMEOUT_SECONDS", 15.0)
    # 加密保存手機條碼驗證碼的金鑰；沒設定時由 SECRET_KEY 推導（正式環境請另外設定）
    CARRIER_SECRET_KEY = os.environ.get("CARRIER_SECRET_KEY", "")
    # 同一使用者兩次同步至少間隔幾秒（保護 AppID 不被限流）
    CARRIER_SYNC_COOLDOWN_SECONDS = _float_env("CARRIER_SYNC_COOLDOWN_SECONDS", 60.0)
    # 每次同步最多查幾張發票的明細（其餘只匯入表頭），以及兩次明細查詢間隔秒數
    CARRIER_MAX_DETAILS = int(_float_env("CARRIER_MAX_DETAILS", 100))
    CARRIER_DETAIL_DELAY_SECONDS = _float_env("CARRIER_DETAIL_DELAY_SECONDS", 0.2)
