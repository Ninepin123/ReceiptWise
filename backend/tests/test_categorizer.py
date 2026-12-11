"""消費分類器：history／keyword／model／default 四層、API 驗證與資料隔離。"""
import os
import uuid

import numpy as np
import pytest

from app.services.categorizer import suggest_categories

# ---------- 純層測試 ----------


def _create_invoice_and_expense(client, headers, *, number, seller, title, category):
    """建立一張發票和一筆連結的支出，餵 history 層。"""
    invoice_id = str(uuid.uuid4())
    resp = client.put(f"/api/invoices/{invoice_id}", json={
        "number": number,
        "date": "2026-10-18",
        "amount": 120,
        "seller": seller,
        "items": [],
        "source": "manual",
    }, headers=headers)
    assert resp.status_code == 201, resp.get_json()
    resp = client.put(f"/api/transactions/{uuid.uuid4()}", json={
        "type": "expense",
        "title": title,
        "category": category,
        "amount": 120,
        "date": "2026-10-18",
        "invoiceId": invoice_id,
    }, headers=headers)
    assert resp.status_code == 201, resp.get_json()


def test_item_keyword_beats_store_history(app, auth_headers, client):
    """便利商店／量販店什麼都賣：品項關鍵字要比店名歷史優先，
    否則「全聯／衛生紙」會被判成過去那筆的分類，載具匯入又會回頭餵 history 自我強化。"""
    _create_invoice_and_expense(
        client, auth_headers,
        number="AB12345678", seller="全聯福利中心", title="全聯福利中心", category="餐飲",
    )

    with app.app_context():
        result = suggest_categories(1, [{"seller": "全聯福利中心", "items": ["衛生紙"]}])
    assert result == [{"category": "居家", "confidence": 0.85, "method": "keyword"}]


def test_history_when_no_item_keyword(app, auth_headers, client):
    """沒有品項可以比時，店名歷史仍然有效。"""
    _create_invoice_and_expense(
        client, auth_headers,
        number="AB12345678", seller="全聯福利中心", title="全聯福利中心", category="餐飲",
    )

    with app.app_context():
        result = suggest_categories(1, [{"seller": "全聯福利中心", "items": []}])
    assert result == [{"category": "餐飲", "confidence": 0.85, "method": "history"}]


def test_history_confidence_grows_with_count(app, auth_headers, client):
    invoice_id = str(uuid.uuid4())
    assert client.put(f"/api/invoices/{invoice_id}", json={
        "number": "CD11111111", "date": "2026-10-01", "amount": 50,
        "seller": "好食光便當", "items": [], "source": "manual",
    }, headers=auth_headers).status_code == 201
    for i in range(4):
        assert client.put(f"/api/transactions/{uuid.uuid4()}", json={
            "type": "expense", "title": "好食光便當", "category": "餐飲",
            "amount": 50 + i, "date": "2026-10-01", "invoiceId": invoice_id,
        }, headers=auth_headers).status_code == 201

    with app.app_context():
        result = suggest_categories(1, [{"seller": "好食光便當", "items": []}])
    assert result[0]["method"] == "history"
    assert result[0]["category"] == "餐飲"
    assert result[0]["confidence"] == 0.99  # min(0.99, 0.8 + 0.05×4)


def test_keyword_layer_items_and_seller(app):
    with app.app_context():
        results = suggest_categories(None, [
            {"seller": "台灣中油", "items": ["95無鉛汽油"]},   # 品項命中
            {"seller": "UNIQLO", "items": []},                # 店名命中
            {"seller": "某某商店", "items": ["鮮奶茶大杯"]},    # 品項含「奶茶」
        ])
    assert [r["category"] for r in results] == ["交通", "購物", "餐飲"]
    assert all(r["method"] == "keyword" and r["confidence"] == 0.85 for r in results)


