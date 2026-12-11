"""消費自動分類：掃描發票表單自動帶分類、載具大量匯入時自動分類。

判斷順序（依序，前一層有結果就用）：
1. keyword（品項）：內建關鍵字表只比品項——品項是最直接的線索
2. history：該使用者過去的支出（發票店家、交易標題正規化後比對）
3. keyword（店名）：同一家店什麼都賣，店名關鍵字要排在歷史之後
4. model：fastembed 句向量模型（原型描述 + 使用者歷史 kNN）；
   信心不足（原型比對 confidence < 0.5）不亂猜，落到 default
5. default：其他
"""
import logging
import os
import re
import threading
import unicodedata
from collections import Counter

import numpy as np
from flask import current_app

from app.extensions import db
from app.models import Invoice, Transaction

# 跟前端 constants.js 一致的支出分類
EXPENSE_CATEGORIES = ("餐飲", "交通", "娛樂", "購物", "居家", "醫療", "教育", "其他")

# 內建關鍵字表（比對前先做 NFKC＋轉小寫）。品項和店名分兩層比，見 suggest_categories。
KEYWORDS: dict[str, tuple[str, ...]] = {
    "餐飲": (
        "咖啡", "拿鐵", "美式", "奶茶", "紅茶", "綠茶", "豆漿", "便當", "飯糰", "三明治",
        "麵包", "吐司", "漢堡", "薯條", "鮮乳", "牛奶", "優格", "餅乾", "洋芋片", "泡麵",
        "包子", "肉包", "水餃", "牛肉麵", "滷肉飯",
        "餐", "飲料", "星巴克", "路易莎", "麥當勞", "肯德基", "摩斯", "50嵐", "清心",
        "迷客夏", "八方雲集", "鬍鬚張", "早餐", "餐廳", "小吃", "火鍋",
        "春水堂", "鼎泰豐", "茶湯會", "可不可", "85度c", "coco都可", "大苑子", "五桐號",
        "得正", "龜記", "麻古", "爭鮮", "壽司", "吉野家", "漢堡王", "必勝客", "達美樂",
        "拉亞", "麥味登", "美而美", "丹丹", "頂呱呱", "王品", "瓦城", "饗食天堂",
        "海底撈", "築間", "石二鍋", "拉麵", "牛排", "燒肉", "三商巧福", "繼光香香雞", "食堂",
    ),
    "交通": (
        "汽油", "柴油", "92無鉛", "95無鉛", "98無鉛", "加油", "中油", "台塑石化",
        "停車", "高鐵", "台鐵", "捷運", "客運", "計程車", "uber", "悠遊卡加值",
        "一卡通加值", "irent", "goshare", "wemo", "etag",
    ),
    "娛樂": (
        "電影", "影城", "威秀", "秀泰", "國賓", "ktv", "錢櫃", "好樂迪", "steam",
        "playstation", "nintendo", "netflix", "spotify", "disney", "門票", "遊樂園",
    ),
    "購物": (
        "uniqlo", "zara", "h&m", "服飾", "鞋", "包包", "背包", "錢包", "手提包",
        "蝦皮", "momo", "pchome",
        "燦坤", "全國電子", "順發", "3c", "充電線", "耳機", "化妝", "保養", "洗面乳",
        "屈臣氏", "康是美", "寶雅",
        "好市多", "costco", "家樂福", "大潤發", "新光三越", "遠東百貨", "sogo", "微風",
    ),
    "居家": (
        "衛生紙", "面紙", "洗衣精", "洗碗精", "清潔", "垃圾袋", "電池", "燈泡", "ikea",
        "特力屋", "hola", "台電", "電費", "水費", "瓦斯", "中華電信", "台灣大哥大",
        "遠傳", "月租費", "網路費",
    ),
    "醫療": ("藥局", "藥", "診所", "醫院", "掛號", "口罩", "ok繃", "維他命", "保健"),
    "教育": ("書店", "誠品", "金石堂", "博客來", "書", "文具", "筆", "筆記本", "補習", "課程", "學費"),
}

