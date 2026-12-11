"""QR Code 偵測：微信開源的 CNN 偵測＋超解析模型（opencv contrib 的 wechat_qrcode）。

前端 zxing-wasm 讀不到 QR 時，前端把照片送到後端，這裡用 CNN 模型再找一次；
讀到左側 QR 就不必跑 OCR（QR 內容是精確資料，OCR 會讀錯）。
"""
import logging
import os
import re
import threading

from flask import current_app, has_app_context

# 左側 QR 前 77 碼裡，前 53 碼是固定格式（字軌 10 + 日期 7 + 隨機碼 4 + 銷售額/總計額
# 各 8 碼十六進位 + 買方/賣方統編各 8 碼），之後 24 碼是加密驗證資訊，內容不固定。
LEFT_QR_RE = re.compile(r"^[A-Z]{2}\d{8}\d{7}\d{4}[0-9A-Fa-f]{16}\d{16}")

# 微信 QR 模型的 4 個檔案（CNN 偵測＋超解析），放在 ML_MODEL_DIR/wechat_qrcode/ 底下
WECHAT_MODEL_FILES = ("detect.prototxt", "detect.caffemodel", "sr.prototxt", "sr.caffemodel")

logger = logging.getLogger(__name__)

_engine = None  # lazy singleton（cv2.wechat_qrcode.WeChatQRCode）
_engine_mode = None  # "wechat-cnn" / "wechat" / None（不可用）
_engine_key = None  # 建立時的模型目錄；目錄變了就重建（測試會換 ML_MODEL_DIR）
_engine_lock = threading.Lock()
# detectAndDecode 底下是 OpenCV dnn，同一個 Net 物件不能多執行緒同時 forward
# （dev server 是多執行緒）。這把鎖獨立於 _engine_lock、在取得偵測器「之後」才拿，
# 兩把鎖不互相持有，避免巢狀死鎖。
_decode_lock = threading.Lock()


def is_left_einvoice_qr(text: str) -> bool:
    """是否為電子發票左側 QR（見 ARCHITECTURE 第 7 節的前 77 碼格式）。"""
    return bool(LEFT_QR_RE.match(str(text or "")))


def _model_dir() -> str:
    """目前 app 的 ML_MODEL_DIR；沒有 app context 時退回 Config 預設值。"""
    if has_app_context():
        return current_app.config["ML_MODEL_DIR"]
    from app.config import Config

    return Config.ML_MODEL_DIR


def _wechat_files_exist() -> bool:
    """4 個微信模型檔是否都齊全（只看檔案，不載入模型）。"""
    folder = os.path.join(_model_dir(), "wechat_qrcode")
    return all(os.path.isfile(os.path.join(folder, name)) for name in WECHAT_MODEL_FILES)


def _build_detector():
    """建立 WeChatQRCode 偵測器；回傳 (偵測器或 None, 模式)。"""
    import cv2

    if not hasattr(cv2, "wechat_qrcode"):
        return None, None  # opencv 沒編 contrib 模組 → 整個功能不可用

    folder = os.path.join(_model_dir(), "wechat_qrcode")
    if all(os.path.isfile(os.path.join(folder, name)) for name in WECHAT_MODEL_FILES):
        try:
            detector = cv2.wechat_qrcode.WeChatQRCode(
                os.path.join(folder, "detect.prototxt"),
                os.path.join(folder, "detect.caffemodel"),
                os.path.join(folder, "sr.prototxt"),
                os.path.join(folder, "sr.caffemodel"),
            )
            return detector, "wechat-cnn"
        except TypeError:
            # OpenCV 5.x 的建構子改成只收 2 個 ONNX 路徑 → 退回無模型版本
            logger.warning("此 OpenCV 版本不支援 4 檔 Caffe 模型，QR 偵測退回傳統模式")

    detector = cv2.wechat_qrcode.WeChatQRCode()  # 沒有 CNN 的傳統模式
    logger.warning("微信 QR 模型檔不齊，使用沒有 CNN 的傳統模式；可執行 flask --app wsgi ml-download 下載")
    return detector, "wechat"


def _get_detector():
    """lazy singleton；模型目錄改變時（測試）會重建。引擎不會是 None 除非 cv2 不支援。"""
    global _engine, _engine_mode, _engine_key
    key = _model_dir()
    if _engine is not None and _engine_key == key:
        return _engine
    with _engine_lock:
        if _engine is None or _engine_key != key:
            _engine, _engine_mode = _build_detector()
            _engine_key = key
    return _engine


def _decode_all(detector, img) -> list[str]:
    """解出一張圖裡所有 QR 字串（去重、保留順序）。"""
    texts, _ = detector.detectAndDecode(img)
    found: list[str] = []
    for text in texts or []:
        if text and text not in found:
            found.append(text)
    return found


def _enhance(img):
    """灰階＋CLAHE 對比加強，熱感紙照片的反光區域比較容易讀出 QR。"""
    import cv2

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    return clahe.apply(gray)


def detect_qr_texts(img) -> list[str]:
    """輸入 BGR 影像，回傳所有解出的 QR 字串（去重、保留順序）。

    先跑原圖；沒解到左側 QR 時再跑一次灰階＋CLAHE 的版本。
    任何例外都只記 warning 並回傳目前已得到的結果，不能讓整個 API 掛掉。
    """
    found: list[str] = []
    try:
        detector = _get_detector()
        if detector is None:
            return found
        with _decode_lock:
            found = _decode_all(detector, img)
            if not any(is_left_einvoice_qr(text) for text in found):
                for text in _decode_all(detector, _enhance(img)):
                    if text not in found:
                        found.append(text)
    except Exception as exc:  # noqa: BLE001 - QR 失敗不能影響整個辨識流程
        logger.warning("QR Code 偵測失敗：%s", exc)
    return found


def engine_name() -> str | None:
    """目前 QR 偵測引擎的名稱："wechat-cnn"、"wechat"，不可用時 None。

    偵測器還沒建立時用檔案是否存在判斷，不會為了查狀態而真的載入模型。
    """
    if _engine_mode is not None:
        return _engine_mode
    import cv2

    if not hasattr(cv2, "wechat_qrcode"):
        return None
    return "wechat-cnn" if _wechat_files_exist() else "wechat"


def qr_status() -> dict:
    """前端／狀態 API 用的摘要：不載入模型。"""
    try:
        import cv2

        available = hasattr(cv2, "wechat_qrcode")
    except ImportError:
        available = False
    return {"available": available, "cnn": available and _wechat_files_exist()}


def warm_up() -> bool:
    """ml-download 用：現在就把偵測器建起來，回傳是否可用。"""
    return _get_detector() is not None