def test_short_keywords_do_not_overmatch(app):
    """「包」會比到包子、紅包；「net」會比到 netflix——都不能當關鍵字。"""
    with app.app_context():
        results = suggest_categories(None, [
            {"seller": "某某攤販", "items": ["包子"]},
            {"seller": "某某攤販", "items": ["肉包"]},
            {"seller": "某某攤販", "items": ["水餃"]},
            {"seller": "某某麵店", "items": ["牛肉麵"]},
            {"seller": "某某便當店", "items": ["滷肉飯"]},
            {"seller": "某某烘焙坊", "items": ["麵包"]},       # 麵包是餐飲，不是「包包」
            {"seller": "某某雜貨", "items": ["紅包袋"]},       # 沒有對應關鍵字 → default
            {"seller": "某某影視", "items": ["internet"]},    # net 已刪，不會誤判成購物
        ])
    assert [r["category"] for r in results] == ["餐飲"] * 5 + ["餐飲", "其他", "其他"]


def test_default_layer_when_no_match_and_model_disabled(app):
    with app.app_context():  # conftest 把 CATEGORIZER_MODEL 設成空字串
        results = suggest_categories(None, [
            {"seller": "某某顧問有限公司", "items": ["顧問服務費"]},
            {"seller": "", "items": []},  # 全空直接 default
        ])
    assert results == [
        {"category": "其他", "confidence": 0.0, "method": "default"},
        {"category": "其他", "confidence": 0.0, "method": "default"},
    ]


class FakeEmbedder:
    """固定映射的假嵌入器：藝伎豆→餐飲方向、汽油→交通方向、原型文字→自己的方向。"""

    def embed(self, texts):
        for text in texts:
            if "藝伎" in text or text.startswith("餐飲"):
                vector = [1.0, 0.05, 0.05, 0.05]
            elif "汽油" in text or text.startswith("交通"):
                vector = [0.05, 1.0, 0.05, 0.05]
            else:
                vector = [0.05, 0.05, 0.05, 1.0]
            yield np.array(vector, dtype=np.float32)


def test_model_layer_with_fake_embedder(app, monkeypatch):
    from app.services import categorizer

    monkeypatch.setattr(categorizer, "_get_model", lambda: FakeEmbedder())
    with app.app_context():
        results = suggest_categories(None, [
            {"seller": "城市角落", "items": ["藝伎手沖"]},   # 無關鍵字命中 → 走 model 層
        ])
    assert results[0]["category"] == "餐飲"
    assert results[0]["method"] == "model"
    assert 0.0 <= results[0]["confidence"] <= 1.0


def test_model_layer_low_confidence_falls_to_default(app, monkeypatch):
    """原型相似度很接近（top 與 second 差距小）時信心不足，不能亂猜，
    要落到 default（只給店名時實測發生過：春水堂 → 娛樂 0.35）。"""
    from app.services import categorizer

    class AmbiguousEmbedder:
        def embed(self, texts):
            for text in texts:
                if "祕境" in text:
                    v = [0.6, 0.6, 0.05, 0.05]  # 餐飲、交通兩個原型方向的正中間
                elif text.startswith("餐飲"):
                    v = [1.0, 0.05, 0.05, 0.05]
                elif text.startswith("交通"):
                    v = [0.05, 1.0, 0.05, 0.05]
                else:
                    v = [0.05, 0.05, 0.05, 1.0]
                yield np.array(v, dtype=np.float32)

    monkeypatch.setattr(categorizer, "_get_model", lambda: AmbiguousEmbedder())
    with app.app_context():
        results = suggest_categories(None, [
            {"seller": "巷內祕境", "items": ["手工小物"]},  # 無關鍵字命中 → 走 model 層
        ])
    assert results == [{"category": "其他", "confidence": 0.0, "method": "default"}]


def test_seller_keyword_common_chains(app):
    """常見台灣連鎖店只給店名也要分對；比對前會 NFKC＋轉小寫（85度C → 85度c）。"""
    with app.app_context():
        results = suggest_categories(None, [
            {"seller": "春水堂", "items": []},
            {"seller": "鼎泰豐", "items": []},
            {"seller": "85度C", "items": []},
            {"seller": "好市多", "items": []},
        ])
    assert [(r["category"], r["method"]) for r in results] == [
        ("餐飲", "keyword"), ("餐飲", "keyword"), ("餐飲", "keyword"), ("購物", "keyword"),
    ]


