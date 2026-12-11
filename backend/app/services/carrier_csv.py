"""解析財政部平台的載具發票匯出檔（兩種格式）：

格式一：每月寄送的消費發票彙整檔（`|` 分隔，M 列表頭、D 列明細）。
格式二：整合服務平台網頁下載的明細（逗號分隔、中文標題列，一列一個品項）。

輸出與 API 表頭查詢一致的正規化格式：
{"number", "date", "amount", "seller", "sellerId", "status", "items": [{"name", "qty", "price"}]}
"""
import csv
import io
import math
import re
from datetime import date

from app.utils import normalize_invoice_number

# 格式一預設欄位順序（沒有 表頭= / 明細= 行時用；已用別名正規化）
_M_FIELDS_DEFAULT = ["載具名稱", "載具號碼", "發票日期", "賣方統編", "賣方名稱", "發票號碼", "發票金額", "發票狀態"]
_D_FIELDS_DEFAULT = ["發票號碼", "消費明細_金額", "消費明細_品名"]

# 欄位名稱別名（格式二常見，格式一也容忍）
_ALIASES = {
    "總金額": "發票金額",
    "商店店名": "賣方名稱",
    "商店統編": "賣方統編",
    "品項名稱": "品名",
    "品名": "消費明細_品名",
    "小計": "消費明細_金額",
}


class CarrierFileError(Exception):
    """匯出檔讀不出來（編碼或格式不對）。"""


def _canonical_field(name: str) -> str:
    """欄位名稱正規化成格式二的標準名（別名都指向同一個鍵）。"""
    name = str(name or "").strip()
    while name in _ALIASES:
        name = _ALIASES[name]
    return name


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp950"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CarrierFileError("無法讀取檔案編碼")


