"""財政部電子發票應用 API：載具發票表頭／明細查詢（規格 v2.0，113/5/31）。

送出的表單裡有驗證碼（cardEncrypt），所以這裡的例外訊息和 log
絕對不能帶上任何請求參數，只回報財政部的回應碼。
"""
import math
import time
from datetime import date, datetime, timedelta

import requests
from flask import current_app

from app.utils import TAIPEI, normalize_invoice_number

# 服務端點（表頭查詢與明細查詢共用）
_ENDPOINT_PATH = "/PB2CAPIVAN/invServ/InvServ"
_CARD_TYPE_PHONE = "3J0002"  # 手機條碼
_EXP_TIME_STAMP = "2147483647"  # 永不過期
_MAX_PAGES_PER_SEGMENT = 30  # 每個月份分段最多翻幾頁（防無窮迴圈）

# 財政部回應碼 → (錯誤種類, 中文說明)；沒列到的都當平台錯誤
_ERROR_KINDS = {
    "919": ("invalid_carrier", "手機條碼或驗證碼錯誤"),
    "953": ("invalid_carrier", "手機條碼或驗證碼錯誤"),
    "998": ("app_id", "財政部 AppID 無效或已停權"),
    "429": ("rate_limited", "財政部平台查詢太頻繁，請稍後再試"),
    "950": ("rate_limited", "財政部平台查詢太頻繁，請稍後再試"),
}


class CarrierApiError(Exception):
    """財政部 API 查詢失敗。code 是回應碼字串（網路錯誤用 "network"），kind 是錯誤種類。"""

    def __init__(self, code: str, message: str, kind: str):
        super().__init__(message)
        self.code = str(code)
        self.kind = kind


def _round_amount(value) -> int:
    """金額字串（可能有小數）四捨五入成整數。"""
    return int(math.floor(float(value) + 0.5))


def _shift_month(d: date, months: int) -> date:
    """同一個月的 1 號往前 / 往後移幾個月。"""
    total = d.year * 12 + (d.month - 1) + months
    year, month_zero = divmod(total, 12)
    return date(year, month_zero + 1, 1)


def _month_segments(start: date, end: date) -> list[tuple[date, date]]:
    """把查詢區間依日曆月份切段，例如 9/15～11/3 → 9/15–9/30、10/1–10/31、11/1–11/3。"""
    segments = []
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        next_month = _shift_month(cursor, 1)
        segments.append((max(start, cursor), min(end, next_month - timedelta(days=1))))
        cursor = next_month
    return segments


def earliest_query_date(today: date) -> date:
    """今天可查得的最早日期：本月是奇數月可查近 9 個月（往前推 8 個月）、
    偶數月可查近 8 個月（往前推 7 個月），從那個月 1 號起。"""
    months = 8 if today.month % 2 == 1 else 7
    return _shift_month(today, -months)


def _java_date(inv_date: dict) -> date | None:
    """剖析 Java Date 序列化的 invDate。

    time 是毫秒 epoch，用 Asia/Taipei 換算；沒有 time 才用 year（西元年 − 1900）、
    month（0 起算）、date 組合。
    """
    if not isinstance(inv_date, dict):
        return None
    raw_time = inv_date.get("time")
    if raw_time not in (None, ""):
        try:
            return datetime.fromtimestamp(int(raw_time) / 1000, tz=TAIPEI).date()
        except (TypeError, ValueError, OSError, OverflowError):
            pass
    try:
        return date(int(inv_date["year"]) + 1900, int(inv_date["month"]) + 1, int(inv_date["date"]))
    except (KeyError, TypeError, ValueError):
        return None