def test_model_layer_knn_uses_history(app, auth_headers, client, monkeypatch):
    class KnnEmbedder:
        def embed(self, texts):
            for text in texts:
                if "山丘小舖" in text:
                    v = [1.0, 0.05, 0.05, 0.05]
                else:
                    v = [0.05, 0.05, 0.05, 1.0]
                yield np.array(v, dtype=np.float32)

    assert client.put(f"/api/transactions/{uuid.uuid4()}", json={
        "type": "expense", "title": "山丘小舖", "category": "教育",  # 刻意不是原型會給的答案
        "amount": 100, "date": "2026-10-01",
    }, headers=auth_headers).status_code == 201

    from app.services import categorizer

    monkeypatch.setattr(categorizer, "_get_model", lambda: KnnEmbedder())
    with app.app_context():
        results = suggest_categories(1, [{"seller": "山丘小舖站前店", "items": []}])
    assert results[0]["method"] == "model"
    assert results[0]["category"] == "教育"  # kNN 相似度 ≥ 0.75 → 以歷史那筆為準


def test_model_history_titles_embedded_only_once(app, auth_headers, client, monkeypatch):
    """/api/categorize 常打：kNN 的歷史標題和原型向量都要有快取，第二次只嵌入新的 entry 文字。"""
    assert client.put(f"/api/transactions/{uuid.uuid4()}", json={
        "type": "expense", "title": "黑潮咖啡", "category": "餐飲",
        "amount": 100, "date": "2026-10-01",
    }, headers=auth_headers).status_code == 201

    class CountingEmbedder:
        def __init__(self):
            self.embedded = []

        def embed(self, texts):
            for text in texts:
                self.embedded.append(text)
                v = [0.05, 0.05, 0.05, 1.0]
                if "咖啡" in text or text.startswith("餐飲"):
                    v = [1.0, 0.05, 0.05, 0.05]
                yield np.array(v, dtype=np.float32)

    fake = CountingEmbedder()
    from app.services import categorizer

    monkeypatch.setattr(categorizer, "_get_model", lambda: fake)
    with app.app_context():
        suggest_categories(1, [{"seller": "巷口小店", "items": ["海鹽貝果"]}])
        first_round = list(fake.embedded)
        # 第一次：8 段原型描述 + 1 筆歷史標題 + 1 個 entry 文字
        assert len(first_round) == 8 + 1 + 1

        suggest_categories(1, [{"seller": "巷口小店", "items": ["抹茶貝果"]}])
        assert fake.embedded[len(first_round):] == ["巷口小店 抹茶貝果"]  # 歷史標題沒有重嵌入


# ---------- API ----------


def test_api_categorize(client, auth_headers):
    resp = client.post("/api/categorize", json={
        "entries": [{"seller": "全家便利商店", "items": ["鮮奶茶大杯"]}],
    }, headers=auth_headers)
    assert resp.status_code == 200
    body = resp.get_json()
    assert len(body["results"]) == 1
    assert body["results"][0]["category"] == "餐飲"


def test_api_categorize_requires_token(client):
    assert client.post("/api/categorize", json={"entries": [{"seller": "x"}]}).status_code == 401


def test_api_categorize_validation(client, auth_headers):
    base = "/api/categorize"

    assert client.post(base, json={"entries": []}, headers=auth_headers).status_code == 400
    assert client.post(base, json={"entries": "nope"}, headers=auth_headers).status_code == 400
    assert client.post(base, json={"entries": [1]}, headers=auth_headers).status_code == 400
    assert client.post(base, json={"entries": [{"seller": 3}]}, headers=auth_headers).status_code == 400
    assert client.post(base, json={"entries": [{"items": "x"}]}, headers=auth_headers).status_code == 400
    too_many = [{"seller": "s"} for _ in range(201)]
    assert client.post(base, json={"entries": too_many}, headers=auth_headers).status_code == 400
    assert client.post(base, data="", content_type="application/json", headers=auth_headers).status_code == 400

    fields = client.post(base, json={"entries": []}, headers=auth_headers).get_json()
    assert fields["error"] == "validation_error"
    assert "entries" in fields["fields"]