def _parse_date(value) -> date | None:
    """日期字串 → date。接受 YYYYMMDD、YYYY/MM/DD、YYYY-MM-DD 與民國年（年 < 1911 時 +1911）。"""
    text = str(value or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{8}", text):
        year, month, day = int(text[:4]), int(text[4:6]), int(text[6:])
    elif re.fullmatch(r"\d{7}", text):  # 民國 yyyMMdd
        year, month, day = int(text[:3]) + 1911, int(text[3:5]), int(text[5:])
    else:
        parts = re.fullmatch(r"(\d{1,4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
        if parts is None:
            return None
        year, month, day = int(parts.group(1)), int(parts.group(2)), int(parts.group(3))
        if year < 1911:
            year += 1911
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _parse_amount(value) -> "int | None":
    """金額字串（可能有負號、小數、千分位逗號）→ 四捨五入整數；空值回 None。"""
    text = str(value or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return int(math.floor(float(text) + 0.5))
    except ValueError:
        return None


def _keep_number(value):
    """數字字串保留原值：是整數就存 int，否則存 float（例如 0.5、12.5）；空值或不是數字回 None。"""
    text = str(value or "").strip().replace(",", "")
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


def _parse_number(value) -> str | None:
    number = normalize_invoice_number(value)
    if re.fullmatch(r"[A-Z]{2}\d{8}", number or ""):
        return number
    return None


def _is_record_start(line: str) -> bool:
    """格式一的新列開頭（M/D 列或欄位說明行）。"""
    return line.startswith(("M|", "D|", "表頭=", "明細="))


def _logical_lines(text: str) -> list[str]:
    """把實體行合併成邏輯行（供格式一使用）。

    品名內含換行時，下一行不是新列的開頭，接上來（換行換成空白）。
    列尾沒有 `|`（整份檔案都沒加、或某一列被截斷）時，只要下一行是新列的開頭，
    就把目前的 buffer 當成完整邏輯行送出，避免整個檔案被併成一行。
    """
    lines = []
    buffer = None
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue  # 空行略過
        if buffer is None:
            buffer = line
        elif _is_record_start(line):
            lines.append(buffer)
            buffer = line
        else:
            buffer += " " + line.strip()
        if buffer.endswith("|"):
            lines.append(buffer)
            buffer = None
    if buffer is not None and buffer.strip():
        lines.append(buffer)  # 檔尾沒有 | 的殘行
    return lines


def _row_values(line: str) -> list[str]:
    """`M|a|b|c|` → ["a", "b", "c"]（去掉列首標記與尾端空欄位）。"""
    parts = line.split("|")
    if parts and parts[-1] == "":
        parts = parts[:-1]
    return parts[1:]


def _row_type(line: str) -> str | None:
    """判斷格式一的列種類：M（表頭）、D（明細）或 None。"""
    if line.startswith("表頭=M|"):
        return "M"
    if line.startswith("明細=D|"):
        return "D"
    if line.startswith("M|"):
        return "M"
    if line.startswith("D|"):
        return "D"
    return None


def _parse_monthly(text: str) -> list[dict]:
    """格式一：M 列 + D 列。有 表頭= / 明細= 行時用它的欄位名稱決定位置。"""
    invoices: dict[str, dict] = {}
    order: list[str] = []
    m_fields = list(_M_FIELDS_DEFAULT)
    d_fields = list(_D_FIELDS_DEFAULT)

    for line in _logical_lines(text):
        row_type = _row_type(line)
        if row_type == "M":
            values = _row_values(line)
            if line.startswith("表頭=M|"):
                m_fields = [_canonical_field(v) for v in values]
                continue
            record = dict(zip(m_fields, values))
            number = _parse_number(record.get("發票號碼"))
            invoice_date = _parse_date(record.get("發票日期"))
            amount = _parse_amount(record.get("發票金額"))
            if number is None or invoice_date is None or amount is None:
                continue  # 不合法的列略過
            invoices[number] = {
                "number": number,
                "date": invoice_date,
                "amount": amount,
                "seller": str(record.get("賣方名稱") or "").strip(),
                "sellerId": str(record.get("賣方統編") or "").strip(),
                "status": str(record.get("發票狀態") or "").strip(),
                "items": [],
            }
            order.append(number)
        elif row_type == "D":
            values = _row_values(line)
            if line.startswith("明細=D|"):
                d_fields = [_canonical_field(v) for v in values]
                continue
            record = dict(zip(d_fields, values))
            number = _parse_number(record.get("發票號碼"))
            subtotal = _parse_amount(record.get("消費明細_金額"))
            if number is None or subtotal is None or number not in invoices:
                continue
            # D 列只有小計（可能是負數折扣），品項存成 qty 1
            invoices[number]["items"].append(
                {"name": str(record.get("消費明細_品名") or "").strip(), "qty": 1, "price": subtotal}
            )

    return [invoices[number] for number in order]


def _parse_download(text: str) -> list[dict]:
    """格式二：逗號分隔、中文標題列，一列一個品項，依發票號碼分組。"""
    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        return []

    header = [_canonical_field(cell) for cell in rows[0]]
    index = {name: position for position, name in enumerate(header)}

    def cell(row, name):
        position = index.get(name)
        if position is None or position >= len(row):
            return ""
        return str(row[position]).strip()

    invoices: dict[str, dict] = {}
    order: list[str] = []
    for row in rows[1:]:
        number = _parse_number(cell(row, "發票號碼"))
        if number is None:
            continue
        if number not in invoices:
            invoice_date = _parse_date(cell(row, "發票日期"))
            if invoice_date is None:
                continue  # 日期不合法的列略過
            invoices[number] = {
                "number": number,
                "date": invoice_date,
                "total_from_header": _parse_amount(cell(row, "發票金額")),
                "amount": 0,  # 加總小計；總金額欄位有值時優先用它
                "seller": cell(row, "賣方名稱"),
                "sellerId": cell(row, "賣方統編"),
                "status": cell(row, "發票狀態"),
                "items": [],
            }
            order.append(number)

        qty = _keep_number(cell(row, "數量"))
        if qty is None:
            qty = 1
        price = _keep_number(cell(row, "單價"))
        subtotal = _parse_amount(cell(row, "消費明細_金額"))
        if price is None:
            price = subtotal if subtotal is not None else 0
        invoices[number]["items"].append(
            {"name": cell(row, "消費明細_品名"), "qty": qty, "price": price}
        )
        if subtotal is not None:
            invoices[number]["amount"] += subtotal

    result = []
    for number in order:
        invoice = invoices[number]
        total = invoice.pop("total_from_header")
        invoice["amount"] = total if total is not None else invoice["amount"]
        result.append(invoice)
    return result


def parse_carrier_file(data: bytes) -> list[dict]:
    """讀入匯出檔（bytes），回傳正規化發票列表；編碼或格式不對丟 CarrierFileError。"""
    text = _decode(data)
    # 判斷格式直接看原始行（逗號格式的行都不以 | 結尾，不能先跑 _logical_lines 合併）
    raw_lines = [line for line in text.splitlines() if line.strip()]
    if any(_is_record_start(line) or "表頭=" in line for line in raw_lines):
        return _parse_monthly(text)
    first_non_empty = raw_lines[0] if raw_lines else ""
    if "發票號碼" in first_non_empty and "," in first_non_empty:
        return _parse_download(text)
    raise CarrierFileError("看不懂這個檔案格式，請上傳財政部電子發票整合服務平台匯出的 CSV")