# 每個分類一段原型描述文字，句向量模型用來比分類
CATEGORY_PROTOTYPES: dict[str, str] = {
    "餐飲": "餐飲 食物 飲料 便當 咖啡 早餐 午餐 晚餐 餐廳 小吃 零食 麵包 茶飲 超商鮮食",
    "交通": "交通 加油 汽油 停車 大眾運輸 捷運 公車 台鐵 高鐵 計程車 共享機車 過路費",
    "娛樂": "娛樂 電影 遊戲 唱歌 旅遊 門票 展覽 追劇 音樂 訂閱 休閒活動",
    "購物": "購物 服飾 鞋包 網購 3C電子 美妝 保養品 生活用品店 便利商店百貨",
    "居家": "居家 家庭日用品 清潔用品 衛生紙 傢俱 水電瓦斯 電信費 網路費",
    "醫療": "醫療 看診 藥品 保健食品 健康檢查 口罩 醫院診所",
    "教育": "教育 書籍 文具 課程 補習 學習 學費 線上教學",
    "其他": "其他 雜項 手續費 服務費 規費",
}

logger = logging.getLogger(__name__)

_model = None  # lazy singleton（fastembed.TextEmbedding）
_model_name = None  # 建立時的模型名稱；config 變了就重建
_model_failed = False  # 載入失敗後就不再重試（直到程序重啟）
_prototypes = None  # {category: 向量}，模型載入後算一次
_prototypes_model = None  # 算原型向量時用的模型（測試會換假模型）
_model_lock = threading.Lock()

# kNN：使用者最近幾筆有分類的支出交易標題
HISTORY_LIMIT = 300
# entry 文字 = seller + 前 10 個品項
ENTRY_ITEM_LIMIT = 10
# kNN 最像的一筆相似度門檻
KNN_THRESHOLD = 0.75
# 原型最高相似度低於這個值 → 交給下一層
MIN_TOP_SIMILARITY = 0.2
# model 層原型比對的信心下限：只給店名時原型相似度常常很接近，低信心等於亂猜 → 交給 default
MIN_MODEL_CONFIDENCE = 0.5


def _normalize_name(name: str) -> str:
    """NFKC、轉小寫、去空白與標點，再去掉公司型態與其後的分店字樣。

    例：`統一超商股份有限公司台北市第一一七分公司` → `統一超商`
    """
    text = unicodedata.normalize("NFKC", str(name or "")).lower()
    text = re.sub(r"[\W_]+", "", text, flags=re.UNICODE)
    return re.sub(r"(股份有限公司|有限公司|分公司|公司).*$", "", text)


def _entry_text(entry: dict) -> str:
    """entry → 給句向量模型的文字。"""
    items = " ".join(str(item) for item in (entry.get("items") or [])[:ENTRY_ITEM_LIMIT])
    return f"{str(entry.get('seller') or '')} {items}".strip()


def _history_tables(user_id: int) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """使用者過去支出建成兩張表：發票店家正規化後→分類清單、交易標題正規化後→分類清單。"""
    rows = (
        db.session.query(Transaction.category, Transaction.title, Invoice.seller)
        .outerjoin(Invoice, Transaction.invoice_id == Invoice.id)
        .filter(
            Transaction.user_id == user_id,
            Transaction.type == "expense",
            Transaction.category.in_(EXPENSE_CATEGORIES),
        )
        .all()
    )
    seller_map: dict[str, list[str]] = {}
    title_map: dict[str, list[str]] = {}
    for category, title, seller in rows:
        if seller:
            seller_map.setdefault(_normalize_name(seller), []).append(category)
        if title:
            title_map.setdefault(_normalize_name(title), []).append(category)
    return seller_map, title_map


def _most_common(categories: list[str]) -> str:
    """最常見的分類；同數時依 EXPENSE_CATEGORIES 順序（穩定結果）。"""
    counts = Counter(categories)
    return sorted(counts, key=lambda c: (-counts[c], EXPENSE_CATEGORIES.index(c)))[0]


def _lookup_history(seller_map: dict, title_map: dict, entry: dict) -> dict | None:
    """history 層：entry 店家正規化後命中過去的店家或交易標題。"""
    key = _normalize_name(entry.get("seller") or "")
    hits = seller_map.get(key) or title_map.get(key)
    if not hits:
        return None
    return {
        "category": _most_common(hits),
        "confidence": round(min(0.99, 0.8 + 0.05 * len(hits)), 2),
        "method": "history",
    }


def _keyword_match(text: str) -> str | None:
    """一段文字 → 命中數最多的分類；都沒命中回 None。"""
    best, best_hits = None, 0
    for category in EXPENSE_CATEGORIES:
        hits = sum(1 for keyword in KEYWORDS.get(category, ()) if keyword in text)
        if hits > best_hits:
            best, best_hits = category, hits
    return best