def normalize_header(raw: dict) -> dict:
    """表頭查詢的一筆 raw → 正規化格式（與 CSV 匯入一致，items 由呼叫端補）。"""
    inv_date = _java_date(raw.get("invDate"))
    try:
        amount = _round_amount(raw.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0
    return {
        "number": normalize_invoice_number(raw.get("invNum") or ""),
        "date": inv_date,
        "amount": amount,
        "seller": str(raw.get("sellerName") or "").strip(),
        "sellerId": str(raw.get("sellerBan") or "").strip(),
        "status": str(raw.get("invStatus") or "").strip(),
        "donated": bool(str(raw.get("donateMark") or "0") not in ("", "0", "False", "false")),
    }


def _detail_to_item(row: dict) -> dict:
    """明細查詢的一筆 → 發票品項（數字是字串，可能是小數）。"""
    try:
        qty = float(row.get("quantity") or 0)
    except (TypeError, ValueError):
        qty = 0
    try:
        price = float(row.get("unitPrice") or 0)
    except (TypeError, ValueError):
        price = 0
    return {
        "name": str(row.get("description") or "").strip(),
        "qty": int(qty) if qty.is_integer() else qty,
        "price": int(price) if price.is_integer() else price,
    }


class EInvoiceCarrierClient:
    """載具發票查詢客戶端；測試可注入假的 session。"""

    def __init__(self, app_id: str, base_url: str, timeout: float, session=None):
        self.app_id = app_id
        self.base_url = str(base_url).rstrip("/")
        self.timeout = timeout
        self.session = requests.Session() if session is None else session

    def _post(self, params: dict) -> dict:
        url = f"{self.base_url}{_ENDPOINT_PATH}"
        try:
            resp = self.session.post(url, data=params, timeout=self.timeout)
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            # 例外和 log 都不能帶出參數（內含驗證碼）
            raise CarrierApiError("network", "無法連線到財政部電子發票平台", "upstream") from exc
        if not isinstance(payload, dict):
            raise CarrierApiError("network", "財政部平台回應格式不正確", "upstream")
        return payload

    def _api_error(self, payload: dict) -> CarrierApiError:
        code = str(payload.get("code", "") or "")
        kind, message = _ERROR_KINDS.get(code, ("upstream", f"財政部電子發票平台錯誤（代碼 {code or 'unknown'}）"))
        return CarrierApiError(code, message, kind)

    def query_headers(
        self, card_no: str, verify_code: str, start: date, end: date, device_uuid: str, page: int = 1
    ) -> tuple[str, list[dict]]:
        """載具發票表頭查詢；回傳 (回應碼, details)。200 / 996 都正常回傳，其他丟 CarrierApiError。"""
        params = {
            "version": "0.6",
            "cardType": _CARD_TYPE_PHONE,
            "cardNo": card_no,
            "expTimeStamp": _EXP_TIME_STAMP,
            "action": "carrierInvChk",
            "timeStamp": str(int(time.time()) + 10),
            "startDate": start.strftime("%Y/%m/%d"),
            "endDate": end.strftime("%Y/%m/%d"),
            "onlyWinningInv": "N",
            "uuid": device_uuid,
            "appID": self.app_id,
            "cardEncrypt": verify_code,
            "page": str(page),
        }
        payload = self._post(params)
        code = str(payload.get("code", "") or "")
        if code not in ("200", "996"):
            raise self._api_error(payload)
        details = payload.get("details") or []
        return code, details if isinstance(details, list) else []

    def iter_headers(
        self, card_no: str, verify_code: str, start: date, end: date, device_uuid: str
    ) -> list[dict]:
        """依日曆月份分段查出整個區間的表頭，用 invNum 去重。

        200 收下 details 後結束該段；996 收下 details（如果有）並往下一頁；
        996 但 details 是空的就結束該段；其他代碼丟 CarrierApiError。
        """
        collected: list[dict] = []
        seen: set[str] = set()
        for seg_start, seg_end in _month_segments(start, end):
            page = 1
            while page <= _MAX_PAGES_PER_SEGMENT:
                code, details = self.query_headers(
                    card_no, verify_code, seg_start, seg_end, device_uuid, page=page
                )
                for raw in details:
                    number = str(raw.get("invNum") or "").strip()
                    if number and number not in seen:
                        seen.add(number)
                        collected.append(raw)
                if code == "996" and details:
                    page += 1
                    continue
                break
        return collected

    def query_detail(
        self, card_no: str, verify_code: str, inv_num: str, inv_date: date, device_uuid: str
    ) -> list[dict]:
        """載具發票明細查詢，回傳品項列表；失敗丟 CarrierApiError。"""
        params = {
            "version": "0.5",
            "cardType": _CARD_TYPE_PHONE,
            "cardNo": card_no,
            "expTimeStamp": _EXP_TIME_STAMP,
            "action": "carrierInvDetail",
            "timeStamp": str(int(time.time()) + 10),
            "invNum": inv_num,
            "invDate": inv_date.strftime("%Y/%m/%d"),
            "uuid": device_uuid,
            "appID": self.app_id,
            "cardEncrypt": verify_code,
        }
        payload = self._post(params)
        code = str(payload.get("code", "") or "")
        if code != "200":
            raise self._api_error(payload)
        details = payload.get("details") or []
        return details if isinstance(details, list) else []


def make_client() -> EInvoiceCarrierClient:
    """用目前 app 設定建立財政部載具 API 客戶端（測試可 monkeypatch EInvoiceCarrierClient）。"""
    return EInvoiceCarrierClient(
        current_app.config["EINVOICE_APP_ID"],
        current_app.config["EINVOICE_API_BASE"],
        current_app.config["EINVOICE_TIMEOUT_SECONDS"],
    )
