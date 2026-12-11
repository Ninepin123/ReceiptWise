"""OCR 文字行解析、統編檢查碼、多輪合併，以及 /api/invoices/ocr 的行為。"""
import io
import json
import os

import pytest

from app.services.invoice_ocr import (
    is_valid_ubn,
    merge_results,
    parse_invoice_text,
)

FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

# 三張真實照片兩輪（2000 → 1330）合併後應該得到的欄位
EXPECTED = {
    "IMG_6397": {
        "number": "FL70604278",
        "date": "2026-10-10",
        "randomCode": "7596",
        "totalAmount": 70,
        "sellerId": "00087966",
        "period": "11509",
        "invoiceType": "electronic",
    },
    "IMG_6398": {
        "number": None,
        "date": None,
        "randomCode": "9278",
        "totalAmount": 35,
        "sellerId": "88006140",
        "period": None,
        "invoiceType": "electronic",
    },
    "IMG_6399": {
        "number": "EU34069942",
        "date": "2026-09-18",
        "randomCode": "5794",
        "totalAmount": 251,
        "sellerId": "96848573",
        "period": "11509",
        "invoiceType": "electronic",
    },
}


def _merged_lines(name: str) -> dict:
    with open(os.path.join(FIXTURES_DIR, "ocr_lines.json"), encoding="utf-8") as f:
        passes = json.load(f)[name]
    return merge_results([parse_invoice_text(passes["2000"]), parse_invoice_text(passes["1330"])])


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_real_photo_lines_merged(name):
    assert _merged_lines(name) == EXPECTED[name]


def test_merge_results_takes_first_non_null():
    base = dict.fromkeys(("number", "date", "randomCode", "totalAmount", "sellerId", "period", "invoiceType"))
    merged = merge_results([
        {**base, "date": "2026-10-10", "randomCode": "1111", "totalAmount": 1},
        {**base, "number": "AB12345678", "date": "2026-09-18", "sellerId": "12345675", "invoiceType": "electronic"},
    ])
    assert merged["number"] == "AB12345678"
    assert merged["date"] == "2026-10-10"  # 第一輪的值優先
    assert merged["randomCode"] == "1111"
    assert merged["sellerId"] == "12345675"
    assert merged["invoiceType"] == "electronic"


def test_valid_ubns():
    assert is_valid_ubn("00087966")
    assert is_valid_ubn("88006140")
    assert is_valid_ubn("96848573")  # 第 7 碼是 7 的規則


def test_invalid_ubns():
    assert not is_valid_ubn("88006141")  # 檢查碼不合
    assert not is_valid_ubn("1234567")  # 不是 8 碼
    assert not is_valid_ubn("123456789")
    assert not is_valid_ubn("1234567a")
    assert not is_valid_ubn("")


def test_fullwidth_digits_and_colon():
    fields = parse_invoice_text(["ＦＬ－７０６０４２７８", "總計：７０", "隨機碼：７５９６"])
    assert fields["number"] == "FL70604278"
    assert fields["totalAmount"] == 70
    assert fields["randomCode"] == "7596"


def test_roc_date_supported():
    assert parse_invoice_text(["114-12-31"])["date"] == "2025-12-31"
    assert parse_invoice_text(["115年9月18日"])["date"] == "2026-09-18"
    assert parse_invoice_text(["115.9.18"])["date"] == "2026-09-18"


def test_period_string_not_mistaken_as_date():
    fields = parse_invoice_text(["115年09-10月"])
    assert fields["period"] == "11509"
    assert fields["date"] is None

    fields = parse_invoice_text(["115年09-10月", "115年9月18日"])
    assert fields["date"] == "2026-09-18"


def test_invalid_period_shapes_rejected():
    assert parse_invoice_text(["115年10-11月"])["period"] is None  # 第一個月不是奇數
    assert parse_invoice_text(["115年09-11月"])["period"] is None  # 不是接續的兩個月


def test_illegal_date_rejected():
    assert parse_invoice_text(["2026-02-30 08:00:00"])["date"] is None
    assert parse_invoice_text(["2026-13-01"])["date"] is None


def test_time_not_random_code():
    fields = parse_invoice_text(["2026-10-10 12:28:48"])
    assert fields["date"] == "2026-10-10"
    assert fields["randomCode"] is None


def test_ppocrv5_datetime_glued_and_fullwidth_colon():
    """PP-OCRv5 常把日期時間讀成沒有空格、冒號讀成全形的情況。"""
    fields = parse_invoice_text(["2026-10-1012:30:05"])
    assert fields["date"] == "2026-10-10"
    assert fields["randomCode"] is None

    fields = parse_invoice_text(["2026-10-10 12：30：05"])
    assert fields["date"] == "2026-10-10"
    assert fields["randomCode"] is None


