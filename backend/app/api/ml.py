"""機器學習相關 API：消費分類建議、模型狀態。"""
from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required

from app.api import current_user
from app.errors import ApiError
from app.services.categorizer import categorizer_status, suggest_categories
from app.services.invoice_ocr import ocr_status
from app.services.qr_detector import qr_status

bp = Blueprint("ml", __name__)

MAX_ENTRIES = 200
MAX_SELLER_CHARS = 100
MAX_ITEMS = 30
MAX_ITEM_CHARS = 100


def _clean_entries(data) -> list[dict]:
    """驗證並整理 entries；不合法丟 validation_error。"""
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ENTRIES:
        raise ApiError(
            "validation_error", "entries 必須是 1 到 200 筆的陣列",
            400, {"entries": "entries 必須是 1 到 200 筆的陣列"},
        )

    cleaned = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ApiError("validation_error", "每筆 entry 必須是物件", 400, {"entries": "每筆必須是 {seller, items} 物件"})
        seller = entry.get("seller")
        if seller is None:
            seller = ""
        if not isinstance(seller, str):
            raise ApiError("validation_error", "seller 必須是字串", 400, {"entries": "seller 必須是字串"})
        items = entry.get("items")
        if items is None:
            items = []
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise ApiError("validation_error", "items 必須是字串陣列", 400, {"entries": "items 必須是字串陣列"})
        cleaned.append({
            "seller": seller.strip()[:MAX_SELLER_CHARS],
            "items": [item.strip()[:MAX_ITEM_CHARS] for item in items[:MAX_ITEMS]],
        })
    return cleaned


@bp.post("/categorize")
@jwt_required()
def categorize():
    """批次分類建議：掃描發票表單自動帶分類、載具大量匯入時用。"""
    data = request.get_json(silent=True)
    entries = _clean_entries(data)
    results = suggest_categories(current_user().id, entries)
    return jsonify({"results": results})


@bp.get("/ml/status")
@jwt_required()
def ml_status():
    """三個機器學習模型（QR 偵測、OCR、分類器）的狀態；不會真的載入模型。"""
    return jsonify({
        "qr": qr_status(),
        "ocr": ocr_status(),
        "categorizer": categorizer_status(),
    })
