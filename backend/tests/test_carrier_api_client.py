"""財政部載具 API 客戶端：參數、分月切段、分頁、錯誤碼對應、Java Date 換算、可查範圍。

全部用假的 session，不連網路。
"""
import time
from datetime import date, datetime

import pytest
import requests

from app.services.carrier_api import (
    CarrierApiError,
    EInvoiceCarrierClient,
    earliest_query_date,
    normalize_header,
)
from app.utils import TAIPEI

CARD_NO = "/AB56P5Q"
VERIFY = "super-secret-99"
UUID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, data=None, timeout=None):
        self.calls.append({"url": url, "data": dict(data), "timeout": timeout})
        if not self.responses:
            raise AssertionError("超出預期的 API 呼叫次數")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    @property
    def last(self):
        return self.calls[-1]


def make_client(session):
    return EInvoiceCarrierClient("TESTAPP", "https://api.example.gov.tw", 15.0, session=session)


def header_response(details=None, code="200"):
    return FakeResponse({"v": "0.6", "code": code, "msg": "", "details": details or []})


def raw_header(inv_num, inv_date=None, amount="120", seller="好食光便當店", ban="12345678", status="已確認"):
    return {
        "rowNum": 1,
        "invNum": inv_num,
        "cardType": "3J0002",
        "cardNo": CARD_NO,
        "sellerName": seller,
        "invStatus": status,
        "amount": amount,
        "invPeriod": "11509",
        "sellerBan": ban,
        "invoiceTime": "10:30:00",
        "donateMark": 0,
        "invDate": inv_date if inv_date is not None else {"year": 126, "month": 9, "date": 18},
    }


def test_query_headers_params():
    session = FakeSession(header_response([raw_header("AB12345678")]))
    client = make_client(session)
    code, details = client.query_headers(
        CARD_NO, VERIFY, date(2026, 10, 1), date(2026, 10, 31), UUID, page=2
    )
    assert code == "200"
    assert len(details) == 1

    call = session.last
    assert call["url"] == "https://api.example.gov.tw/PB2CAPIVAN/invServ/InvServ"
    data = call["data"]
    # 這兩個 action 規格上不需要 signature，絕對不送
    assert "signature" not in data
    assert data["version"] == "0.6"
    assert data["action"] == "carrierInvChk"
    assert data["cardType"] == "3J0002"
    assert data["cardNo"] == CARD_NO
    assert data["expTimeStamp"] == "2147483647"
    assert data["startDate"] == "2026/10/01"
    assert data["endDate"] == "2026/10/31"
    assert data["onlyWinningInv"] == "N"
    assert data["uuid"] == UUID
    assert data["appID"] == "TESTAPP"
    assert data["cardEncrypt"] == VERIFY
    assert data["page"] == "2"
    # timeStamp 是現在 Unix 秒數 + 10
    assert data["timeStamp"].isdigit()
    assert int(data["timeStamp"]) >= int(time.time()) + 9
    assert call["timeout"] == 15.0


def test_query_detail_params():
    session = FakeSession(
        FakeResponse(
            {
                "v": "0.5",
                "code": "200",
                "msg": "",
                "invNum": "AB12345678",
                "details": [
                    {"rowNum": 1, "description": "雞腿便當", "quantity": "1", "unitPrice": "120.00", "amount": "120.00"}
                ],
            }
        )
    )
    client = make_client(session)
    rows = client.query_detail(CARD_NO, VERIFY, "AB12345678", date(2026, 10, 18), UUID)

    assert rows[0]["description"] == "雞腿便當"
    data = session.last["data"]
    assert "signature" not in data
    assert data["version"] == "0.5"
    assert data["action"] == "carrierInvDetail"
    assert data["invNum"] == "AB12345678"
    assert data["invDate"] == "2026/10/18"
    assert data["cardEncrypt"] == VERIFY
    assert data["appID"] == "TESTAPP"


def test_iter_headers_splits_by_calendar_month():
    session = FakeSession(header_response(), header_response(), header_response())
    client = make_client(session)
    client.iter_headers(CARD_NO, VERIFY, date(2026, 9, 15), date(2026, 11, 3), UUID)

    ranges = [(call["data"]["startDate"], call["data"]["endDate"]) for call in session.calls]
    assert ranges == [
        ("2026/09/15", "2026/09/30"),
        ("2026/10/01", "2026/10/31"),
        ("2026/11/01", "2026/11/03"),
    ]
    # 每段都從 page 1 開始
    assert all(call["data"]["page"] == "1" for call in session.calls)


