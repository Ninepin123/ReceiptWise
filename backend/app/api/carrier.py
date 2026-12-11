"""手機條碼載具：綁定／解除、財政部 API 同步、CSV 匯入。"""
import re
import uuid as uuidlib
from datetime import date

from cryptography.fernet import InvalidToken
from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import jwt_required

from app.api import current_user
from app.errors import ApiError
from app.extensions import db
from app.models import Carrier
from app.services.carrier_api import CarrierApiError, earliest_query_date, make_client
from app.services.carrier_csv import CarrierFileError, parse_carrier_file
from app.services.carrier_import import import_invoices, sync_carrier
from app.services.carrier_secret import encrypt_secret
from app.utils import parse_date, today_taipei, utcnow

bp = Blueprint("carrier", __name__)

# 手機條碼：/ 開頭加 7 碼（數字、大寫字母與 . + -）
CARD_NO_RE = re.compile(r"^/[0-9A-Z.+\-]{7}$")
IMPORT_MAX_BYTES = 2 * 1024 * 1024


def _find_carrier(user) -> Carrier | None:
    return Carrier.query.filter_by(user_id=user.id).first()


def _previous_month_start(today) -> date:
    """上個月 1 號（同步的預設起始日）。"""
    year, month = today.year, today.month - 1
    if month == 0:
        year, month = year - 1, 12
    return date(year, month, 1)


@bp.get("/carrier")
@jwt_required()
def get_carrier():
    user = current_user()
    carrier = _find_carrier(user)
    return jsonify(
        {
            "carrier": carrier.to_dict() if carrier is not None else None,
            "apiAvailable": bool(current_app.config["EINVOICE_APP_ID"]),
        }
    )


@bp.put("/carrier")
@jwt_required()
def bind_carrier():
    """綁定（或更新）手機條碼＋驗證碼。有 AppID 時先用表頭查詢驗證一輪。"""
    user = current_user()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError("validation_error", "請求內容必須是 JSON 物件", 400)

    fields = {}
    card_no = re.sub(r"\s+", "", str(data.get("cardNo") or "")).upper()
    if not CARD_NO_RE.match(card_no):
        fields["cardNo"] = "手機條碼格式不正確（/ 開頭加 7 碼）"

    verify_code = data.get("verifyCode")
    if not isinstance(verify_code, str) or not 1 <= len(verify_code.strip()) <= 16:
        fields["verifyCode"] = "請輸入手機條碼驗證碼"
    else:
        verify_code = verify_code.strip()

    if fields:
        raise ApiError("validation_error", "載具資料格式不正確", 400, fields)

    carrier = _find_carrier(user)
    device_uuid = carrier.device_uuid if carrier is not None else str(uuidlib.uuid4())

    verified = None  # 沒有 API 時無法驗證
    if current_app.config["EINVOICE_APP_ID"]:
        today = today_taipei()
        try:
            make_client().query_headers(
                card_no, verify_code, today.replace(day=1), today, device_uuid
            )
            verified = True
        except CarrierApiError as exc:
            if exc.kind == "invalid_carrier":
                # 驗證碼或條碼錯誤：不儲存
                raise ApiError("invalid_carrier", "手機條碼或驗證碼錯誤", 400)
            if exc.kind == "app_id":
                raise ApiError("carrier_api_unavailable", "財政部 AppID 無效或已停權", 503)
            # 查詢太頻繁或平台錯誤：仍然儲存，回 verified: false
            verified = False

    if carrier is None:
        carrier = Carrier(user_id=user.id, device_uuid=device_uuid)
        status = 201
    else:
        status = 200
    carrier.card_no = card_no
    carrier.verify_code_encrypted = encrypt_secret(verify_code)
    carrier.updated_at = utcnow()
    db.session.add(carrier)
    db.session.commit()

    return jsonify({"carrier": carrier.to_dict(), "verified": verified}), status