def _keyword_result(text: str) -> dict | None:
    """NFKC＋轉小寫後比關鍵字表，命中回 keyword 層結果。"""
    category = _keyword_match(unicodedata.normalize("NFKC", text).lower())
    if category:
        return {"category": category, "confidence": 0.85, "method": "keyword"}
    return None


def _lookup_keyword_items(entry: dict) -> dict | None:
    """keyword 層（只比品項）：品項是最直接的分類線索，排在最前面。"""
    return _keyword_result(" ".join(str(item) for item in entry.get("items") or []))


def _lookup_keyword_seller(entry: dict) -> dict | None:
    """keyword 層（只比店名）：同一家店什麼都賣（便利商店、量販店），
    店名關鍵字要排在 history 之後，避免「全聯／衛生紙」被店名歷史蓋掉。"""
    return _keyword_result(str(entry.get("seller") or ""))


def _model_name_from_config() -> str:
    return current_app.config.get("CATEGORIZER_MODEL") or ""


def _get_model():
    """lazy singleton；空字串、import 失敗或載入失敗 → None（之後不再重試）。"""
    global _model, _model_name, _model_failed, _prototypes
    name = _model_name_from_config()
    if not name or _model_failed:
        return None
    if _model is not None and _model_name == name:
        return _model
    with _model_lock:
        if _model_failed:
            return None
        if _model is None or _model_name != name:
            try:
                from fastembed import TextEmbedding

                cache_dir = os.path.join(current_app.config["ML_MODEL_DIR"], "fastembed")
                _model = TextEmbedding(model_name=name, cache_dir=cache_dir)
                _model_name = name
                _prototypes = None  # 換模型就要重算原型向量
            except Exception as exc:  # noqa: BLE001 - 模型載入失敗不能影響 API
                _model_failed = True
                current_app.logger.warning("分類句向量模型（%s）載入失敗，停用 model 層：%s", name, exc)
                return None
    return _model


def _embed(model, texts: list[str]) -> np.ndarray:
    """批次嵌入（一次 embed 全部），回傳單位向量矩陣。"""
    vectors = np.array(list(model.embed(texts)), dtype=np.float32)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(norms, 1e-8)


_vector_cache: dict[str, np.ndarray] = {}  # 文字 → 單位向量（kNN 標題與 entry 文字的快取）
_vector_cache_model = None  # 快取屬於哪個模型；換模型就清空
_vector_cache_lock = threading.Lock()
VECTOR_CACHE_LIMIT = 5000


def _embed_cached(model, texts: list[str]) -> np.ndarray:
    """批次嵌入，先查快取、只嵌入沒看過的文字；回傳照 texts 順序的單位向量矩陣。

    /api/categorize 每張發票都會打，kNN 的歷史標題幾乎都是重複的文字，
    沒有快取的話每次都要重新嵌入 300 筆，CPU 上很慢。
    """
    global _vector_cache, _vector_cache_model
    with _vector_cache_lock:
        if _vector_cache_model is not model:
            _vector_cache = {}
            _vector_cache_model = model
        missing = [text for text in dict.fromkeys(texts) if text not in _vector_cache]
    if missing:
        vectors = _embed(model, missing)
        with _vector_cache_lock:
            for text, vector in zip(missing, vectors):
                _vector_cache[text] = vector
            while len(_vector_cache) > VECTOR_CACHE_LIMIT:
                del _vector_cache[next(iter(_vector_cache))]  # 清掉最舊的
    with _vector_cache_lock:
        return np.stack([_vector_cache[text] for text in texts])


def _prototype_matrix(model) -> dict[str, np.ndarray]:
    """原型向量：每個分類一段描述文字，算好後快取（換模型就重算）。"""
    global _prototypes, _prototypes_model
    if _prototypes is not None and _prototypes_model is model:
        return _prototypes
    names = list(CATEGORY_PROTOTYPES)
    vectors = _embed(model, [CATEGORY_PROTOTYPES[name] for name in names])
    _prototypes = dict(zip(names, vectors))
    _prototypes_model = model
    return _prototypes


def _history_titles(user_id: int) -> tuple[list[str], list[str]]:
    """最近 300 筆有分類的支出交易標題（去重、新到舊）和對應分類，kNN 用。"""
    rows = (
        db.session.query(Transaction.title, Transaction.category)
        .filter(
            Transaction.user_id == user_id,
            Transaction.type == "expense",
            Transaction.category.in_(EXPENSE_CATEGORIES),
        )
        .order_by(Transaction.created_at.desc())
        .limit(HISTORY_LIMIT * 2)
        .all()
    )
    titles, categories, seen = [], [], set()
    for title, category in rows:
        if title and title not in seen:
            seen.add(title)
            titles.append(title)
            categories.append(category)
        if len(titles) >= HISTORY_LIMIT:
            break
    return titles, categories