# ---------- 左側 QR 判斷 ----------

LEFT_QR = (
    "FL70604278"  # 字軌號碼
    "1151010"  # 民國日期
    "7596"  # 隨機碼
    "0000002F" "00000046"  # 銷售額、總計額（十六進位）
    "00000000" "00087966"  # 買方、賣方統編
    "9F14C8A1B2D3E4F5A6B7C8D9"  # 加密驗證資訊
)


def test_is_left_einvoice_qr():
    from app.services.qr_detector import is_left_einvoice_qr

    assert is_left_einvoice_qr(LEFT_QR)
    assert is_left_einvoice_qr(LEFT_QR + ":0:1:1:1:鮮奶茶:1:45")
    assert not is_left_einvoice_qr("**MM05:1:45")  # 右側 QR
    assert not is_left_einvoice_qr("FL7060427")  # 字軌太短
    assert not is_left_einvoice_qr("11510FL123456781234")  # 一維條碼
    assert not is_left_einvoice_qr("")


def test_date_outside_period_dropped():
    fields = parse_invoice_text(["115年09-10月", "2026-08-05 10:00:00"])
    assert fields["period"] == "11509"
    assert fields["date"] is None  # 8 月不在 11509 期（9-10 月）內


def test_seller_id_requires_valid_ubn():
    assert parse_invoice_text(["賣方：88006141"])["sellerId"] is None
    assert parse_invoice_text(["賣方：88006140"])["sellerId"] == "88006140"


def test_invoice_type():
    assert parse_invoice_text(["電子發票證明聯"])["invoiceType"] == "electronic"
    assert parse_invoice_text(["收銀機統一發票"])["invoiceType"] == "unknown"


# ---------- API ----------

def post_ocr(client, headers, content=b"fake-image", mimetype="image/jpeg"):
    return client.post(
        "/api/invoices/ocr",
        data={"image": (io.BytesIO(content), "photo.jpg", mimetype)},
        content_type="multipart/form-data",
        headers=headers,
    )


def test_api_ocr_success(client, auth_headers, monkeypatch):
    from app.api import invoices as invoices_api

    canned = {
        "number": "FL70604278", "date": "2026-10-10", "randomCode": "7596",
        "totalAmount": 70, "sellerId": "00087966", "period": "11509",
        "invoiceType": "electronic", "found": True, "missing": [], "elapsedMs": 1234,
        "method": "ocr", "qrTexts": [], "engines": {"qr": "wechat", "ocr": "PP-OCRv5"},
    }
    monkeypatch.setattr(invoices_api, "recognize_invoice", lambda data: canned)
    resp = post_ocr(client, auth_headers)
    assert resp.status_code == 200
    assert resp.get_json() == {"result": canned}


def test_api_ocr_requires_token(client):
    assert post_ocr(client, {}).status_code == 401


def test_api_ocr_missing_file(client, auth_headers):
    resp = client.post("/api/invoices/ocr", data={}, content_type="multipart/form-data", headers=auth_headers)
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["error"] == "validation_error"
    assert body["fields"] == {"image": "請上傳圖片"}


def test_api_ocr_wrong_mimetype(client, auth_headers):
    resp = post_ocr(client, auth_headers, mimetype="text/plain")
    assert resp.status_code == 400
    assert "image" in resp.get_json()["fields"]


def test_api_ocr_too_large(client, auth_headers):
    resp = post_ocr(client, auth_headers, content=b"x" * (8 * 1024 * 1024 + 1))
    assert resp.status_code == 413
    assert resp.get_json()["message"] == "圖片太大（上限 8MB）"


def test_api_ocr_unavailable(client, auth_headers, monkeypatch):
    from app.api import invoices as invoices_api
    from app.services.invoice_ocr import OcrUnavailable

    def boom(data):
        raise OcrUnavailable("伺服器沒有安裝文字辨識套件")

    monkeypatch.setattr(invoices_api, "recognize_invoice", boom)
    resp = post_ocr(client, auth_headers)
    assert resp.status_code == 503
    body = resp.get_json()
    assert body["error"] == "ocr_unavailable"
    assert body["message"] == "伺服器沒有安裝文字辨識套件"


def test_api_ocr_garbage_image(client, auth_headers):
    # 亂碼 bytes：用真的 decode_image 解不出圖 → 400
    resp = post_ocr(client, auth_headers, content=b"this is definitely not an image")
    assert resp.status_code == 400
    assert resp.get_json()["fields"] == {"image": "無法讀取圖片"}


