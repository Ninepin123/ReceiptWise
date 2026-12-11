"""把財政部 API / CSV 匯出的載具發票寫進資料庫，同時建立一筆支出（自動分類）。"""
import json
import re
import time
import uuid as uuidlib

from flask import current_app

from app.extensions import db
from app.models import Carrier, Invoice, Transaction
from app.services.carrier_api import CarrierApiError, _detail_to_item, make_client, normalize_header
from app.services.carrier_secret import decrypt_secret
from app.services.lottery import check_invoice
from app.utils import date_to_period, is_valid_invoice_number, normalize_invoice_number, utcnow

# 支出分類（與前端 constants.js 一致）
CATEGORIES = ("餐飲", "交通", "娛樂", "購物", "居家", "醫療", "教育", "其他")


def _categorize(user_id, entries: list[dict]) -> list[dict]:
    """批次分類（ML 模組提供）。模組還沒好或執行失敗時全部回「其他」。"""
    fallback = [{"category": "其他", "confidence": 0.0, "method": "fallback"} for _ in entries]
    try:
        from app.services.categorizer import suggest_categories
    except ImportError:
        return fallback
    try:
        results = suggest_categories(user_id, entries)
    except Exception:
        return fallback
    if not isinstance(results, list) or len(results) != len(entries):
        return fallback
    return results


def _note_from_items(items: list[dict]) -> str:
    """支出備註：載具匯入：品名、品名……（截 255 字；沒有品項就只寫「載具匯入」）。"""
    names = [str(item.get("name") or "").strip() for item in items]
    names = [name for name in names if name]
    if not names:
        return "載具匯入"
    return ("載具匯入：" + "、".join(names))[:255]


