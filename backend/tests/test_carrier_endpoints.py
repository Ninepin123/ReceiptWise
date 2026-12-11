"""載具 API：綁定／解除、CSV 匯入、同步（假 client，不連網路）、驗證碼保密。"""
import io
import os
import uuid as uuidlib
from datetime import timedelta

import pytest

from app.models import Carrier
from app.services.carrier_api import CarrierApiError
from app.services.carrier_secret import decrypt_secret
from app.utils import today_taipei

FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

BIND_BODY = {"cardNo": "/RxW4c33", "verifyCode": "secret-99"}


def load_csv(name: str) -> bytes:
    with open(os.path.join(FIXTURES_DIR, name), "rb") as f:
        return f.read()


def post_csv(client, headers, content: bytes, filename: str = "carrier.csv"):
    return client.post(
        "/api/carrier/import",
        data={"file": (io.BytesIO(content), filename)},
        headers=headers,
        content_type="multipart/form-data",
    )


@pytest.fixture()
def categorize_food(monkeypatch):
    """把分類換成固定的「餐飲」（不依賴真的分類器）。"""
    from app.services import carrier_import

    calls = []

    def fake(user_id, entries):
        calls.extend(entries)
        return [{"category": "餐飲", "confidence": 0.9, "method": "test"} for _ in entries]

    monkeypatch.setattr(carrier_import, "_categorize", fake)
    return calls


@pytest.fixture()
def fake_carrier(monkeypatch):
    """把 EInvoiceCarrierClient 換成假貨（可由測試設定回傳資料）。"""
    from app.services import carrier_api

    class FakeClient:
        raw_headers = []
        details = {}  # invNum -> 明細 rows 或 CarrierApiError
        header_error = None  # iter_headers 丟的錯
        verify_error = None  # 綁定驗證 query_headers 丟的錯
        created = []

        def __init__(self, app_id, base_url, timeout, session=None):
            self.header_calls = []
            self.detail_calls = []
            FakeClient.created.append(self)

        def query_headers(self, card_no, verify_code, start, end, device_uuid, page=1):
            if FakeClient.verify_error is not None:
                raise FakeClient.verify_error
            return "200", []

        def iter_headers(self, card_no, verify_code, start, end, device_uuid):
            if FakeClient.header_error is not None:
                raise FakeClient.header_error
            return list(FakeClient.raw_headers)

        def query_detail(self, card_no, verify_code, inv_num, inv_date, device_uuid):
            self.detail_calls.append(inv_num)
            result = FakeClient.details.get(inv_num, [])
            if isinstance(result, Exception):
                raise result
            return result

    monkeypatch.setattr(carrier_api, "EInvoiceCarrierClient", FakeClient)
    return FakeClient


def raw_header(inv_num, year=126, month=9, day=18, amount="120", seller="好食光便當店", status="已確認"):
    return {
        "invNum": inv_num,
        "sellerName": seller,
        "sellerBan": "12345678",
        "invStatus": status,
        "amount": amount,
        "donateMark": 0,
        "invDate": {"year": year, "month": month, "date": day},
    }


def bind(client, headers, body=None):
    return client.put("/api/carrier", json=body or BIND_BODY, headers=headers)


# ---- 綁定 ----