def test_recognize_invoice_on_synthetic_image():
    """有裝 rapidocr 才跑：畫一張白底黑字圖，確認整條流程真的讀得到欄位。"""
    pytest.importorskip("rapidocr")
    import cv2
    import numpy as np

    from app.services.invoice_ocr import recognize_invoice

    img = np.full((760, 1100, 3), 255, dtype=np.uint8)
    cv2.putText(img, "FL-70604278", (40, 220), cv2.FONT_HERSHEY_SIMPLEX, 2.5, (0, 0, 0), 5)
    cv2.putText(img, "2026-10-10 12:28:48", (40, 480), cv2.FONT_HERSHEY_SIMPLEX, 2.5, (0, 0, 0), 5)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok

    result = recognize_invoice(buf.tobytes())
    assert result["number"] == "FL70604278"
    assert result["date"] == "2026-10-10"
    assert result["found"] is True
    assert result["method"] == "ocr"
    assert result["qrTexts"] == []
    assert result["engines"]["ocr"] == "PP-OCRv5"
    assert isinstance(result["elapsedMs"], int)


def _tiny_jpeg() -> bytes:
    import cv2
    import numpy as np

    ok, buf = cv2.imencode(".jpg", np.full((40, 120, 3), 255, dtype=np.uint8))
    assert ok
    return buf.tobytes()


def test_recognize_invoice_prefers_left_qr(monkeypatch):
    """讀到左側 QR 就不跑 OCR，欄位全 None 交給前端 einvoice.js 解析。"""
    from app.services import invoice_ocr

    calls = []

    def boom(img):
        calls.append(img)
        raise AssertionError("讀到左側 QR 不應該跑 OCR")

    monkeypatch.setattr(invoice_ocr, "detect_qr_texts", lambda img: [LEFT_QR, "**MM05:1:45"])
    monkeypatch.setattr(invoice_ocr, "_run_ocr", boom)
    monkeypatch.setattr(invoice_ocr, "engine_name", lambda: "wechat-cnn")

    result = invoice_ocr.recognize_invoice(_tiny_jpeg())
    assert result["method"] == "qr"
    assert result["found"] is True
    assert result["missing"] == []
    assert result["number"] is None and result["totalAmount"] is None
    assert result["qrTexts"] == [LEFT_QR, "**MM05:1:45"]
    assert result["engines"] == {"qr": "wechat-cnn", "ocr": None}
    assert calls == []


def test_recognize_invoice_falls_back_to_ocr(monkeypatch):
    """QR 沒解到東西 → 走文字辨識。"""
    from app.services import invoice_ocr

    monkeypatch.setattr(invoice_ocr, "detect_qr_texts", lambda img: [])
    monkeypatch.setattr(invoice_ocr, "engine_name", lambda: "wechat-cnn")
    monkeypatch.setattr(invoice_ocr, "_run_ocr", lambda img: ["FL-70604278", "2026-10-10 12:28:48"])

    result = invoice_ocr.recognize_invoice(_tiny_jpeg())
    assert result["method"] == "ocr"
    assert result["number"] == "FL70604278"
    assert result["qrTexts"] == []
    assert result["engines"]["ocr"] == "PP-OCRv5"


def test_detect_qr_texts_with_real_cnn_model(app):
    """模型檔存在才跑：真的用微信 CNN 模型讀回一張左側 QR 圖（不存在就 skip）。"""
    import cv2
    import numpy as np

    real_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "instance", "models"))
    if not os.path.isfile(os.path.join(real_dir, "wechat_qrcode", "detect.caffemodel")):
        pytest.skip("instance/models/wechat_qrcode 的模型檔不存在")

    qr_img = None
    try:
        import segno

        buf = io.BytesIO()
        segno.make(LEFT_QR, error="m").save(buf, kind="png", scale=6, border=2)
        qr_img = cv2.imdecode(np.frombuffer(buf.getvalue(), np.uint8), cv2.IMREAD_GRAYSCALE)
    except ImportError:
        # 不能為了測試 pip install；沒有 segno 就用 OpenCV 內建的編碼器
        qr_img = cv2.QRCodeEncoder.create().encode(LEFT_QR)

    # 模擬照片：放大 3 倍再貼到白底畫布中間
    qr_img = cv2.resize(qr_img, (qr_img.shape[1] * 3, qr_img.shape[0] * 3), interpolation=cv2.INTER_NEAREST)
    canvas = np.full((qr_img.shape[0] + 80, qr_img.shape[1] + 80), 255, dtype=np.uint8)
    canvas[40:40 + qr_img.shape[0], 40:40 + qr_img.shape[1]] = qr_img

    with app.test_request_context():
        app.config["ML_MODEL_DIR"] = real_dir
        from app.services.qr_detector import detect_qr_texts, engine_name, qr_status

        texts = detect_qr_texts(canvas)

    assert LEFT_QR in texts
    assert engine_name() == "wechat-cnn"
    assert qr_status() == {"available": True, "cnn": True}
