"""載具 CSV／彙整檔解析：兩種格式、欄位順序、跨行品名、民國日期、編碼。"""
import os
from datetime import date

import pytest

from app.services.carrier_csv import CarrierFileError, parse_carrier_file

FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def load_fixture(name: str) -> bytes:
    with open(os.path.join(FIXTURES_DIR, name), "rb") as f:
        return f.read()


def by_number(parsed: list[dict]) -> dict:
    return {record["number"]: record for record in parsed}


def test_monthly_format_basic():
    parsed = parse_carrier_file(load_fixture("carrier_monthly.csv"))
    assert len(parsed) == 4
    records = by_number(parsed)

    normal = records["AB12345678"]
    assert normal["date"] == date(2026, 10, 18)
    assert normal["amount"] == 120
    assert normal["seller"] == "好食光便當店"
    assert normal["sellerId"] == "12345678"
    assert normal["status"] == "已確認"
    assert normal["items"] == [{"name": "雞腿便當", "qty": 1, "price": 120}]

    # 多品項含負數折扣（照存）
    discount = records["CD22222222"]["items"]
    assert discount == [
        {"name": "鮮乳", "qty": 1, "price": 60},
        {"name": "洗衣精", "qty": 1, "price": 190},
        {"name": "會員折扣", "qty": 1, "price": -15},
    ]

    # 作廢的發票也要解析出來（匯入時才略過）
    assert records["EF33333333"]["status"] == "作廢"

    # 品名跨行：換行換成空白接起來
    assert records["GH44444444"]["items"] == [
        {"name": "文化園區地下停車 場", "qty": 1, "price": 50}
    ]


def test_monthly_header_row_decides_field_order():
    content = (
        "表頭=M|發票號碼|發票日期|商店店名|商店統編|總金額|發票狀態|載具名稱|載具號碼|\n"
        "明細=D|品項名稱|發票號碼|小計|\n"
        "M|ZZ99999999|2026/11/02|北極餐廳|11223344|330|已確認|手機條碼|/RXW4C33|\n"
        "D|炒飯|ZZ99999999|180|\n"
        "D|貢丸湯|ZZ99999999|150|\n"
    )
    parsed = parse_carrier_file(content.encode("utf-8"))
    assert len(parsed) == 1
    record = parsed[0]
    assert record["number"] == "ZZ99999999"
    assert record["date"] == date(2026, 11, 2)
    assert record["seller"] == "北極餐廳"
    assert record["sellerId"] == "11223344"
    assert record["amount"] == 330
    assert record["items"] == [
        {"name": "炒飯", "qty": 1, "price": 180},
        {"name": "貢丸湯", "qty": 1, "price": 150},
    ]


def test_monthly_without_header_rows_uses_default_order():
    content = (
        "M|手機條碼|/RXW4C33|1151018|12345678|好食光便當店|AB12345678|120|已確認|\n"
        "D|AB12345678|120|雞腿便當|\n"
    )
    parsed = parse_carrier_file(content.encode("utf-8"))
    assert parsed[0]["date"] == date(2026, 10, 18)  # 民國 1151018
    assert parsed[0]["amount"] == 120


def test_download_format_basic():
    parsed = parse_carrier_file(load_fixture("carrier_download.csv"))
    assert len(parsed) == 3
    records = by_number(parsed)

    quoted = records["AB55667788"]
    # 引號內含逗號的欄位要完整
    assert quoted["seller"] == "好食光便當店,南京店"
    assert quoted["date"] == date(2026, 10, 18)
    assert quoted["amount"] == 120
    assert quoted["items"] == [{"name": "雞腿便當", "qty": 1, "price": 120}]

    grouped = records["CD77889900"]
    assert grouped["amount"] == 235  # 用發票金額欄
    assert grouped["items"] == [
        {"name": "鮮乳", "qty": 2, "price": 60},
        {"name": "洗衣精", "qty": 1, "price": 115},
    ]

    # 民國日期 115/10/20
    assert records["EE12121212"]["date"] == date(2026, 10, 20)


def test_download_amount_falls_back_to_subtotal_sum_and_aliases():
    content = (
        "總金額,發票日期,發票號碼,商店店名,商店統編,數量,單價,小計,品名\n"
        ",2026-11-01,YY88888888,北極餐廳,11223344,2,95,190,魯肉飯\n"
        ",2026-11-01,YY88888888,北極餐廳,11223344,1,40,40,青菜\n"
    )
    parsed = parse_carrier_file(content.encode("utf-8"))
    assert len(parsed) == 1
    record = parsed[0]
    assert record["amount"] == 230  # 總金額空 → 加總小計
    assert record["seller"] == "北極餐廳"
    assert record["sellerId"] == "11223344"
    assert record["items"] == [
        {"name": "魯肉飯", "qty": 2, "price": 95},
        {"name": "青菜", "qty": 1, "price": 40},
    ]