def test_iter_headers_996_pagination_and_dedup():
    session = FakeSession(
        header_response([raw_header("AB11111111")], code="996"),
        header_response([raw_header("AB22222222")], code=996),  # 回應碼可能是數字
        header_response(),  # 200 空 → 結束第一段
        header_response([raw_header("AB11111111")], code="200"),  # 和別段重複
    )
    client = make_client(session)
    collected = client.iter_headers(CARD_NO, VERIFY, date(2026, 9, 1), date(2026, 10, 31), UUID)

    # 第一段翻 3 頁（996 → 996 → 200）、第二段 1 頁；重複的 invNum 只留一筆
    assert [raw["invNum"] for raw in collected] == ["AB11111111", "AB22222222"]
    assert [call["data"]["page"] for call in session.calls] == ["1", "2", "3", "1"]
    assert session.calls[1]["data"]["startDate"] == "2026/09/01"  # 同段同範圍
    assert session.calls[3]["data"]["startDate"] == "2026/10/01"


def test_iter_headers_996_with_empty_details_ends_segment():
    session = FakeSession(
        header_response([raw_header("AB11111111")], code="996"),
        header_response([], code="996"),  # 996 但沒有 details → 結束該段
    )
    client = make_client(session)
    collected = client.iter_headers(CARD_NO, VERIFY, date(2026, 10, 1), date(2026, 10, 31), UUID)
    assert [raw["invNum"] for raw in collected] == ["AB11111111"]
    assert len(session.calls) == 2  # 不會再查第 3 頁


@pytest.mark.parametrize(
    "code,kind",
    [
        ("919", "invalid_carrier"),
        ("953", "invalid_carrier"),
        (998, "app_id"),
        ("429", "rate_limited"),
        ("950", "rate_limited"),
        ("951", "upstream"),
        ("500", "upstream"),
        ("999", "upstream"),
    ],
)
def test_error_codes_map_to_kind(code, kind):
    session = FakeSession(FakeResponse({"v": "0.6", "code": code, "msg": "錯誤"}))
    client = make_client(session)
    with pytest.raises(CarrierApiError) as exc_info:
        client.query_headers(CARD_NO, VERIFY, date(2026, 10, 1), date(2026, 10, 31), UUID)
    assert exc_info.value.kind == kind
    assert str(exc_info.value.code) == str(code)


def test_network_error():
    session = FakeSession(requests.ConnectionError("連不上"))
    client = make_client(session)
    with pytest.raises(CarrierApiError) as exc_info:
        client.query_headers(CARD_NO, VERIFY, date(2026, 10, 1), date(2026, 10, 31), UUID)
    assert exc_info.value.code == "network"
    assert exc_info.value.kind == "upstream"


def test_non_json_response():
    session = FakeSession(FakeResponse(ValueError("not json")))
    client = make_client(session)
    with pytest.raises(CarrierApiError) as exc_info:
        client.query_detail(CARD_NO, VERIFY, "AB12345678", date(2026, 10, 18), UUID)
    assert exc_info.value.code == "network"


def test_error_message_never_contains_verify_code():
    session = FakeSession(FakeResponse({"code": "500", "msg": "爆炸"}))
    client = make_client(session)
    with pytest.raises(CarrierApiError) as exc_info:
        client.iter_headers(CARD_NO, VERIFY, date(2026, 10, 1), date(2026, 10, 31), UUID)
    assert VERIFY not in str(exc_info.value)
    assert VERIFY not in repr(exc_info.value)


def test_normalize_header_java_date_from_epoch_millis():
    # 2026-10-18 00:00 Asia/Taipei 的毫秒 epoch
    millis = int(datetime(2026, 10, 18, 0, 0, 0, tzinfo=TAIPEI).timestamp() * 1000)
    raw = raw_header("AB12345678", inv_date={"year": "126", "month": "9", "date": "18", "time": millis})
    record = normalize_header(raw)
    assert record["date"] == date(2026, 10, 18)


def test_normalize_header_java_date_fallback_fields():
    # year 是西元年 − 1900、month 從 0 起算（例：2012-01-05）
    raw = raw_header("AB12345678", inv_date={"year": 112, "month": 0, "date": 5})
    record = normalize_header(raw)
    assert record["date"] == date(2012, 1, 5)


def test_normalize_header_fields():
    raw = raw_header("ab-12345678", amount="56.5", seller=" 便當店 ", status="已確認")
    record = normalize_header(raw)
    assert record["number"] == "AB12345678"
    assert record["amount"] == 57  # 四捨五入
    assert record["seller"] == "便當店"
    assert record["sellerId"] == "12345678"
    assert record["status"] == "已確認"
    assert record["donated"] is False

    donated = normalize_header({**raw, "donateMark": "1"})
    assert donated["donated"] is True


@pytest.mark.parametrize(
    "today,expected",
    [
        (date(2026, 7, 15), date(2025, 11, 1)),  # 奇數月：可查近 9 個月
        (date(2026, 7, 1), date(2025, 11, 1)),
        (date(2026, 6, 15), date(2025, 11, 1)),  # 偶數月：可查近 8 個月
        (date(2026, 1, 10), date(2025, 5, 1)),  # 跨年
        (date(2026, 2, 10), date(2025, 7, 1)),
        (date(2026, 12, 25), date(2026, 5, 1)),
    ],
)
def test_earliest_query_date(today, expected):
    assert earliest_query_date(today) == expected