def test_api_categorize_truncates_and_keeps_order(client, auth_headers, app, monkeypatch):
    """seller 截 100 字、items 取前 30 項；結果順序跟 entries 一致。"""
    captured = []

    def fake_suggest(user_id, entries):
        captured.extend(entries)
        return [{"category": "其他", "confidence": 0.0, "method": "default"}] * len(entries)

    from app.api import ml as ml_api

    monkeypatch.setattr(ml_api, "suggest_categories", fake_suggest)

    resp = client.post("/api/categorize", json={
        "entries": [{
            "seller": "長" * 150,
            "items": [f"品項{i}" for i in range(40)],
        }],
    }, headers=auth_headers)
    assert resp.status_code == 200
    assert len(captured[0]["seller"]) == 100
    assert len(captured[0]["items"]) == 30


def test_api_ml_status(client, auth_headers):
    resp = client.get("/api/ml/status", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["qr"]["available"] is True  # opencv contrib 有 wechat_qrcode
    assert body["ocr"]["version"] == "PP-OCRv5"
    assert body["categorizer"]["available"] is False  # conftest 把模型停用
    assert body["categorizer"]["model"] == ""


def test_api_ml_status_requires_token(client):
    assert client.get("/api/ml/status").status_code == 401


# ---------- 資料隔離 ----------


def test_history_is_isolated_per_user(app, client, auth_headers, other_headers):
    assert client.put(f"/api/transactions/{uuid.uuid4()}", json={
        "type": "expense", "title": "黑金咖啡", "category": "教育",
        "amount": 100, "date": "2026-10-01",
    }, headers=auth_headers).status_code == 201

    with app.app_context():
        mine = suggest_categories(1, [{"seller": "黑金咖啡", "items": []}])
        theirs = suggest_categories(2, [{"seller": "黑金咖啡", "items": []}])
    assert mine[0]["method"] == "history" and mine[0]["category"] == "教育"
    assert theirs[0]["method"] != "history"  # 別人的歷史不會影響我


# ---------- 真模型（模型檔存在才跑） ----------


def _real_model_app():
    """模型檔存在才用的 app（ML_MODEL_DIR／CATEGORIZER_MODEL 指回真的值）。"""
    real_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "instance", "models"))
    if not os.path.isdir(os.path.join(real_dir, "fastembed")):
        pytest.skip("instance/models/fastembed 的模型檔不存在")

    pytest.importorskip("fastembed")
    from app import create_app
    from app.config import Config

    return create_app({
        "TESTING": True,
        "SECRET_KEY": "test",
        "JWT_SECRET_KEY": "test",
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "FRONTEND_DIST": "",
        "ML_MODEL_DIR": real_dir,
        "CATEGORIZER_MODEL": Config.CATEGORIZER_MODEL,
    })


def test_real_model_categorizes_convenience_store_and_gas_station():
    app = _real_model_app()
    with app.app_context():
        results = suggest_categories(None, [
            {"seller": "全家便利商店", "items": ["鮮奶茶大杯"]},
            {"seller": "台灣中油", "items": ["95無鉛汽油"]},
        ])
    assert results[0]["category"] == "餐飲"
    assert results[1]["category"] == "交通"


def test_real_model_does_not_guess_with_low_confidence():
    """只給店名、原型比對又很接近時，不能回「低信心的 model」結果
    （前端只要 method 不是 default 就會套用）：要嘛 default，要嘛信心 ≥ 0.5。"""
    app = _real_model_app()
    with app.app_context():
        results = suggest_categories(None, [{"seller": "某某工作室", "items": ["年度會員方案"]}])
    result = results[0]
    assert not (result["method"] == "model" and result["confidence"] < 0.5), result