def _classify_by_vector(vec: np.ndarray, prototypes: dict[str, np.ndarray],
                        knn_vecs: np.ndarray, knn_cats: list[str]) -> dict | None:
    """model 層：先比原型、再比使用者歷史 kNN。"""
    names = list(prototypes)
    matrix = np.stack([prototypes[name] for name in names])
    sims = matrix @ vec
    order = np.argsort(-sims)
    top, second = float(sims[order[0]]), float(sims[order[1]])

    # 使用者歷史 kNN：最像的一筆相似度夠高就以那筆的分類為準
    if knn_vecs is not None and len(knn_cats):
        knn_sims = knn_vecs @ vec
        best = int(np.argmax(knn_sims))
        if float(knn_sims[best]) >= KNN_THRESHOLD:
            return {
                "category": knn_cats[best],
                "confidence": round(min(0.99, float(knn_sims[best])), 2),
                "method": "model",
            }

    if top < MIN_TOP_SIMILARITY:
        return None  # 交給下一層
    confidence = max(0.0, min(1.0, (top - second) * 5 + 0.3))
    if confidence < MIN_MODEL_CONFIDENCE:
        # 只給店名、沒有品項時，原型相似度常常很接近（春水堂、鼎泰豐都曾被比到娛樂），
        # 信心不足等於亂猜，交給 default
        return None
    return {"category": names[order[0]], "confidence": round(confidence, 2), "method": "model"}


def suggest_categories(user_id: int | None, entries: list[dict]) -> list[dict]:
    """對每個 entry 建議分類，回傳同順序的 {"category", "confidence", "method"}。

    順序：keyword（品項）→ history → keyword（店名）→ model → default。
    品項排在最前面：便利商店、量販店什麼都賣，店名（無論關鍵字還是歷史）
    命中就決定分類會把「全聯／衛生紙」判錯，而且載具匯入的自動分類交易
    又會回頭餵給 history，錯誤會自我強化。
    entry 是 {"seller": str, "items": [str, ...]}；需要 app context（讀 DB 與 config）。
    """
    results: list[dict | None] = [None] * len(entries)
    for i, entry in enumerate(entries):
        if not str(entry.get("seller") or "").strip() and not (entry.get("items") or []):
            results[i] = {"category": "其他", "confidence": 0.0, "method": "default"}

    # 1. keyword（品項）
    for i, entry in enumerate(entries):
        if results[i] is None:
            results[i] = _lookup_keyword_items(entry)

    # 2. history
    if user_id is not None:
        seller_map, title_map = _history_tables(user_id)
        for i, entry in enumerate(entries):
            if results[i] is None:
                results[i] = _lookup_history(seller_map, title_map, entry)

    # 3. keyword（店名）
    for i, entry in enumerate(entries):
        if results[i] is None:
            results[i] = _lookup_keyword_seller(entry)

    # 4. model（批次嵌入所有還沒結果的 entry；標題和 entry 文字都有快取）
    pending = [i for i, r in enumerate(results) if r is None]
    if pending:
        model = _get_model()
        if model is not None:
            prototypes = _prototype_matrix(model)
            knn_vecs, knn_cats = None, []
            if user_id is not None:
                titles, cats = _history_titles(user_id)
                if titles:
                    knn_vecs = _embed_cached(model, titles)
                    knn_cats = cats
            vectors = _embed_cached(model, [_entry_text(entries[i]) for i in pending])
            for pos, i in enumerate(pending):
                results[i] = _classify_by_vector(vectors[pos], prototypes, knn_vecs, knn_cats)

    # 5. default
    return [
        result or {"category": "其他", "confidence": 0.0, "method": "default"}
        for result in results
    ]


def categorizer_status() -> dict:
    """狀態 API 用：available = 有設模型名稱且 fastembed 可 import（不載入模型）。"""
    import importlib.util

    name = _model_name_from_config()
    available = bool(name) and importlib.util.find_spec("fastembed") is not None
    return {"available": available, "model": name, "loaded": _model is not None}


def warm_up() -> bool:
    """ml-download 用：現在就把模型和原型向量建起來，回傳是否成功。"""
    model = _get_model()
    if model is None:
        return False
    _prototype_matrix(model)
    return True