def import_invoices(user, parsed: list[dict]) -> dict:
    """匯入正規化發票（{"number","date","amount","seller","sellerId","status","items"}）。

    狀態含「作廢」或號碼不合法（捐贈發票被遮蔽）→ 略過；同批重複號碼只處理一次；
    已存在的發票不重複建立，但 seller／seller_id／items 缺空時補上（enriched）。
    新發票會對獎，金額 > 0 時建立一筆支出。最後一次 commit。
    """
    summary = {
        "fetched": len(parsed),
        "imported": 0,
        "transactionsCreated": 0,
        "skippedExisting": 0,
        "skippedVoid": 0,
        "skippedInvalid": 0,
        "enriched": 0,
        "detailsFailed": 0,  # 由 sync 流程覆寫（CSV 匯入為 0）
    }

    seen: set[str] = set()
    new_invoices: list[Invoice] = []
    for record in parsed:
        if "作廢" in str(record.get("status") or ""):
            summary["skippedVoid"] += 1
            continue

        number = normalize_invoice_number(record.get("number") or "")
        invoice_date = record.get("date")
        if not is_valid_invoice_number(number) or invoice_date is None:
            summary["skippedInvalid"] += 1
            continue
        if number in seen:
            continue  # 同一批重複號碼只處理一次
        seen.add(number)

        existing = Invoice.query.filter_by(user_id=user.id, number=number).first()
        if existing is not None:
            if _enrich_invoice(existing, record):
                summary["enriched"] += 1
            else:
                summary["skippedExisting"] += 1
            continue

        invoice = Invoice(
            id=str(uuidlib.uuid4()),
            user_id=user.id,
            number=number,
            date=invoice_date,
            period=date_to_period(invoice_date),
            amount=int(record.get("amount") or 0),
            seller=str(record.get("seller") or "").strip()[:100],
            seller_id=str(record.get("sellerId") or "").strip()[:8],
            random_code="",
            items=json.dumps(record.get("items") or [], ensure_ascii=False),
            source="carrier",
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        check_invoice(invoice)  # 該期有獎號就立刻對獎（中獎會建立通知）
        db.session.add(invoice)
        new_invoices.append(invoice)
        summary["imported"] += 1

    # 新發票的支出分類：一次批次呼叫
    entries = [
        {
            "seller": invoice.seller,
            "items": [str(item.get("name") or "") for item in json.loads(invoice.items)],
        }
        for invoice in new_invoices
    ]
    suggestions = _categorize(user.id, entries)

    transactions: list[Transaction] = []
    for invoice, suggestion in zip(new_invoices, suggestions):
        if invoice.amount <= 0:
            continue
        category = str((suggestion or {}).get("category") or "其他")
        if category not in CATEGORIES:
            category = "其他"
        # 標題用精簡店名（去掉「股份有限公司」及其後的分公司字樣），發票上仍保留全名
        short_seller = re.sub(r"(?:股份)?有限公司.*$", "", invoice.seller).strip()
        title = short_seller or invoice.seller or f"電子發票 {invoice.number[:2]}-{invoice.number[2:]}"
        items = json.loads(invoice.items)
        tx = Transaction(
            id=str(uuidlib.uuid4()),
            user_id=user.id,
            type="expense",
            title=title[:100],
            category=category,
            amount=invoice.amount,
            date=invoice.date,
            note=_note_from_items(items),
            invoice_id=invoice.id,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.session.add(tx)
        transactions.append(tx)
        summary["transactionsCreated"] += 1

    db.session.commit()
    return {
        "summary": summary,
        "invoices": [invoice.to_dict() for invoice in new_invoices],
        "transactions": [tx.to_dict() for tx in transactions],
    }


def _enrich_invoice(invoice: Invoice, record: dict) -> bool:
    """既有發票缺 seller／seller_id／items 時，用匯入資料補上（有補到才動 updated_at）。"""
    changed = False
    if not invoice.seller and str(record.get("seller") or "").strip():
        invoice.seller = str(record["seller"]).strip()[:100]
        changed = True
    if not invoice.seller_id and str(record.get("sellerId") or "").strip():
        invoice.seller_id = str(record["sellerId"]).strip()[:8]
        changed = True
    if json.loads(invoice.items or "[]") == [] and record.get("items"):
        invoice.items = json.dumps(record["items"], ensure_ascii=False)
        changed = True
    if changed:
        invoice.updated_at = utcnow()
        db.session.add(invoice)
    return changed


def sync_carrier(user, carrier: Carrier, start, end) -> dict:
    """載具同步：表頭查詢 → 逐張明細查詢 → 匯入，最後更新綁定的同步時間與摘要。"""
    verify_code = decrypt_secret(carrier.verify_code_encrypted)
    client = make_client()

    raw_headers = client.iter_headers(carrier.card_no, verify_code, start, end, carrier.device_uuid)

    max_details = int(current_app.config["CARRIER_MAX_DETAILS"])
    delay = float(current_app.config["CARRIER_DETAIL_DELAY_SECONDS"])
    parsed: list[dict] = []
    details_failed = 0
    queried = 0
    for raw in raw_headers:
        record = normalize_header(raw)
        parsed.append(record)
        number, invoice_date = record.get("number"), record.get("date")
        can_import = (
            queried < max_details
            and number
            and invoice_date is not None
            and "作廢" not in (record.get("status") or "")
        )
        if not can_import:
            continue
        try:
            rows = client.query_detail(
                carrier.card_no, verify_code, number, invoice_date, carrier.device_uuid
            )
            record["items"] = [_detail_to_item(row) for row in rows]
            queried += 1
            if delay > 0:
                time.sleep(delay)
        except CarrierApiError as exc:
            # 單張明細失敗只記 detailsFailed，用表頭資料繼續；rate limit 就停止查剩下的明細
            details_failed += 1
            if exc.kind == "rate_limited":
                queried = max_details
            else:
                queried += 1

    result = import_invoices(user, parsed)
    summary = {**result["summary"], "detailsFailed": details_failed}
    range_summary = {"startDate": start.isoformat(), "endDate": end.isoformat()}
    result["summary"] = {**summary, "range": range_summary}

    carrier.last_synced_at = utcnow()
    carrier.last_sync_summary = json.dumps({**summary, "range": range_summary}, ensure_ascii=False)
    db.session.add(carrier)
    db.session.commit()
    return result