def test_get_carrier_empty(client, auth_headers):
    resp = client.get("/api/carrier", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["carrier"] is None
    assert body["apiAvailable"] is False


def test_bind_validates_fields(client, auth_headers):
    cases = [
        ({"cardNo": "ABC12345", "verifyCode": "x"}, "cardNo"),
        ({"cardNo": "/abc123", "verifyCode": "x"}, "cardNo"),  # 少一碼
        ({"cardNo": "/abc12345", "verifyCode": "x"}, "cardNo"),  # 多一碼
        ({"cardNo": "/AB56P5Q", "verifyCode": ""}, "verifyCode"),
        ({"cardNo": "/AB56P5Q", "verifyCode": "x" * 17}, "verifyCode"),
        ({"cardNo": "/AB56P5Q"}, "verifyCode"),
    ]
    for body, field in cases:
        resp = client.put("/api/carrier", json=body, headers=auth_headers)
        assert resp.status_code == 400, body
        assert field in resp.get_json()["fields"], body


def test_bind_without_api_stores_encrypted_verify_code(app, client, auth_headers):
    resp = bind(client, auth_headers)
    assert resp.status_code == 201
    body = resp.get_json()
    assert body["verified"] is None  # 沒有 AppID 無法驗證
    assert body["carrier"]["cardNo"] == "/RXW4C33"  # 轉大寫

    # 回應裡絕對不能出現驗證碼
    assert "secret-99" not in resp.get_data(as_text=True)

    with app.app_context():
        carrier = Carrier.query.filter_by(card_no="/RXW4C33").one()
        assert carrier.verify_code_encrypted != "secret-99"
        assert decrypt_secret(carrier.verify_code_encrypted) == "secret-99"
        assert len(carrier.device_uuid) == 36

    # GET 也不會漏
    resp = client.get("/api/carrier", headers=auth_headers)
    assert "secret-99" not in resp.get_data(as_text=True)
    assert resp.get_json()["carrier"]["cardNo"] == "/RXW4C33"


def test_bind_update_keeps_device_uuid(app, client, auth_headers):
    assert bind(client, auth_headers).status_code == 201
    with app.app_context():
        original = Carrier.query.one().device_uuid

    resp = bind(client, auth_headers, {"cardNo": "/ZZ98765", "verifyCode": "new-secret"})
    assert resp.status_code == 200
    assert resp.get_json()["carrier"]["cardNo"] == "/ZZ98765"
    with app.app_context():
        assert Carrier.query.count() == 1  # 還是同一筆（unique user_id）
        assert Carrier.query.one().device_uuid == original


def test_delete_carrier(app, client, auth_headers):
    bind(client, auth_headers)
    assert client.delete("/api/carrier", headers=auth_headers).status_code == 204
    assert client.get("/api/carrier", headers=auth_headers).get_json()["carrier"] is None
    # 不存在也 204
    assert client.delete("/api/carrier", headers=auth_headers).status_code == 204
    with app.app_context():
        assert Carrier.query.count() == 0


def test_carrier_isolation_between_users(client, auth_headers, other_headers):
    bind(client, auth_headers)
    # 使用者 B 看不到 A 的綁定
    assert client.get("/api/carrier", headers=other_headers).get_json()["carrier"] is None
    # B 綁自己的
    resp = bind(client, other_headers, {"cardNo": "/OTHER01", "verifyCode": "b-pass"})
    assert resp.status_code == 201
    # A 解綁不影響 B
    client.delete("/api/carrier", headers=auth_headers)
    assert client.get("/api/carrier", headers=other_headers).get_json()["carrier"]["cardNo"] == "/OTHER01"


def test_bind_verification_with_api(app, client, auth_headers, fake_carrier):
    app.config["EINVOICE_APP_ID"] = "TEST"
    fake_carrier.verify_error = None
    resp = bind(client, auth_headers)
    assert resp.status_code == 201
    assert resp.get_json()["verified"] is True

    # 驗證碼錯誤 → 400 而且不儲存
    fake_carrier.verify_error = CarrierApiError("919", "手機條碼或驗證碼錯誤", "invalid_carrier")
    resp = bind(client, auth_headers, {"cardNo": "/BADCODE", "verifyCode": "wrong"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "invalid_carrier"
    assert client.get("/api/carrier", headers=auth_headers).get_json()["carrier"]["cardNo"] == "/RXW4C33"

    # 查詢太頻繁 → 仍然儲存，verified false
    fake_carrier.verify_error = CarrierApiError("950", "太頻繁", "rate_limited")
    resp = bind(client, auth_headers, {"cardNo": "/SLOW123", "verifyCode": "ok"})
    assert resp.status_code == 200
    assert resp.get_json()["verified"] is False
    assert resp.get_json()["carrier"]["cardNo"] == "/SLOW123"

    # AppID 停權 → 503
    fake_carrier.verify_error = CarrierApiError("998", "停權", "app_id")
    assert bind(client, auth_headers).status_code == 503


# ---- CSV 匯入 ----


def test_import_csv_creates_invoices_and_transactions(client, auth_headers, categorize_food):
    resp = post_csv(client, auth_headers, load_csv("carrier_monthly.csv"))
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    summary = body["summary"]
    assert summary["fetched"] == 4
    assert summary["imported"] == 3  # 作廢的略過
    assert summary["skippedVoid"] == 1
    assert summary["transactionsCreated"] == 3
    assert summary["detailsFailed"] == 0

    invoices = client.get("/api/invoices", headers=auth_headers).get_json()["invoices"]
    assert {inv["number"] for inv in invoices} == {"AB12345678", "CD22222222", "GH44444444"}
    assert all(inv["source"] == "carrier" for inv in invoices)
    assert all(inv["randomCode"] == "" for inv in invoices)

    transactions = client.get("/api/transactions", headers=auth_headers).get_json()["transactions"]
    by_title = {tx["title"]: tx for tx in transactions}
    assert by_title["好食光便當店"]["category"] == "餐飲"  # 分類結果
    assert by_title["好食光便當店"]["note"] == "載具匯入：雞腿便當"
    assert by_title["好食光便當店"]["amount"] == 120
    discount = by_title["大樹生鮮超市"]
    assert discount["amount"] == 235
    assert discount["note"] == "載具匯入：鮮乳、洗衣精、會員折扣"
    assert by_title["文化園區"]["note"] == "載具匯入：文化園區地下停車 場"

    # 交易連到發票
    invoice_ids = {inv["id"] for inv in invoices}
    assert all(tx["invoiceId"] in invoice_ids for tx in transactions)
    # 分類是批次呼叫（3 筆新發票一次）
    assert len(categorize_food) == 3


def test_import_csv_category_fallback(client, auth_headers, monkeypatch):
    from app.services import carrier_import

    monkeypatch.setattr(
        carrier_import,
        "_categorize",
        lambda user_id, entries: [{"category": "不存在的分類", "confidence": 1, "method": "t"} for _ in entries],
    )
    resp = post_csv(client, auth_headers, load_csv("carrier_download.csv"))
    assert resp.status_code == 200
    transactions = resp.get_json()["transactions"]
    assert len(transactions) == 3
    assert all(tx["category"] == "其他" for tx in transactions)


def test_import_csv_twice_second_all_skipped(client, auth_headers, categorize_food):
    for _ in range(2):
        resp = post_csv(client, auth_headers, load_csv("carrier_monthly.csv"))
        assert resp.status_code == 200
    summary = resp.get_json()["summary"]
    assert summary["imported"] == 0
    assert summary["skippedExisting"] == 3
    assert summary["transactionsCreated"] == 0

    count = client.get("/api/transactions", headers=auth_headers).get_json()["transactions"]
    assert len(count) == 3  # 沒有重複建立


def test_import_csv_enriches_existing_invoice(client, auth_headers):
    inv_id = str(uuidlib.uuid4())
    resp = client.put(
        f"/api/invoices/{inv_id}",
        json={
            "number": "AB12345678",
            "date": "2026-10-18",
            "amount": 120,
            "seller": "",
            "items": [],
            "source": "qr",
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201

    resp = post_csv(client, auth_headers, load_csv("carrier_monthly.csv"))
    assert resp.status_code == 200
    summary = resp.get_json()["summary"]
    assert summary["enriched"] == 1
    assert summary["imported"] == 2  # 其他兩張是新的

    invoices = {inv["id"]: inv for inv in client.get("/api/invoices", headers=auth_headers).get_json()["invoices"]}
    enriched = invoices[inv_id]
    assert enriched["seller"] == "好食光便當店"
    assert enriched["items"] == [{"name": "雞腿便當", "qty": 1, "price": 120}]
    assert enriched["sellerId"] == "12345678"


def test_import_csv_no_file_and_bad_files(client, auth_headers):
    # 沒有檔案
    resp = client.post("/api/carrier/import", headers=auth_headers)
    assert resp.status_code == 400
    assert "file" in resp.get_json()["fields"]

    # 看不懂的格式
    resp = post_csv(client, auth_headers, b"hello\nworld\n", "x.txt")
    assert resp.status_code == 400
    assert "看不懂" in resp.get_json()["fields"]["file"]

    # 格式對但沒有可匯入的發票（只有欄位說明行）
    resp = post_csv(client, auth_headers, "表頭=M|載具名稱|載具號碼|\n".encode("utf-8"), "x.csv")
    assert resp.status_code == 400
    assert "沒有可匯入" in resp.get_json()["fields"]["file"]

    # 超過 2MB
    resp = post_csv(client, auth_headers, b"x" * (2 * 1024 * 1024 + 1), "big.csv")
    assert resp.status_code == 413


def test_import_csv_winning_invoice_checked(loaded_draws, client, auth_headers, categorize_food):
    content = "M|手機條碼|/RXW4C33|20260810|12345678|好食光便當店|AB54348835|200|已確認|\n"
    resp = post_csv(client, auth_headers, content.encode("utf-8"), "win.csv")
    assert resp.status_code == 200
    invoice = resp.get_json()["invoices"][0]
    assert invoice["period"] == "11507"
    assert invoice["prizeStatus"] == "won"
    assert invoice["prizeName"] == "頭獎"
    assert invoice["prizeAmount"] == 200000
    notifications = client.get("/api/notifications", headers=auth_headers).get_json()
    assert notifications["unreadCount"] == 1


def test_sync_masked_donated_number_skipped(app, client, auth_headers, fake_carrier, categorize_food):
    """捐贈發票在表頭會被遮蔽成 ***，匯入時略過（skippedInvalid）。"""
    app.config["EINVOICE_APP_ID"] = "TEST"
    bind(client, auth_headers)
    fake_carrier.raw_headers = [
        raw_header("***", seller="愛心基金會"),
        raw_header("AB12345678"),
    ]
    resp = client.post("/api/carrier/sync", headers=auth_headers)
    assert resp.status_code == 200
    summary = resp.get_json()["summary"]
    assert summary["fetched"] == 2
    assert summary["skippedInvalid"] == 1
    assert summary["imported"] == 1


# ---- 同步 ----


def test_sync_without_app_id_503(client, auth_headers):
    resp = client.post("/api/carrier/sync", headers=auth_headers)
    assert resp.status_code == 503
    assert resp.get_json()["error"] == "carrier_api_unavailable"


def test_sync_without_binding_400(app, client, auth_headers, fake_carrier):
    app.config["EINVOICE_APP_ID"] = "TEST"
    resp = client.post("/api/carrier/sync", headers=auth_headers)
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "carrier_not_bound"


def test_sync_success(app, client, auth_headers, fake_carrier, categorize_food):
    app.config["EINVOICE_APP_ID"] = "TEST"
    bind(client, auth_headers)
    fake_carrier.raw_headers = [
        raw_header("AB12345678"),
        raw_header("CD22222222", day=19, amount="235", seller="大樹生鮮超市"),
        raw_header("EF33333333", day=20, amount="65", seller="幸福咖啡", status="作廢"),
    ]
    fake_carrier.details = {
        "AB12345678": [{"rowNum": 1, "description": "雞腿便當", "quantity": "1", "unitPrice": "120.00", "amount": "120.00"}],
        "CD22222222": CarrierApiError("500", "平台錯誤", "upstream"),  # 單張失敗只記 detailsFailed
    }

    resp = client.post("/api/carrier/sync", headers=auth_headers)
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    summary = body["summary"]
    assert summary["fetched"] == 3
    assert summary["imported"] == 2
    assert summary["skippedVoid"] == 1
    assert summary["detailsFailed"] == 1
    assert summary["transactionsCreated"] == 2
    assert summary["range"]["startDate"]  # 預設上個月 1 號
    assert summary["range"]["endDate"]

    invoices = {inv["number"]: inv for inv in body["invoices"]}
    assert invoices["AB12345678"]["items"] == [{"name": "雞腿便當", "qty": 1, "price": 120}]
    assert invoices["CD22222222"]["items"] == []  # 明細失敗，用表頭資料

    # 同步資訊寫回綁定
    carrier = client.get("/api/carrier", headers=auth_headers).get_json()["carrier"]
    assert carrier["lastSyncedAt"] is not None
    assert carrier["lastSyncSummary"]["range"] == summary["range"]


def test_sync_detail_rate_limit_stops_remaining(app, client, auth_headers, fake_carrier, categorize_food):
    app.config["EINVOICE_APP_ID"] = "TEST"
    bind(client, auth_headers)
    fake_carrier.raw_headers = [
        raw_header("AB12345678"),
        raw_header("CD22222222", day=19),
        raw_header("EF33333333", day=20),
    ]
    fake_carrier.details = {
        "AB12345678": CarrierApiError("950", "太頻繁", "rate_limited"),
    }
    resp = client.post("/api/carrier/sync", headers=auth_headers)
    assert resp.status_code == 200
    sync_client = fake_carrier.created[-1]  # created[0] 是綁定驗證用的
    # 第一張明細被限流後，後面兩張不再查
    assert sync_client.detail_calls == ["AB12345678"]
    assert resp.get_json()["summary"]["detailsFailed"] == 1


def test_sync_validates_date_range(app, client, auth_headers, fake_carrier):
    app.config["EINVOICE_APP_ID"] = "TEST"
    bind(client, auth_headers)
    today = today_taipei()
    tomorrow = (today + timedelta(days=1)).isoformat()

    cases = [
        ({"startDate": "2026/10/01", "endDate": "2026-10-31"}, "startDate"),
        ({"startDate": "2026-10-31", "endDate": "2026-10-01"}, "startDate"),
        ({"startDate": tomorrow, "endDate": tomorrow}, "endDate"),
        ({"startDate": "2000-01-01", "endDate": "2001-01-01"}, "startDate"),  # 早於可查範圍
    ]
    for body, field in cases:
        resp = client.post("/api/carrier/sync", json=body, headers=auth_headers)
        assert resp.status_code == 400, body
        assert field in resp.get_json()["fields"], body


def test_sync_cooldown_429(app, client, auth_headers, fake_carrier):
    app.config["EINVOICE_APP_ID"] = "TEST"
    app.config["CARRIER_SYNC_COOLDOWN_SECONDS"] = 60
    bind(client, auth_headers)
    fake_carrier.raw_headers = []

    assert client.post("/api/carrier/sync", headers=auth_headers).status_code == 200
    resp = client.post("/api/carrier/sync", headers=auth_headers)
    assert resp.status_code == 429
    assert resp.get_json()["error"] == "carrier_rate_limited"


def test_sync_with_rotated_secret_key_400(app, client, auth_headers):
    """CARRIER_SECRET_KEY 換過 → 解不開已儲存的驗證碼，回 400 要求重新綁定（不是 500）。"""
    bind(client, auth_headers)  # AppID 還是空的，綁定時不會打 API
    app.config["EINVOICE_APP_ID"] = "TEST"
    app.config["CARRIER_SECRET_KEY"] = "rotated-key"

    resp = client.post("/api/carrier/sync", headers=auth_headers)
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["error"] == "invalid_carrier"
    assert "重新綁定" in body["message"]


def test_sync_upstream_error_statuses(app, client, auth_headers, fake_carrier):
    app.config["EINVOICE_APP_ID"] = "TEST"
    bind(client, auth_headers)
    cases = [
        (CarrierApiError("919", "x", "invalid_carrier"), 400, "invalid_carrier"),
        (CarrierApiError("998", "x", "app_id"), 503, "carrier_api_unavailable"),
        (CarrierApiError("950", "x", "rate_limited"), 429, "carrier_rate_limited"),
        (CarrierApiError("999", "x", "upstream"), 502, "carrier_api_error"),
    ]
    for error, status, code in cases:
        fake_carrier.header_error = error
        resp = client.post("/api/carrier/sync", headers=auth_headers)
        assert resp.status_code == status, str(error)
        assert resp.get_json()["error"] == code
    fake_carrier.header_error = None