def test_invalid_rows_skipped_not_whole_file():
    content = (
        "M|手機條碼|/RXW4C33|20261018|12345678|好食光便當店|AB12345678|120|已確認|\n"
        "M|手機條碼|/RXW4C33|不是日期|12345678|怪資料|CD22222222|99|已確認|\n"
        "M|手機條碼|/RXW4C33|20261019|12345678|好食光便當店|***|99|已確認|\n"
        "D|AB12345678|120|雞腿便當|\n"
        "D|QQ33333333|50|孤兒明細|\n"
    )
    parsed = parse_carrier_file(content.encode("utf-8"))
    assert [record["number"] for record in parsed] == ["AB12345678"]


def test_monthly_without_trailing_pipes():
    """整份檔案的列尾都沒有 `|` 也要能解析（下一行是新列開頭就先送出 buffer）。"""
    content = (
        "表頭=M|載具名稱|載具號碼|發票日期|商店統編|商店店名|發票號碼|總金額|發票狀態\n"
        "明細=D|發票號碼|小計|品項名稱\n"
        "M|手機條碼|/RXW4C33|20261018|12345678|好食光便當店|AB12345678|120|已確認\n"
        "D|AB12345678|120|雞腿便當\n"
        "M|手機條碼|/RXW4C33|20261019|87654321|大樹超市|CD22222222|60|已確認\n"
        "D|CD22222222|60|鮮乳\n"
    )
    parsed = parse_carrier_file(content.encode("utf-8"))
    assert [record["number"] for record in parsed] == ["AB12345678", "CD22222222"]
    assert parsed[0]["items"] == [{"name": "雞腿便當", "qty": 1, "price": 120}]
    assert parsed[1]["amount"] == 60


def test_monthly_with_truncated_row_and_wrapped_name():
    """中間一列被截斷（沒有 `|`）不會把後面的列併掉；品名跨行仍接起來。"""
    content = (
        "M|手機條碼|/RXW4C33|20261018|12345678|好食光便當店|AB12345678|120|已確認\n"
        "M|手機條碼|/RXW4C33|20261019|34567890|文化園區|GH44444444|50|已確認|\n"
        "D|GH44444444|50|文化園區地下\n"
        "停車場|\n"
    )
    parsed = parse_carrier_file(content.encode("utf-8"))
    assert [record["number"] for record in parsed] == ["AB12345678", "GH44444444"]
    assert parsed[1]["items"] == [{"name": "文化園區地下 停車場", "qty": 1, "price": 50}]


def test_download_keeps_fractional_qty_and_price():
    """數量／單價保留原值（整數存 int、小數存 float）；總金額與小計仍四捨五入成整數。"""
    content = (
        "載具自訂名稱,發票日期,發票號碼,發票金額,發票狀態,賣方統編,賣方名稱,數量,單價,消費明細_金額,消費明細_品名\n"
        "條碼,2026/10/18,AB66778899,50.6,已確認,12345678,幸福咖啡,0.5,50,25.4,拿鐵\n"
        "條碼,2026/10/18,AB66778899,50.6,已確認,12345678,幸福咖啡,2,12.5,25.2,餅乾\n"
    )
    parsed = parse_carrier_file(content.encode("utf-8"))
    assert len(parsed) == 1
    assert parsed[0]["amount"] == 51  # 發票金額 50.6 → 四捨五入
    assert parsed[0]["items"] == [
        {"name": "拿鐵", "qty": 0.5, "price": 50},
        {"name": "餅乾", "qty": 2, "price": 12.5},
    ]


def test_cp950_encoding():
    content = (
        "M|手機條碼|/RXW4C33|20261018|12345678|好食光便當店|AB12345678|120|已確認|\n"
        "D|AB12345678|120|雞腿便當|\n"
    )
    parsed = parse_carrier_file(content.encode("cp950"))
    assert parsed[0]["seller"] == "好食光便當店"
    assert parsed[0]["items"][0]["name"] == "雞腿便當"


def test_utf8_bom_stripped():
    content = (
        "M|手機條碼|/RXW4C33|20261018|12345678|好食光便當店|AB12345678|120|已確認|\n"
    )
    parsed = parse_carrier_file(b"\xef\xbb\xbf" + content.encode("utf-8"))
    assert parsed[0]["number"] == "AB12345678"


def test_undecodable_file():
    with pytest.raises(CarrierFileError, match="編碼"):
        parse_carrier_file(b"\x81\x30\x81\x30")


def test_unknown_format():
    with pytest.raises(CarrierFileError, match="看不懂"):
        parse_carrier_file("隨便打打\nhello world\n".encode("utf-8"))