@bp.delete("/carrier")
@jwt_required()
def delete_carrier():
    """解除綁定（刪除加密的驗證碼）；已匯入的發票不動。不存在也回 204。"""
    user = current_user()
    carrier = _find_carrier(user)
    if carrier is not None:
        db.session.delete(carrier)
        db.session.commit()
    return "", 204


@bp.post("/carrier/sync")
@jwt_required()
def sync():
    """用財政部 API 同步雲端發票（預設上個月 1 號到今天）。"""
    user = current_user()
    if not current_app.config["EINVOICE_APP_ID"]:
        raise ApiError(
            "carrier_api_unavailable",
            "伺服器尚未設定財政部電子發票 API（AppID），請改用 CSV 匯入",
            503,
        )
    carrier = _find_carrier(user)
    if carrier is None:
        raise ApiError("carrier_not_bound", "請先綁定手機條碼載具", 400)

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}

    today = today_taipei()
    fields = {}
    start = end = None
    if data.get("startDate") is not None:
        start = parse_date(data.get("startDate"))
        if start is None:
            fields["startDate"] = "日期格式必須是 YYYY-MM-DD"
    if data.get("endDate") is not None:
        end = parse_date(data.get("endDate"))
        if end is None:
            fields["endDate"] = "日期格式必須是 YYYY-MM-DD"

    earliest = earliest_query_date(today)
    start = start or _previous_month_start(today)
    end = end or today
    if start > end:
        fields["startDate"] = "開始日期不能晚於結束日期"
    if end > today:
        fields["endDate"] = "結束日期不能超過今天"
    if start < earliest:
        fields["startDate"] = (
            f"財政部平台只能查到 {earliest.isoformat()} 之後的發票"
        )
    if fields:
        raise ApiError("validation_error", "同步範圍格式不正確", 400, fields)

    cooldown = float(current_app.config["CARRIER_SYNC_COOLDOWN_SECONDS"])
    if (
        cooldown > 0
        and carrier.last_synced_at is not None
        and (utcnow() - carrier.last_synced_at).total_seconds() < cooldown
    ):
        raise ApiError("carrier_rate_limited", "同步太頻繁，請稍後再試", 429)

    try:
        result = sync_carrier(user, carrier, start, end)
    except InvalidToken:
        # CARRIER_SECRET_KEY 換過，解不開已儲存的驗證碼 → 請使用者重新綁定
        raise ApiError("invalid_carrier", "無法讀取已儲存的驗證碼，請重新綁定手機條碼", 400)
    except CarrierApiError as exc:
        error_map = {
            "invalid_carrier": ("invalid_carrier", "手機條碼或驗證碼錯誤", 400),
            "app_id": ("carrier_api_unavailable", "財政部 AppID 無效或已停權", 503),
            "rate_limited": ("carrier_rate_limited", "財政部平台查詢太頻繁，請稍後再試", 429),
            "upstream": ("carrier_api_error", "財政部電子發票平台暫時無法使用，請稍後再試", 502),
        }
        code, message, status = error_map.get(
            exc.kind, ("carrier_api_error", "財政部電子發票平台暫時無法使用，請稍後再試", 502)
        )
        raise ApiError(code, message, status) from exc

    return jsonify(result)


@bp.post("/carrier/import")
@jwt_required()
def import_csv():
    """上傳財政部平台匯出的 CSV（不需要綁定、不需要 AppID）。"""
    user = current_user()
    file = request.files.get("file")
    if file is None or not file.filename:
        raise ApiError("validation_error", "請上傳 CSV 檔", 400, {"file": "請上傳 CSV 檔"})
    data = file.read()
    if len(data) > IMPORT_MAX_BYTES:
        raise ApiError("validation_error", "檔案太大（上限 2MB）", 413, {"file": "檔案太大（上限 2MB）"})

    try:
        parsed = parse_carrier_file(data)
    except CarrierFileError as exc:
        raise ApiError("validation_error", str(exc), 400, {"file": str(exc)})
    if not parsed:
        raise ApiError(
            "validation_error", "檔案裡沒有可匯入的發票", 400, {"file": "檔案裡沒有可匯入的發票"}
        )

    return jsonify(import_invoices(user, parsed))
