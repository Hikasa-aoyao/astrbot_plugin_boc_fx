"""astrbot_plugin_boc_fx 单元测试与发布前静态检查。

运行方式（在任意目录均可，推荐使用 AstrBot 的 Python 解释器）：
    python -m unittest discover -s tests -p "test_*.py" -v
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from astrbot.core.message import components as Comp
from astrbot.core.message.message_event_result import MessageChain
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import boc_client  # noqa: E402
import chart_renderer  # noqa: E402
import history_client  # noqa: E402
from boc_client import (  # noqa: E402
    CNY_CODE,
    CURRENCIES,
    DEFAULT_CURRENCIES,
    BocFxClient,
    BocFxError,
    FXRate,
    currency_label,
    format_amount,
    format_conversion,
    format_currency_detail,
    format_rates_overview,
    parse_boc_html,
    resolve_currency,
    resolve_currency_code,
)
from chart_renderer import (  # noqa: E402
    DARK_THEME,
    LIGHT_THEME,
    ChartRenderError,
    ChartRenderer,
    ExtremeAnchor,
    build_conversion_image,
    build_help_image,
    build_history_chart_image,
    build_spot_overview_image,
    build_spot_single_image,
    compute_nice_axis,
    get_theme,
    nice_step,
    plan_extreme_labels,
    render_conversion_card,
    render_help_card,
)
from history_client import (  # noqa: E402
    HISTORY_FOOTER_TEXT,
    HISTORY_SOURCE_TEXT,
    HISTORY_SUPPORTED_CODES,
    HistoryClient,
    HistoryError,
    HistoryRecord,
    HistoryTimeQuery,
    align_history_rows,
    build_history_url,
    format_history_range,
    format_history_single,
    is_history_time_token,
    is_supported_history_code,
    parse_history_time,
    parse_sina_history_html,
    unsupported_history_message,
)


def _load_plugin_main():
    module_name = "boc_fx_plugin_under_test"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, ROOT / "main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


plugin_main = _load_plugin_main()

TEST_DATA_ROOT = Path(tempfile.gettempdir()) / f"boc_fx_unit_{uuid.uuid4().hex}"
TEST_DATA_ROOT.mkdir(parents=True, exist_ok=True)


def tearDownModule() -> None:
    shutil.rmtree(TEST_DATA_ROOT, ignore_errors=True)


# ---------------------------------------------------------------------------
# 测试样本
# ---------------------------------------------------------------------------

BOC_HTML_8COL = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>中国银行外汇牌价</title></head>
<body>
<table width="100%"><tr><td>导航</td><td>外汇牌价</td></tr></table>
<div class="main">
<table cellpadding="0" align="left" cellspacing="0" width="100%" id="priceTable">
<thead>
  <tr>
    <th width="84">货币名称</th>
    <th width="92">现汇买入价</th>
    <th width="103">现钞买入价</th>
    <th width="97">现汇卖出价</th>
    <th width="90">现钞卖出价</th>
    <th width="90">中行折算价</th>
    <th width="120">发布日期</th>
    <th width="90">发布时间</th>
  </tr>
</thead>
<tbody>
  <tr data-currency="美元">
    <td>美元</td>
    <td>712.34</td>
    <td>706.59</td>
    <td>715.36</td>
    <td>715.36</td>
    <td>712.34</td>
    <td class="pjrq">2026/12/18 14:27:09</td>
    <td>14:27:09</td>
  </tr>
  <tr data-currency="日元">
    <td>日元</td>
    <td>4.1503</td>
    <td>4.0233</td>
    <td>4.1823</td>
    <td>4.1823</td>
    <td>4.1652</td>
    <td class="pjrq">2026/12/18 14:27:09</td>
    <td>14:27:09</td>
  </tr>
  <tr data-currency="新台币">
    <td>新台币</td>
    <td>&nbsp;</td>
    <td>21.42</td>
    <td>&nbsp;</td>
    <td>22.58</td>
    <td>21.95</td>
    <td class="pjrq">2026/12/18 14:27:09</td>
    <td>14:27:09</td>
  </tr>
  <tr data-currency="越南盾">
    <td>越南盾</td>
    <td></td>
    <td>0.0261</td>
    <td></td>
    <td>0.0291</td>
    <td></td>
    <td class="pjrq">2026/12/18 14:27:09</td>
    <td>14:27:09</td>
  </tr>
  <tr data-currency="英镑">
    <td>英镑</td>
    <td>900.12</td>
    <td>870.10</td>
    <td>906.70</td>
    <td>906.70</td>
    <td>902.30</td>
    <td class="pjrq">2026/12/18 14:27:09</td>
    <td>14:27:09</td>
  </tr>
</tbody>
</table>
</div>
</body>
</html>"""

BOC_HTML_7COL = """<html><body><table>
<tr>
  <th>货币名称</th><th>现汇买入价</th><th>现钞买入价</th><th>现汇卖出价</th>
  <th>现钞卖出价</th><th>中行折算价</th><th>发布时间</th>
</tr>
<tr>
  <td>欧元</td><td>812.10</td><td>796.20</td><td>818.20</td>
  <td>818.20</td><td>815.10</td><td>2026.12.18 14:27:09</td>
</tr>
</table></body></html>"""

BOC_HTML_UNKNOWN = """<html><body><table>
<tr>
  <th>货币名称</th><th>现汇买入价</th><th>现钞买入价</th><th>现汇卖出价</th>
  <th>现钞卖出价</th><th>中行折算价</th><th>发布日期</th><th>发布时间</th>
</tr>
<tr>
  <td>测试币</td><td>1.2345</td><td>1.2000</td><td>1.2678</td>
  <td>1.2678</td><td>1.2500</td><td>2026.12.18</td><td>14:27:09</td>
</tr>
</table></body></html>"""

BOC_HTML_MARKUP = """<html><body><table>
<tr>
  <th> 货币名称 </th><th>现汇买入价</th><th>现钞买入价</th><th>现汇卖出价</th>
  <th>现钞卖出价</th><th>中行折算价</th><th>发布日期</th><th>发布时间</th>
</tr>
<tr>
  <td><a href="#">港币</a></td><td>91.02</td><td>90.28</td><td>91.38</td>
  <td>91.38</td><td>91.20</td><td>2026.12.18</td><td>14:27:<br>09</td>
</tr>
</table></body></html>"""


def sample_rates() -> dict[str, FXRate]:
    return parse_boc_html(BOC_HTML_8COL)


# 新浪财经中国银行历史外汇牌价归档样本（真实结构）
SINA_HISTORY_HTML_JPY = """<!DOCTYPE html>
<html><head><meta charset="gb2312"><title>日元兑人民币外汇牌价</title></head>
<body>
<div id="data_table">
<table class="list_table">
  <tr class="head">
    <td>日期</td>
    <td>中行汇买价(元)</td>
    <td>中行钞买价(元)</td>
    <td>中行钞卖价/汇卖价</td>
    <td>央行中间价</td>
    <td>中行折算价</td>
  </tr>
  <tr>
    <td class="date">2026-12-18</td>
    <td>4.1416</td><td>4.1416</td><td>4.1736</td><td>4.1495</td><td>4.1495</td>
  </tr>
  <tr class="blue">
    <td>2026-12-17</td>
    <td>4.1354</td><td>4.1354</td><td>4.1674</td><td>4.1427</td><td>4.1427</td>
  </tr>
  <tr>
    <td>2026-12-12</td>
    <td>4.1244</td><td>4.1244</td><td>4.1562</td><td>--</td><td>4.1492</td>
  </tr>
</table>
</div>
</body></html>"""

SINA_HISTORY_DATES = [
    "2026-12-18",
    "2026-12-17",
    "2026-12-16",
    "2026-12-15",
    "2026-12-14",
    "2026-12-12",
    "2026-12-11",
    "2026-12-10",
    "2026-12-09",
    "2026-12-08",
    "2026-12-07",
    "2026-12-05",
    "2026-12-04",
    "2026-12-03",
    "2026-12-02",
    "2026-12-01",
]


def make_history_records(
    start: date,
    count: int,
    *,
    base: str = "4.1000",
    step: str = "0.0013",
    include_weekends: bool = True,
) -> list[HistoryRecord]:
    records: list[HistoryRecord] = []
    current = start
    buy = Decimal(base)
    for index in range(count):
        while not include_weekends and current.weekday() >= 5:
            current += timedelta(days=1)
        if index % 3 == 2:
            buy = buy - Decimal(step) * 2
        else:
            buy = buy + Decimal(step)
        sell = buy + Decimal("0.0320")
        records.append(
            HistoryRecord(
                date=current.isoformat(),
                spot_buy=buy,
                cash_buy=buy,
                spot_sell=sell,
                central_parity=sell,
                middle=sell,
            )
        )
        current += timedelta(days=1)
    return records


def sample_history_records_jpy() -> list[HistoryRecord]:
    records: list[HistoryRecord] = []
    for index, date_text in enumerate(SINA_HISTORY_DATES):
        buy = (Decimal("4.1400") - Decimal(index) * Decimal("0.0012")).quantize(
            Decimal("0.0001")
        )
        sell = buy + Decimal("0.0320")
        records.append(
            HistoryRecord(
                date=date_text,
                spot_buy=buy,
                cash_buy=buy,
                spot_sell=sell,
                central_parity=sell,
                middle=sell,
            )
        )
    return records


def build_sina_history_html(rows: list[HistoryRecord]) -> str:
    row_html = []
    for record in rows:
        cells = [
            record.date,
            str(record.spot_buy) if record.spot_buy is not None else "--",
            str(record.cash_buy) if record.cash_buy is not None else "--",
            str(record.spot_sell) if record.spot_sell is not None else "--",
            str(record.central_parity)
            if record.central_parity is not None
            else "--",
            str(record.middle) if record.middle is not None else "--",
        ]
        row_html.append(
            "<tr>"
            + "".join(f"<td class='c'>{cell}</td>" for cell in cells)
            + "</tr>"
        )
    return (
        "<html><body><table class=\"list_table\">"
        "<tr class=\"head\"><td>日期</td><td>中行汇买价(元)</td>"
        "<td>中行钞买价(元)</td><td>中行钞卖价/汇卖价</td>"
        "<td>央行中间价</td><td>中行折算价</td></tr>"
        + "".join(row_html)
        + "</table></body></html>"
    )


class FakeHistorySource:
    def __init__(
        self,
        rows: list[HistoryRecord] | None = None,
        *,
        rows_by_money_code: dict[str, list[HistoryRecord]] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.rows = list(rows or [])
        self.rows_by_money_code = dict(rows_by_money_code or {})
        self.calls: list[str] = []
        self.fail = False
        self.delay = delay

    async def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("network down")
        query = parse_qs(urlparse(url).query)
        money_code = query.get("money_code", [""])[0]
        start = query.get("startdate", [""])[0]
        end = query.get("enddate", [""])[0]
        page = int(query.get("page", ["1"])[0])
        source_rows = self.rows_by_money_code.get(money_code, self.rows)
        filtered = sorted(
            (
                record
                for record in source_rows
                if start <= record.date <= end
            ),
            key=lambda item: item.date,
            reverse=True,
        )
        page_rows = filtered[(page - 1) * 50 : page * 50]
        return build_sina_history_html(page_rows).encode("gbk")


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSource:
    def __init__(self, html: str = BOC_HTML_8COL) -> None:
        self.html = html
        self.calls = 0
        self.fail = False

    async def __call__(self) -> str:
        self.calls += 1
        if self.fail:
            raise RuntimeError("network down")
        return self.html


class FakeResult:
    def __init__(
        self,
        text: str = "",
        *,
        kind: str = "plain",
        image_path: str = "",
        chain: list[Any] | None = None,
    ) -> None:
        self.text = text
        self.kind = kind
        self.image_path = image_path
        self.chain = list(chain or [])

    def get_plain_text(self) -> str:
        if self.kind == "chain":
            return "".join(
                getattr(part, "text", "") for part in self.chain if hasattr(part, "text")
            )
        return self.text


class FakeEvent:
    def __init__(
        self,
        message: str = "",
        sender_id: str = "user-a",
        admin: bool = False,
        *,
        send_enabled: bool = True,
        send_error: Exception | None = None,
        unified_msg_origin: str = "test:session",
    ) -> None:
        self.message_str = message
        self.sender_id = sender_id
        self.admin = admin
        self.unified_msg_origin = unified_msg_origin
        self.results: list[FakeResult] = []
        self.sent: list[Any] = []
        self.send_error = send_error
        if not send_enabled:
            self.send = None  # type: ignore[assignment]

    async def send(self, message: Any) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(message)

    def is_admin(self) -> bool:
        return self.admin

    def get_sender_id(self) -> str:
        return self.sender_id

    def get_message_str(self) -> str:
        return self.message_str

    def plain_result(self, text: str) -> FakeResult:
        result = FakeResult(text, kind="plain")
        self.results.append(result)
        return result

    def image_result(self, url_or_path: str) -> FakeResult:
        result = FakeResult("", kind="image", image_path=str(url_or_path))
        self.results.append(result)
        return result

    def chain_result(self, chain: list[Any]) -> FakeResult:
        result = FakeResult("", kind="chain", chain=list(chain))
        result.text = result.get_plain_text()
        self.results.append(result)
        return result


class FakeFuncTool:
    def __init__(self) -> None:
        self.removed: list[str] = []

    def remove_tool(self, name: str) -> None:
        self.removed.append(name)


class FakeContext:
    def __init__(self, wake_prefix: Any = None) -> None:
        self.config: dict[str, Any] = {
            "wake_prefix": ["/"] if wake_prefix is None else wake_prefix
        }

    def get_config(self, umo: str | None = None) -> dict[str, Any]:
        return self.config


class FakeProviderRequest:
    def __init__(self, func_tool: Any = None, system_prompt: str = "BASE") -> None:
        self.func_tool = func_tool
        self.system_prompt = system_prompt


# ---------------------------------------------------------------------------
# HTML 解析
# ---------------------------------------------------------------------------


class BocHtmlParsingTest(unittest.TestCase):
    def test_parse_8_column_table(self) -> None:
        rates = parse_boc_html(BOC_HTML_8COL)
        self.assertEqual(set(rates.keys()), {"USD", "JPY", "TWD", "VND", "GBP"})
        self.assertNotIn(CNY_CODE, rates)

        usd = rates["USD"]
        self.assertEqual(usd.name, "美元")
        self.assertEqual(usd.code, "USD")
        self.assertIsInstance(usd.spot_buy, Decimal)
        self.assertEqual(usd.spot_buy, Decimal("712.34"))
        self.assertEqual(usd.cash_buy, Decimal("706.59"))
        self.assertEqual(usd.spot_sell, Decimal("715.36"))
        self.assertEqual(usd.cash_sell, Decimal("715.36"))
        self.assertEqual(usd.middle, Decimal("712.34"))
        self.assertEqual(usd.publish_date, "2026/12/18")
        self.assertEqual(usd.publish_time, "14:27:09")
        self.assertEqual(usd.published_at, "2026/12/18 14:27:09")
        self.assertTrue(usd.has_spot)
        self.assertTrue(usd.has_cash)

        jpy = rates["JPY"]
        self.assertEqual(jpy.name, "日元")
        self.assertEqual(jpy.spot_buy, Decimal("4.1503"))
        self.assertEqual(jpy.spot_sell, Decimal("4.1823"))

    def test_empty_spot_prices_are_none(self) -> None:
        rates = parse_boc_html(BOC_HTML_8COL)
        twd = rates["TWD"]
        self.assertIsNone(twd.spot_buy)
        self.assertIsNone(twd.spot_sell)
        self.assertFalse(twd.has_spot)
        self.assertEqual(twd.cash_buy, Decimal("21.42"))
        self.assertEqual(twd.cash_sell, Decimal("22.58"))
        self.assertEqual(twd.middle, Decimal("21.95"))
        self.assertTrue(twd.has_cash)

        vnd = rates["VND"]
        self.assertIsNone(vnd.spot_buy)
        self.assertIsNone(vnd.spot_sell)
        self.assertIsNone(vnd.middle)
        self.assertEqual(vnd.cash_buy, Decimal("0.0261"))
        self.assertEqual(vnd.cash_sell, Decimal("0.0291"))

    def test_parse_7_column_merged_datetime(self) -> None:
        rates = parse_boc_html(BOC_HTML_7COL)
        self.assertIn("EUR", rates)
        eur = rates["EUR"]
        self.assertEqual(eur.name, "欧元")
        self.assertEqual(eur.spot_buy, Decimal("812.10"))
        self.assertEqual(eur.spot_sell, Decimal("818.20"))
        self.assertEqual(eur.publish_date, "2026.12.18")
        self.assertEqual(eur.publish_time, "14:27:09")
        self.assertEqual(eur.published_at, "2026/12/18 14:27:09")

    def test_parse_unknown_currency_keeps_original_name(self) -> None:
        rates = parse_boc_html(BOC_HTML_UNKNOWN)
        self.assertIn("测试币", rates)
        rate = rates["测试币"]
        self.assertEqual(rate.name, "测试币")
        self.assertEqual(rate.code, "测试币")
        self.assertEqual(rate.spot_buy, Decimal("1.2345"))
        self.assertEqual(resolve_currency("测试币", rates), "测试币")
        self.assertEqual(resolve_currency("测试币"), None)

    def test_parse_markup_entities_and_line_breaks(self) -> None:
        rates = parse_boc_html(BOC_HTML_MARKUP)
        self.assertIn("HKD", rates)
        hkd = rates["HKD"]
        self.assertEqual(hkd.name, "港币")
        self.assertEqual(hkd.spot_buy, Decimal("91.02"))
        self.assertEqual(hkd.publish_time, "14:27: 09")
        self.assertIn("2026/12/18", hkd.published_at)

    def test_abnormal_html_raises(self) -> None:
        with self.assertRaises(BocFxError):
            parse_boc_html("")
        with self.assertRaises(BocFxError):
            parse_boc_html("<html><body><p>页面已改版，没有表格</p></body></html>")
        with self.assertRaises(BocFxError):
            parse_boc_html(
                "<table><tr><th>货币名称</th><th>现汇买入价</th></tr></table>"
            )
        with self.assertRaisesRegex(BocFxError, "解析"):
            parse_boc_html(BOC_HTML_8COL.replace("<td>712.34</td>", "<td>abc</td>", 1))


# ---------------------------------------------------------------------------
# 币种映射
# ---------------------------------------------------------------------------


class CurrencyMappingTest(unittest.TestCase):
    EXPECTED_CODES = {
        "USD", "HKD", "AUD", "EUR", "JPY", "GBP", "CAD", "SGD", "NZD", "THB",
        "KRW", "MOP", "CHF", "SEK", "RUB", "DKK", "IDR", "NOK", "AED", "TWD",
        "PHP", "ZAR", "SAR", "BRL", "TRY", "INR", "VND", "MNT", "MYR", "NPR",
        "CZK", "QAR", "ILS", "MXN", "HUF", "KWD", "PKR", "KHR", "BND", "RSD",
        "KZT", "PLN", "RON", "ZMW", "MUR",
    }

    def test_exactly_45_currencies(self) -> None:
        self.assertEqual(len(CURRENCIES), 45)
        self.assertEqual(len(self.EXPECTED_CODES), 45)
        codes = [info.code for info in CURRENCIES]
        names = [info.name for info in CURRENCIES]
        self.assertEqual(set(codes), self.EXPECTED_CODES)
        self.assertEqual(len(set(codes)), 45)
        self.assertEqual(len(set(names)), 45)
        self.assertEqual(len(boc_client.CURRENCY_BY_CODE), 45)
        self.assertEqual(len(boc_client.CURRENCY_BY_NAME), 45)
        for code in DEFAULT_CURRENCIES:
            self.assertIn(code, codes)

    def test_each_currency_resolves_by_name_and_code(self) -> None:
        for info in CURRENCIES:
            self.assertEqual(resolve_currency_code(info.name), info.code)
            self.assertEqual(resolve_currency_code(info.code), info.code)
            self.assertEqual(resolve_currency_code(info.code.lower()), info.code)
            self.assertEqual(resolve_currency_code(f" {info.name} "), info.code)

    def test_x_hui_abbreviations(self) -> None:
        expected = {
            "日汇": "JPY",
            "美汇": "USD",
            "欧汇": "EUR",
            "港汇": "HKD",
            "英汇": "GBP",
            "澳汇": "AUD",
            "加汇": "CAD",
            "新汇": "SGD",
            "坡汇": "SGD",
            "纽汇": "NZD",
            "泰汇": "THB",
            "韩汇": "KRW",
            "瑞汇": "CHF",
            "台汇": "TWD",
            "马汇": "MYR",
            "越汇": "VND",
            "印汇": "INR",
            "俄汇": "RUB",
            "菲汇": "PHP",
        }
        for token, code in expected.items():
            with self.subTest(token=token):
                self.assertEqual(resolve_currency_code(token), code)

    def test_trailing_hui_is_stripped_as_fallback(self) -> None:
        self.assertEqual(resolve_currency_code("日元汇"), "JPY")
        self.assertEqual(resolve_currency_code("欧元汇"), "EUR")
        self.assertEqual(resolve_currency_code("美元汇"), "USD")
        self.assertEqual(resolve_currency_code("港币汇"), "HKD")
        self.assertEqual(resolve_currency_code("人民币汇"), CNY_CODE)
        self.assertIsNone(resolve_currency_code("汇"))
        self.assertIsNone(resolve_currency_code("火星汇"))

    def test_cny_aliases(self) -> None:
        for token in ("CNY", "cny", "RMB", "rmb", "人民币", "人民币元", "人币"):
            with self.subTest(token=token):
                self.assertEqual(resolve_currency_code(token), CNY_CODE)

    def test_common_aliases(self) -> None:
        expected = {
            "美金": "USD",
            "美圆": "USD",
            "港元": "HKD",
            "澳元": "AUD",
            "澳币": "AUD",
            "日币": "JPY",
            "日圆": "JPY",
            "加元": "CAD",
            "新元": "SGD",
            "新加坡币": "SGD",
            "纽元": "NZD",
            "泰铢": "THB",
            "韩元": "KRW",
            "韩币": "KRW",
            "澳门币": "MOP",
            "瑞郎": "CHF",
            "俄罗斯卢布": "RUB",
            "印尼盾": "IDR",
            "台币": "TWD",
            "菲律宾披索": "PHP",
            "兰特": "ZAR",
            "雷亚尔": "BRL",
            "里拉": "TRY",
            "图格里克": "MNT",
            "马币": "MYR",
            "马元": "MYR",
            "谢克尔": "ILS",
            "福林": "HUF",
            "第纳尔": "KWD",
            "瑞尔": "KHR",
            "文莱币": "BND",
            "坚戈": "KZT",
            "兹罗提": "PLN",
            "列伊": "RON",
            "克瓦查": "ZMW",
        }
        for token, code in expected.items():
            with self.subTest(token=token):
                self.assertEqual(resolve_currency_code(token), code)

    def test_internal_whitespace_and_fullwidth_letters(self) -> None:
        self.assertEqual(resolve_currency_code(" 日 汇 "), "JPY")
        self.assertEqual(resolve_currency_code("ＵＳＤ"), "USD")
        self.assertEqual(resolve_currency_code("ｊｐｙ"), "JPY")

    def test_unknown_currency_returns_none(self) -> None:
        self.assertIsNone(resolve_currency_code("火星币"))
        self.assertIsNone(resolve_currency_code("XYZ"))
        self.assertIsNone(resolve_currency_code(""))

    def test_dynamic_currency_lookup_with_rates(self) -> None:
        rates = {
            "测试币": FXRate(name="测试币", code="测试币"),
        }
        self.assertEqual(resolve_currency("测试币", rates), "测试币")
        self.assertEqual(resolve_currency(" 测试币 ", rates), "测试币")
        self.assertIsNone(resolve_currency("另一个币", rates))

    def test_currency_label(self) -> None:
        self.assertEqual(currency_label("JPY"), "日元 (JPY)")
        self.assertEqual(currency_label(CNY_CODE), "人民币 (CNY)")
        self.assertEqual(currency_label("测试币"), "测试币")
        self.assertEqual(
            currency_label("测试币", {"测试币": FXRate(name="测试币", code="测试币")}),
            "测试币",
        )


# ---------------------------------------------------------------------------
# 格式化输出
# ---------------------------------------------------------------------------


class FormattingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rates = sample_rates()
        self.jpy = self.rates["JPY"]
        self.twd = self.rates["TWD"]

    def test_single_currency_detail_exact(self) -> None:
        expected = (
            "中国银行外汇牌价 · 日元 (JPY)\n"
            "现汇买入价（外币换人民币）：4.1503\n"
            "现汇卖出价（人民币买外币）：4.1823\n"
            "发布时间：2026/12/18 14:27:09（单位：100外币兑人民币，仅供参考）"
        )
        self.assertEqual(format_currency_detail(self.jpy), expected)

    def test_detail_never_contains_unit_price_line(self) -> None:
        outputs = [
            format_currency_detail(self.jpy),
            format_currency_detail(self.jpy, include_cash_and_middle=True),
            format_currency_detail(self.twd),
            format_currency_detail(self.twd, include_cash_and_middle=True),
            format_currency_detail(self.twd, fallback_to_cash_when_no_spot=False),
            format_rates_overview(self.rates, ["JPY", "USD", "TWD"]),
            format_rates_overview(
                self.rates, ["JPY", "TWD"], include_cash_and_middle=True
            ),
            format_conversion(Decimal("10000"), "JPY", None, self.rates),
            format_conversion(Decimal("500"), "CNY", "JPY", self.rates),
            format_conversion(Decimal("100"), "USD", "JPY", self.rates),
            format_conversion(Decimal("1000"), "TWD", None, self.rates),
        ]
        for text in outputs:
            with self.subTest(text=text.splitlines()[0]):
                self.assertNotIn("折合单价", text)

    def test_include_cash_and_middle_in_detail(self) -> None:
        without = format_currency_detail(self.jpy)
        self.assertNotIn("现钞", without)
        self.assertNotIn("中行折算价", without)

        with_cash = format_currency_detail(self.jpy, include_cash_and_middle=True)
        self.assertIn("现钞买入价（外币换人民币）：4.0233", with_cash)
        self.assertIn("现钞卖出价（人民币买外币）：4.1823", with_cash)
        self.assertIn("中行折算价：4.1652", with_cash)
        self.assertTrue(with_cash.startswith("中国银行外汇牌价 · 日元 (JPY)\n"))

    def test_no_spot_currency_fallback_enabled(self) -> None:
        text = format_currency_detail(self.twd)
        self.assertIn("中国银行外汇牌价 · 新台币 (TWD)", text)
        self.assertIn("中行无现汇牌价，以下为现钞参考", text)
        self.assertIn("现钞买入价（外币换人民币）：21.42", text)
        self.assertIn("现钞卖出价（人民币买外币）：22.58", text)
        self.assertNotIn("现汇买入价（外币换人民币）", text)
        self.assertNotIn("中行折算价", text)

        with_cash = format_currency_detail(self.twd, include_cash_and_middle=True)
        self.assertIn("中行折算价：21.95", with_cash)
        self.assertNotIn("现汇买入价", with_cash)

    def test_no_spot_currency_fallback_disabled(self) -> None:
        text = format_currency_detail(
            self.twd, fallback_to_cash_when_no_spot=False
        )
        self.assertIn("中行暂无该币种现汇牌价", text)
        self.assertIn("无现汇牌价时附注现钞参考", text)
        self.assertNotIn("现钞买入价（外币换人民币）：21.42", text)
        self.assertNotIn("中行无现汇牌价，以下为现钞参考", text)

    def test_no_spot_and_no_cash_currency(self) -> None:
        empty = FXRate(
            name="空币",
            code="空币",
            publish_date="2026.12.18",
            publish_time="14:27:09",
        )
        text = format_currency_detail(empty)
        self.assertIn("中行暂未提供该币种的牌价", text)

    def test_missing_single_side_shows_unavailable(self) -> None:
        partial = FXRate(
            name="日元",
            code="JPY",
            spot_buy=None,
            spot_sell=Decimal("4.1823"),
            cash_buy=Decimal("4.0233"),
            cash_sell=Decimal("4.1823"),
            publish_date="2026.12.18",
            publish_time="14:27:09",
        )
        text = format_currency_detail(partial, fallback_to_cash_when_no_spot=True)
        self.assertIn("现汇买入价（外币换人民币）：暂无", text)
        self.assertIn("现汇卖出价（人民币买外币）：4.1823", text)
        self.assertNotIn("现钞", text)

    def test_overview_format(self) -> None:
        text = format_rates_overview(
            self.rates,
            ["JPY", "USD", "TWD"],
            title="中国银行外汇牌价 · 常用币种速览",
        )
        lines = text.splitlines()
        self.assertEqual(lines[0], "中国银行外汇牌价 · 常用币种速览")
        self.assertEqual(lines[1], "日元 (JPY)：买入 4.1503 ｜ 卖出 4.1823")
        self.assertEqual(lines[2], "美元 (USD)：买入 712.34 ｜ 卖出 715.36")
        self.assertIn("新台币 (TWD)：无现汇牌价 ｜ ", lines[3])
        self.assertIn("现钞参考买入 21.42", lines[3])
        self.assertIn("现钞参考卖出 22.58", lines[3])
        self.assertEqual(
            lines[-1],
            "发布时间：2026/12/18 14:27:09（单位：100外币兑人民币，仅供参考）",
        )

        without_fallback = format_rates_overview(
            self.rates,
            ["TWD"],
            fallback_to_cash_when_no_spot=False,
        )
        self.assertIn("新台币 (TWD)：暂无现汇牌价", without_fallback)
        self.assertNotIn("现钞参考", without_fallback)

    def test_overview_include_cash_and_middle(self) -> None:
        text = format_rates_overview(
            self.rates,
            ["JPY", "TWD"],
            include_cash_and_middle=True,
        )
        self.assertIn(
            "日元 (JPY)：买入 4.1503 ｜ 卖出 4.1823 ｜ 现钞买入 4.0233 ｜ "
            "现钞卖出 4.1823 ｜ 折算 4.1652",
            text,
        )
        self.assertIn("现钞参考买入 21.42", text)
        self.assertIn("折算 21.95", text)

    def test_overview_missing_rate_shows_placeholder(self) -> None:
        text = format_rates_overview(self.rates, ["EUR"], title="速览")
        self.assertIn("欧元 (EUR)：暂无牌价", text)

    def test_missing_publish_time(self) -> None:
        rate = FXRate(
            name="日元",
            code="JPY",
            spot_buy=Decimal("4.1503"),
            spot_sell=Decimal("4.1823"),
        )
        text = format_currency_detail(rate)
        self.assertIn("发布时间：暂无（单位：100外币兑人民币，仅供参考）", text)

    def test_amount_formatting(self) -> None:
        self.assertEqual(format_amount(Decimal("415.03")), "415.03")
        self.assertEqual(format_amount(Decimal("11955.144298")), "11,955.14")
        self.assertEqual(format_amount(Decimal("0.124509")), "0.1245")
        self.assertEqual(format_amount(Decimal("0.00580169")), "0.005802")
        self.assertEqual(format_amount(Decimal("214.20")), "214.20")


# ---------------------------------------------------------------------------
# 金额换算
# ---------------------------------------------------------------------------


class ConversionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rates = sample_rates()

    def test_foreign_to_cny(self) -> None:
        expected = (
            "中国银行外汇牌价 · 日元 (JPY) → 人民币 (CNY)\n"
            "金额：10000 日元 (JPY)\n"
            "结汇可得（按现汇买入价 4.1503）：415.03 人民币 (CNY)\n"
            "购汇需要（按现汇卖出价 4.1823）：418.23 人民币 (CNY)\n"
            "发布时间：2026/12/18 14:27:09（单位：100外币兑人民币，仅供参考）"
        )
        self.assertEqual(
            format_conversion(Decimal("10000"), "JPY", None, self.rates), expected
        )
        self.assertEqual(
            format_conversion(Decimal("10000"), "JPY", CNY_CODE, self.rates),
            expected,
        )

    def test_cny_to_foreign(self) -> None:
        text = format_conversion(Decimal("500"), "CNY", "JPY", self.rates)
        self.assertIn("中国银行外汇牌价 · 人民币 (CNY) → 日元 (JPY)", text)
        self.assertIn("金额：500 人民币 (CNY)", text)
        self.assertIn("按现汇卖出价 4.1823 购汇可得：11,955.14 日元 (JPY)", text)
        self.assertNotIn("结汇可得", text)
        self.assertNotIn("现钞参考", text)

    def test_cross_currency_conversion(self) -> None:
        text = format_conversion(Decimal("100"), "USD", "JPY", self.rates)
        self.assertIn("中国银行外汇牌价 · 美元 (USD) → 日元 (JPY)", text)
        self.assertIn(
            "第一步：按 美元 (USD) 现汇买入价 712.34 结汇可得人民币 712.34 元",
            text,
        )
        self.assertIn(
            "第二步：按 日元 (JPY) 现汇卖出价 4.1823 用人民币购汇可得 "
            "17,032.25 日元 (JPY)",
            text,
        )
        self.assertNotIn("现钞参考", text)

    def test_decimal_precision_for_small_amounts(self) -> None:
        small = format_conversion(Decimal("3"), "JPY", None, self.rates)
        self.assertIn("0.1245 人民币 (CNY)", small)
        tiny = format_conversion(Decimal("1"), "JPY", "USD", self.rates)
        self.assertIn("0.005802 美元 (USD)", tiny)
        exact = format_conversion(Decimal("10000"), "JPY", None, self.rates)
        self.assertNotIn("415.0300000001", exact)

    def test_cash_fallback_conversion_enabled(self) -> None:
        text = format_conversion(Decimal("1000"), "TWD", None, self.rates)
        self.assertIn("结汇可得（按现钞参考买入价 21.42）：214.20 人民币 (CNY)", text)
        self.assertIn("购汇需要（按现钞参考卖出价 22.58）：225.80 人民币 (CNY)", text)
        self.assertIn("注：中行无现汇牌价，已按现钞参考价计算，结果仅供参考。", text)

        buy = format_conversion(Decimal("100"), "CNY", "TWD", self.rates)
        self.assertIn("按现钞参考卖出价 22.58 购汇可得：442.87 新台币 (TWD)", buy)
        self.assertIn("已按现钞参考价计算", buy)

    def test_cash_fallback_conversion_disabled(self) -> None:
        with self.assertRaises(BocFxError) as ctx:
            format_conversion(
                Decimal("1000"),
                "TWD",
                None,
                self.rates,
                fallback_to_cash_when_no_spot=False,
            )
        self.assertIn("无法换算", str(ctx.exception))
        self.assertIn("中行无现汇牌价", str(ctx.exception))
        self.assertIn("无现汇牌价时附注现钞参考", str(ctx.exception))

        with self.assertRaises(BocFxError):
            format_conversion(
                Decimal("100"),
                "CNY",
                "TWD",
                self.rates,
                fallback_to_cash_when_no_spot=False,
            )
        with self.assertRaises(BocFxError):
            format_conversion(
                Decimal("100"),
                "USD",
                "TWD",
                self.rates,
                fallback_to_cash_when_no_spot=False,
            )

    def test_cross_with_cash_fallback(self) -> None:
        text = format_conversion(Decimal("100"), "USD", "TWD", self.rates)
        self.assertIn("第一步：按 美元 (USD) 现汇买入价 712.34", text)
        self.assertIn("按 新台币 (TWD) 现钞参考卖出价 22.58", text)
        self.assertIn("3,154.74 新台币 (TWD)", text)
        self.assertIn("注：中行无现汇牌价，已按现钞参考价计算，结果仅供参考。", text)

    def test_partial_spot_missing_side_is_not_mixed_with_cash(self) -> None:
        rates = {
            "JPY": FXRate(
                name="日元",
                code="JPY",
                spot_buy=None,
                spot_sell=Decimal("4.2"),
                cash_buy=Decimal("4.0"),
                cash_sell=Decimal("4.2"),
            )
        }
        with self.assertRaises(BocFxError) as ctx:
            format_conversion(
                Decimal("100"),
                "JPY",
                None,
                rates,
                fallback_to_cash_when_no_spot=True,
            )
        self.assertIn("缺少现汇买入价", str(ctx.exception))
        # 卖出价存在时，人民币购汇仍可正常计算，不使用现钞价。
        buy = format_conversion(Decimal("100"), "CNY", "JPY", rates)
        self.assertIn("按现汇卖出价 4.2 购汇可得", buy)
        self.assertNotIn("现钞参考", buy)

    def test_same_currency_conversion(self) -> None:
        text = format_conversion(Decimal("100"), "USD", "USD", self.rates)
        self.assertIn("同一币种，无需换算", text)
        self.assertIn("100 美元 (USD)", text)

    def test_both_cny_raises(self) -> None:
        with self.assertRaises(BocFxError):
            format_conversion(Decimal("100"), CNY_CODE, CNY_CODE, self.rates)

    def test_missing_rate_raises(self) -> None:
        with self.assertRaises(BocFxError) as ctx:
            format_conversion(Decimal("100"), "EUR", None, self.rates)
        self.assertIn("暂未找到", str(ctx.exception))


# ---------------------------------------------------------------------------
# 缓存
# ---------------------------------------------------------------------------


class CacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_cache_hit_within_ttl(self) -> None:
        clock = FakeClock()
        source = FakeSource()
        client = BocFxClient(fetcher=source, clock=clock, cache_ttl=60)
        first = await client.get_rates()
        second = await client.get_rates()
        self.assertEqual(source.calls, 1)
        self.assertFalse(first.from_stale_cache)
        self.assertFalse(second.from_stale_cache)
        self.assertEqual(set(first.rates.keys()), set(second.rates.keys()))
        self.assertIsInstance(first, boc_client.FxSnapshot)

    async def test_ttl_expiry_refetches(self) -> None:
        clock = FakeClock()
        source = FakeSource()
        client = BocFxClient(fetcher=source, clock=clock, cache_ttl=60)
        await client.get_rates()
        clock.advance(59.5)
        await client.get_rates()
        self.assertEqual(source.calls, 1)
        clock.advance(1.0)
        await client.get_rates()
        self.assertEqual(source.calls, 2)

    async def test_zero_ttl_always_refetches(self) -> None:
        clock = FakeClock()
        source = FakeSource()
        client = BocFxClient(fetcher=source, clock=clock, cache_ttl=0)
        await client.get_rates()
        await client.get_rates()
        self.assertEqual(source.calls, 2)

    async def test_fetch_failure_falls_back_to_stale_cache(self) -> None:
        clock = FakeClock()
        source = FakeSource()
        client = BocFxClient(fetcher=source, clock=clock, cache_ttl=60)
        fresh = await client.get_rates()
        clock.advance(61)
        source.fail = True
        stale = await client.get_rates()
        self.assertEqual(source.calls, 2)
        self.assertTrue(stale.from_stale_cache)
        self.assertEqual(stale.rates["JPY"].spot_buy, fresh.rates["JPY"].spot_buy)

        source.fail = False
        recovered = await client.get_rates()
        self.assertEqual(source.calls, 3)
        self.assertFalse(recovered.from_stale_cache)

    async def test_parse_failure_falls_back_to_stale_cache(self) -> None:
        clock = FakeClock()
        source = FakeSource()
        client = BocFxClient(fetcher=source, clock=clock, cache_ttl=60)
        await client.get_rates()
        clock.advance(61)
        source.html = "<html><body>页面改版</body></html>"
        stale = await client.get_rates()
        self.assertTrue(stale.from_stale_cache)
        self.assertIn("JPY", stale.rates)

    async def test_fetch_failure_without_cache_raises(self) -> None:
        source = FakeSource()
        source.fail = True
        client = BocFxClient(fetcher=source, clock=FakeClock(), cache_ttl=60)
        with self.assertRaises(BocFxError) as ctx:
            await client.get_rates()
        self.assertIn("请求中国银行官网失败", str(ctx.exception))

    async def test_parse_failure_without_cache_raises(self) -> None:
        source = FakeSource(html="<html><body></body></html>")
        client = BocFxClient(fetcher=source, clock=FakeClock(), cache_ttl=60)
        with self.assertRaises(BocFxError):
            await client.get_rates()

    async def test_force_refetch(self) -> None:
        source = FakeSource()
        client = BocFxClient(fetcher=source, clock=FakeClock(), cache_ttl=60)
        await client.get_rates()
        await client.get_rates(force=True)
        self.assertEqual(source.calls, 2)

    async def test_concurrent_requests_share_single_fetch(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def fetcher() -> str:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return BOC_HTML_8COL

        client = BocFxClient(fetcher=fetcher, clock=FakeClock(), cache_ttl=60)
        tasks = [asyncio.create_task(client.get_rates()) for _ in range(5)]
        await started.wait()
        await asyncio.sleep(0)
        release.set()
        snapshots = await asyncio.gather(*tasks)
        self.assertEqual(calls, 1)
        self.assertTrue(all(not snapshot.from_stale_cache for snapshot in snapshots))
        self.assertTrue(all("JPY" in snapshot.rates for snapshot in snapshots))

    async def test_snapshot_rates_are_isolated_from_cache(self) -> None:
        source = FakeSource()
        client = BocFxClient(fetcher=source, clock=FakeClock(), cache_ttl=60)
        snapshot = await client.get_rates()
        snapshot.rates.pop("JPY")
        again = await client.get_rates()
        self.assertIn("JPY", again.rates)


# ---------------------------------------------------------------------------
# 插件指令
# ---------------------------------------------------------------------------


class PluginTestBase(unittest.IsolatedAsyncioTestCase):
    def build_plugin(
        self,
        config: dict[str, Any] | None = None,
        *,
        text_mode: bool = True,
        data_dir: Path | None = None,
        history_fetcher: Any = None,
        history_today: date | None = None,
        history_clock: FakeClock | None = None,
        history_cache_path: Path | None = None,
        clock: FakeClock | None = None,
        context: Any = None,
    ):
        merged: dict[str, Any] = dict(config or {})
        if text_mode:
            raw_group = merged.get("data_and_display")
            data_group = dict(raw_group) if isinstance(raw_group, dict) else {}
            data_group.setdefault("spot_output_mode", "仅文字")
            data_group.setdefault("history_output_mode", "仅文字")
            data_group.setdefault("convert_output_mode", "仅文字")
            data_group.setdefault("help_output_mode", "仅文字")
            merged["data_and_display"] = data_group
        data_path = data_dir or (TEST_DATA_ROOT / uuid.uuid4().hex)
        source = FakeSource()
        fake_clock = clock or FakeClock()
        plugin = plugin_main.Main(
            context=context,
            config=merged,
            data_dir=data_path,
        )
        plugin._client = BocFxClient(
            fetcher=source,
            clock=fake_clock,
            timeout=1,
            cache_ttl=60,
        )
        if history_fetcher is not None:
            cache_path = history_cache_path or (data_path / "history_cache.json")
            plugin._history = HistoryClient(
                fetcher=history_fetcher,
                cache_path=cache_path,
                clock=history_clock or fake_clock,
                today_provider=(lambda: history_today) if history_today else None,
                enable_cache=True,
            )
        return plugin, source, fake_clock

    async def run_command_result(
        self,
        plugin,
        text: str,
        *,
        sender_id: str = "user-a",
        admin: bool = False,
    ) -> FakeResult:
        event = FakeEvent(text, sender_id=sender_id, admin=admin)
        result = await plugin.fx(event)
        return result

    async def run_command(
        self,
        plugin,
        text: str,
        *,
        sender_id: str = "user-a",
        admin: bool = False,
    ) -> str:
        result = await self.run_command_result(
            plugin, text, sender_id=sender_id, admin=admin
        )
        return result.get_plain_text()


class PluginCommandTest(PluginTestBase):
    async def test_disabled_plugin_blocks_all_commands(self) -> None:
        plugin, source, _ = self.build_plugin({"enabled": False})
        reply = await self.run_command(plugin, "/fx help")
        self.assertIn("插件未启用", reply)
        self.assertEqual(source.calls, 0)
        reply = await self.run_command(plugin, "/fx 日汇")
        self.assertIn("插件未启用", reply)
        self.assertEqual(source.calls, 0)

    async def test_admin_only_permission_model(self) -> None:
        plugin, source, _ = self.build_plugin(
            {"admin_only": True, "plugin_admin_ids": [" plugin-admin-a ", 7788]}
        )
        denied = await self.run_command(plugin, "fx 日汇", sender_id="user-a")
        self.assertEqual(denied, "权限不足：当前仅限插件管理员使用 /fx。")
        self.assertEqual(source.calls, 0)

        allowed_whitelist = await self.run_command(
            plugin, "fx 日汇", sender_id="plugin-admin-a"
        )
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", allowed_whitelist)

        allowed_whitelist_int = await self.run_command(
            plugin, "fx 日汇", sender_id="7788"
        )
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", allowed_whitelist_int)

        allowed_admin = await self.run_command(
            plugin, "fx 日汇", sender_id="astrbot-admin-1", admin=True
        )
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", allowed_admin)

    async def test_default_overview(self) -> None:
        plugin, source, _ = self.build_plugin(
            {"default_currencies": ["JPY", "USD"]}
        )
        reply = await self.run_command(plugin, "/fx")
        self.assertIn("中国银行外汇牌价 · 常用币种速览", reply)
        self.assertIn("日元 (JPY)：买入 4.1503 ｜ 卖出 4.1823", reply)
        self.assertIn("美元 (USD)：买入 712.34 ｜ 卖出 715.36", reply)
        self.assertIn("发布时间：2026/12/18 14:27:09", reply)
        self.assertNotIn("折合单价", reply)
        self.assertEqual(source.calls, 1)

        reply_again = await self.run_command(plugin, "/fx")
        self.assertEqual(source.calls, 1)
        self.assertIn("日元 (JPY)：买入 4.1503", reply_again)

    async def test_single_currency_query_with_aliases(self) -> None:
        plugin, _, _ = self.build_plugin()
        expected = (
            "中国银行外汇牌价 · 日元 (JPY)\n"
            "现汇买入价（外币换人民币）：4.1503\n"
            "现汇卖出价（人民币买外币）：4.1823\n"
            "发布时间：2026/12/18 14:27:09（单位：100外币兑人民币，仅供参考）"
        )
        for text in ("/fx 日汇", "fx 日元", "fx JPY", "fx jpy", "fx 日币"):
            with self.subTest(text=text):
                self.assertEqual(await self.run_command(plugin, text), expected)

    async def test_multiple_currency_query(self) -> None:
        plugin, _, _ = self.build_plugin()
        reply = await self.run_command(plugin, "fx 日汇 美汇")
        self.assertIn("中国银行外汇牌价 · 多币种速览", reply)
        self.assertIn("日元 (JPY)：买入 4.1503 ｜ 卖出 4.1823", reply)
        self.assertIn("美元 (USD)：买入 712.34 ｜ 卖出 715.36", reply)
        self.assertNotIn("折合单价", reply)

    async def test_foreign_to_cny_conversion(self) -> None:
        plugin, _, _ = self.build_plugin()
        for text in ("fx 10000 日汇", "fx 日汇 10000", "/fx 10,000 日元"):
            with self.subTest(text=text):
                reply = await self.run_command(plugin, text)
                self.assertIn("金额：10000 日元 (JPY)", reply)
                self.assertIn(
                    "结汇可得（按现汇买入价 4.1503）：415.03 人民币 (CNY)", reply
                )
                self.assertIn(
                    "购汇需要（按现汇卖出价 4.1823）：418.23 人民币 (CNY)", reply
                )

    async def test_cny_to_foreign_conversion(self) -> None:
        plugin, _, _ = self.build_plugin()
        for text in ("fx 500 人民币 日汇", "fx 500 cny to jpy", "/fx 500 CNY -> JPY"):
            with self.subTest(text=text):
                reply = await self.run_command(plugin, text)
                self.assertIn(
                    "按现汇卖出价 4.1823 购汇可得：11,955.14 日元 (JPY)", reply
                )

    async def test_cross_currency_conversion(self) -> None:
        plugin, _, _ = self.build_plugin()
        for text in ("fx 100 usd -> jpy", "fx 100 usd jpy", "fx 100 美元 日元"):
            with self.subTest(text=text):
                reply = await self.run_command(plugin, text)
                self.assertIn("美元 (USD) → 日元 (JPY)", reply)
                self.assertIn(
                    "按 美元 (USD) 现汇买入价 712.34 结汇可得人民币 712.34 元",
                    reply,
                )
                self.assertIn("17,032.25 日元 (JPY)", reply)

    async def test_explicit_cny_target(self) -> None:
        plugin, _, _ = self.build_plugin()
        reply = await self.run_command(plugin, "fx 100 美元 人民币")
        self.assertIn("美元 (USD) → 人民币 (CNY)", reply)
        self.assertIn("结汇可得（按现汇买入价 712.34）：712.34 人民币 (CNY)", reply)
        self.assertIn("购汇需要（按现汇卖出价 715.36）：715.36 人民币 (CNY)", reply)

    async def test_list_command(self) -> None:
        plugin, source, _ = self.build_plugin()
        for text in ("/fx list", "/fx 列表", "/fx 币种"):
            with self.subTest(text=text):
                reply = await self.run_command(plugin, text)
                self.assertIn("共 45 种", reply)
                self.assertIn("美元 (USD)", reply)
                self.assertIn("日元 (JPY)", reply)
                self.assertIn("毛里求斯卢比 (MUR)", reply)
                self.assertIn("/fx help", reply)
        self.assertEqual(source.calls, 0)

    async def test_help_variants(self) -> None:
        plugin, source, _ = self.build_plugin()
        for text in (
            "/fx help",
            "fx 帮助",
            "fx -h",
            "fx --help",
            "fx ?",
            "fx ？",
        ):
            with self.subTest(text=text):
                reply = await self.run_command(plugin, text, admin=True)
                self.assertEqual(reply, plugin_main.HELP_TEXT)
                self.assertIn("/fx 10000 日汇", reply)
                self.assertIn("/fx 500 人民币 日汇", reply)
                self.assertIn("/fx 日汇 1w", reply)
                self.assertIn("/fx 日汇 2026-12-01", reply)
                self.assertIn("历史牌价与走势分析", reply)
                self.assertNotIn("折合单价", reply)
                self.assertNotIn("常用简称", reply)
                self.assertNotIn("日汇=日元", reply)
                self.assertNotIn("X汇", reply)
        self.assertEqual(source.calls, 0)

    async def test_currency_scope_restriction(self) -> None:
        plugin, _, _ = self.build_plugin(
            {
                "currency_scope": "仅常用币种列表",
                "default_currencies": ["JPY", "USD"],
            }
        )
        listing = await self.run_command(plugin, "fx list")
        self.assertIn("当前可查询币种（仅常用币种，共 2 种）", listing)
        self.assertIn("日元 (JPY)", listing)
        self.assertIn("美元 (USD)", listing)
        self.assertNotIn("英镑", listing)

        blocked = await self.run_command(plugin, "fx 英镑")
        self.assertIn("不在当前可查询范围内", blocked)
        self.assertIn("仅允许查询常用币种：日元 (JPY)、美元 (USD)", blocked)

        blocked_conversion = await self.run_command(plugin, "fx 100 英镑")
        self.assertIn("不在当前可查询范围内", blocked_conversion)

        blocked_cross = await self.run_command(plugin, "fx 100 英镑 日元")
        self.assertIn("不在当前可查询范围内", blocked_cross)

        allowed = await self.run_command(plugin, "fx 10000 日汇")
        self.assertIn("415.03 人民币 (CNY)", allowed)

    async def test_include_cash_and_middle_switch(self) -> None:
        plugin, _, _ = self.build_plugin({"include_cash_and_middle": True})
        reply = await self.run_command(plugin, "fx 日汇")
        self.assertIn("现钞买入价（外币换人民币）：4.0233", reply)
        self.assertIn("现钞卖出价（人民币买外币）：4.1823", reply)
        self.assertIn("中行折算价：4.1652", reply)

        plugin_off, _, _ = self.build_plugin()
        reply_off = await self.run_command(plugin_off, "fx 日汇")
        self.assertNotIn("现钞", reply_off)
        self.assertNotIn("中行折算价", reply_off)

    async def test_fallback_to_cash_switch(self) -> None:
        plugin_on, _, _ = self.build_plugin()
        reply_on = await self.run_command(plugin_on, "fx 新台币")
        self.assertIn("中行无现汇牌价，以下为现钞参考", reply_on)
        self.assertIn("现钞买入价（外币换人民币）：21.42", reply_on)

        conversion_on = await self.run_command(plugin_on, "fx 1000 新台币")
        self.assertIn("按现钞参考买入价 21.42", conversion_on)
        self.assertIn("已按现钞参考价计算", conversion_on)

        plugin_off, _, _ = self.build_plugin(
            {"fallback_to_cash_when_no_spot": False}
        )
        reply_off = await self.run_command(plugin_off, "fx 新台币")
        self.assertIn("中行暂无该币种现汇牌价", reply_off)
        self.assertIn("无现汇牌价时附注现钞参考", reply_off)
        self.assertNotIn("现钞买入价（外币换人民币）：21.42", reply_off)
        self.assertNotIn("中行无现汇牌价，以下为现钞参考", reply_off)
        conversion_off = await self.run_command(plugin_off, "fx 1000 新台币")
        self.assertIn("无法换算", conversion_off)
        self.assertIn("中行无现汇牌价", conversion_off)

    async def test_invalid_arguments_are_guided(self) -> None:
        plugin, _, _ = self.build_plugin()
        cases = {
            "fx 火星币": ("无法识别的币种：火星币", "/fx help"),
            "fx 10000": ("请指定要换算的币种", "/fx help"),
            "fx 100": ("请指定要换算的币种", "/fx help"),
            "fx 10000 日汇 美汇 欧汇": ("参数过多", "/fx help"),
            "fx 100 日汇 火星币": ("无法识别的币种：火星币", "/fx help"),
            "fx 0 日汇": ("金额必须大于 0", "/fx 10000 日汇"),
            "fx -5 日汇": ("金额必须大于 0", "/fx 10000 日汇"),
            "fx 100 100 日汇": ("多个金额", "/fx help"),
            "fx 100 人民币": ("人民币（CNY）无需换算", "/fx 500 人民币 日汇"),
            "fx 人民币": ("人民币（CNY）无需查询中行外汇牌价", "/fx 500 人民币 日汇"),
            "fx to": ("无法识别参数", "/fx help"),
        }
        for text, (needle, guide) in cases.items():
            with self.subTest(text=text):
                reply = await self.run_command(plugin, text)
                self.assertIn(needle, reply)
                self.assertIn(guide, reply)

    async def test_stale_cache_notice_in_command_reply(self) -> None:
        plugin, source, clock = self.build_plugin()
        fresh = await self.run_command(plugin, "fx 日汇")
        self.assertNotIn("缓存数据", fresh)
        clock.advance(61)
        source.fail = True
        stale = await self.run_command(plugin, "fx 日汇")
        self.assertIn("现汇买入价（外币换人民币）：4.1503", stale)
        self.assertIn("以上为最近一次成功获取的缓存数据", stale)
        self.assertIn("发布时间：2026/12/18 14:27:09", stale)
        self.assertEqual(source.calls, 2)

    async def test_fetch_error_without_cache(self) -> None:
        plugin, source, _ = self.build_plugin()
        source.fail = True
        reply = await self.run_command(plugin, "fx 日汇")
        self.assertIn("获取中国银行外汇牌价失败", reply)
        self.assertIn("请稍后重试", reply)

    async def test_command_handler_returns_plain_result(self) -> None:
        plugin, _, _ = self.build_plugin()
        event = FakeEvent("/fx help")
        result = await plugin.fx(event)
        self.assertIsInstance(result, FakeResult)
        self.assertEqual(result.text, plugin._normal_user_help_text())
        self.assertEqual(event.results[-1].text, plugin._normal_user_help_text())

        admin_event = FakeEvent("/fx help", admin=True)
        admin_result = await plugin.fx(admin_event)
        self.assertIsInstance(admin_result, FakeResult)
        self.assertEqual(admin_result.text, plugin_main.HELP_TEXT)
        self.assertEqual(admin_event.results[-1].text, plugin_main.HELP_TEXT)


# ---------------------------------------------------------------------------
# LLM 工具与 on_llm_request
# ---------------------------------------------------------------------------


class PluginLlmToolTest(PluginTestBase):
    async def test_on_llm_request_removes_tool_when_disabled(self) -> None:
        plugin, _, _ = self.build_plugin({"enabled": False})
        func_tool = FakeFuncTool()
        req = FakeProviderRequest(func_tool=func_tool, system_prompt="BASE")
        await plugin.on_llm_request_guard(FakeEvent("hi"), req)
        self.assertEqual(func_tool.removed, ["query_boc_fx"])
        self.assertEqual(req.system_prompt, "BASE")

    async def test_on_llm_request_admin_only(self) -> None:
        plugin, _, _ = self.build_plugin(
            {"admin_only": True, "plugin_admin_ids": ["plugin-admin-a"]}
        )
        func_tool = FakeFuncTool()
        req = FakeProviderRequest(func_tool=func_tool)
        await plugin.on_llm_request_guard(FakeEvent("hi", sender_id="user-a"), req)
        self.assertEqual(func_tool.removed, ["query_boc_fx"])

        func_tool_admin = FakeFuncTool()
        req_admin = FakeProviderRequest(func_tool=func_tool_admin)
        await plugin.on_llm_request_guard(
            FakeEvent("hi", sender_id="astrbot-admin-1", admin=True), req_admin
        )
        self.assertEqual(func_tool_admin.removed, [])

        func_tool_whitelist = FakeFuncTool()
        req_whitelist = FakeProviderRequest(func_tool=func_tool_whitelist)
        await plugin.on_llm_request_guard(
            FakeEvent("hi", sender_id="plugin-admin-a"), req_whitelist
        )
        self.assertEqual(func_tool_whitelist.removed, [])

    async def test_on_llm_request_keeps_tool_by_default(self) -> None:
        plugin, _, _ = self.build_plugin()
        func_tool = FakeFuncTool()
        req = FakeProviderRequest(func_tool=func_tool, system_prompt="BASE")
        await plugin.on_llm_request_guard(FakeEvent("hi"), req)
        self.assertEqual(func_tool.removed, [])
        self.assertEqual(req.system_prompt, "BASE")

    async def test_on_llm_request_without_func_tool(self) -> None:
        plugin, _, _ = self.build_plugin({"enabled": False})
        req = FakeProviderRequest(func_tool=None)
        await plugin.on_llm_request_guard(FakeEvent("hi"), req)
        self.assertIsNone(req.func_tool)

    async def test_tool_permission_and_enabled_gate(self) -> None:
        plugin_disabled, source_disabled, _ = self.build_plugin({"enabled": False})
        reply = await plugin_disabled.query_boc_fx(FakeEvent("hi"))
        self.assertIn("插件未启用", reply)
        self.assertEqual(source_disabled.calls, 0)

        plugin_admin, source_admin, _ = self.build_plugin(
            {"admin_only": True, "plugin_admin_ids": ["plugin-admin-a"]}
        )
        denied = await plugin_admin.query_boc_fx(
            FakeEvent("hi", sender_id="user-a")
        )
        self.assertIn("权限不足", denied)
        self.assertEqual(source_admin.calls, 0)

        allowed = await plugin_admin.query_boc_fx(
            FakeEvent("hi", sender_id="plugin-admin-a"), currencies="日汇"
        )
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", allowed)

        allowed_admin = await plugin_admin.query_boc_fx(
            FakeEvent("hi", sender_id="astrbot-admin-1", admin=True), currencies="日汇"
        )
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", allowed_admin)

    async def test_tool_query_modes(self) -> None:
        plugin, _, _ = self.build_plugin(
            {"default_currencies": ["JPY", "USD"]}
        )
        event = FakeEvent("hi")
        default_reply = await plugin.query_boc_fx(event)
        self.assertIn("常用币种速览", default_reply)
        self.assertIn("日元 (JPY)：买入 4.1503 ｜ 卖出 4.1823", default_reply)
        self.assertNotIn("|", default_reply)

        single = await plugin.query_boc_fx(event, currencies="日汇")
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", single)
        self.assertIn("现汇买入价（外币换人民币）：4.1503", single)
        self.assertNotIn("|", single)

        multi = await plugin.query_boc_fx(event, currencies="日元, 美汇")
        self.assertIn("多币种速览", multi)
        self.assertIn("美元 (USD)：买入 712.34 ｜ 卖出 715.36", multi)
        self.assertNotIn("|", multi)

    async def test_tool_conversion_modes(self) -> None:
        plugin, _, _ = self.build_plugin()
        event = FakeEvent("hi")

        embedded = await plugin.query_boc_fx(event, currencies="10000 日汇")
        self.assertIn("415.03 人民币 (CNY)", embedded)
        self.assertIn("418.23 人民币 (CNY)", embedded)

        by_amount = await plugin.query_boc_fx(
            event, currencies="日元", amount=10000
        )
        self.assertIn("415.03 人民币 (CNY)", by_amount)

        cny_to_foreign = await plugin.query_boc_fx(
            event, amount=500, from_currency="人民币", to_currency="日汇"
        )
        self.assertIn("11,955.14 日元 (JPY)", cny_to_foreign)
        self.assertNotIn("|", cny_to_foreign)

        cross = await plugin.query_boc_fx(
            event, amount=100, from_currency="usd", to_currency="jpy"
        )
        self.assertIn("17,032.25 日元 (JPY)", cross)
        self.assertNotIn("|", cross)

        cross_by_currencies = await plugin.query_boc_fx(
            event, currencies="美元,日元", amount=100
        )
        self.assertIn("17,032.25 日元 (JPY)", cross_by_currencies)

        cross_by_to = await plugin.query_boc_fx(
            event, currencies="美元", amount=100, to_currency="日元"
        )
        self.assertIn("17,032.25 日元 (JPY)", cross_by_to)

        cny_by_to = await plugin.query_boc_fx(
            event, amount=500, to_currency="日元"
        )
        self.assertIn("11,955.14 日元 (JPY)", cny_by_to)

        cross_by_from = await plugin.query_boc_fx(
            event, currencies="jpy", amount=100, from_currency="usd"
        )
        self.assertIn("17,032.25 日元 (JPY)", cross_by_from)

        same = await plugin.query_boc_fx(
            event, amount=100, from_currency="usd", to_currency="美元"
        )
        self.assertIn("同一币种，无需换算", same)

    async def test_tool_invalid_arguments(self) -> None:
        plugin, _, _ = self.build_plugin()
        event = FakeEvent("hi")
        cases = [
            (await plugin.query_boc_fx(event, amount=-1), "金额必须大于 0"),
            (await plugin.query_boc_fx(event, amount=float("nan")), "金额格式不正确"),
            (await plugin.query_boc_fx(event, amount="abc"), "金额格式不正确"),
            (
                await plugin.query_boc_fx(event, amount=0, from_currency="usd"),
                "换算需要提供大于 0 的金额",
            ),
            (
                await plugin.query_boc_fx(
                    event, currencies="日汇,美汇,欧汇", amount=100
                ),
                "币种参数过多",
            ),
            (
                await plugin.query_boc_fx(event, currencies="火星币"),
                "无法识别的币种：火星币",
            ),
        ]
        for reply, needle in cases:
            with self.subTest(needle=needle):
                self.assertIn(needle, reply)
        self.assertNotIn("|", cases[-1][0])

    async def test_tool_cny_and_scope(self) -> None:
        plugin, _, _ = self.build_plugin()
        event = FakeEvent("hi")
        cny_reply = await plugin.query_boc_fx(event, currencies="人民币")
        self.assertIn("人民币（CNY）无需查询中行外汇牌价", cny_reply)

        scoped, _, _ = self.build_plugin(
            {
                "currency_scope": "仅常用币种列表",
                "default_currencies": ["JPY", "USD"],
            }
        )
        blocked = await scoped.query_boc_fx(event, currencies="英镑")
        self.assertIn("不在当前可查询范围内", blocked)
        blocked_conversion = await scoped.query_boc_fx(
            event, amount=100, from_currency="GBP"
        )
        self.assertIn("不在当前可查询范围内", blocked_conversion)

    async def test_tool_stale_cache_notice(self) -> None:
        plugin, source, clock = self.build_plugin()
        event = FakeEvent("hi")
        fresh = await plugin.query_boc_fx(event, currencies="日汇")
        self.assertNotIn("缓存数据", fresh)
        clock.advance(61)
        source.fail = True
        stale = await plugin.query_boc_fx(event, currencies="日汇")
        self.assertIn("以上为最近一次成功获取的缓存数据", stale)


# ---------------------------------------------------------------------------
# 分指令细粒度开关
# ---------------------------------------------------------------------------

ADMIN_WHITELIST_ID = "plugin-admin-a"
NATIVE_ADMIN_ID = "astrbot-admin-1"
ALL_COMMAND_SWITCHES = (
    "overview",
    "single",
    "multi",
    "convert",
    "list",
    "help",
    "history",
)


def _command_config(**switches: bool) -> dict[str, Any]:
    command_switches = {name: True for name in ALL_COMMAND_SWITCHES}
    command_switches.update(switches)
    return {"command_switches": command_switches}


SWITCH_COMMAND_CASES = {
    "overview": ["/fx", "fx", "/fx   "],
    "single": ["/fx 日汇", "fx 日元", "fx USD"],
    "multi": ["/fx 日汇 美汇", "fx 美元 欧元"],
    "convert": [
        "/fx 10000 日汇",
        "/fx 500 人民币 日汇",
        "/fx 100 usd jpy",
        "fx 日汇 10000",
    ],
    "list": ["/fx list", "/fx 列表", "fx ls"],
    "help": [
        "/fx help",
        "/fx 帮助",
        "fx -h",
        "fx --help",
        "fx ?",
    ],
}

SWITCH_OTHER_COMMANDS = {
    "overview": [
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx list", "共 45 种"),
        ("fx help", "/fx 10000 日汇"),
    ],
    "single": [
        ("fx", "常用币种速览"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx list", "共 45 种"),
        ("fx help", "/fx 10000 日汇"),
    ],
    "multi": [
        ("fx", "常用币种速览"),
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx list", "共 45 种"),
        ("fx help", "/fx 10000 日汇"),
    ],
    "convert": [
        ("fx", "常用币种速览"),
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx list", "共 45 种"),
        ("fx help", "/fx 日汇"),
    ],
    "list": [
        ("fx", "常用币种速览"),
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx help", "/fx 10000 日汇"),
    ],
    "help": [
        ("fx", "常用币种速览"),
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx list", "共 45 种"),
    ],
}

SWITCH_ADMIN_CASES = {
    "overview": ("/fx", "常用币种速览", 1),
    "single": ("/fx 日汇", "中国银行外汇牌价 · 日元 (JPY)", 1),
    "multi": ("/fx 日汇 美汇", "多币种速览", 1),
    "convert": ("/fx 10000 日汇", "415.03 人民币 (CNY)", 1),
    "list": ("/fx list", "共 45 种", 0),
    "help": ("/fx help", None, 0),
}


class PluginFineGrainedSwitchTest(PluginTestBase):
    async def test_each_switch_blocks_normal_user_without_network(self) -> None:
        for key, texts in SWITCH_COMMAND_CASES.items():
            for text in texts:
                with self.subTest(switch=key, text=text):
                    plugin, source, _ = self.build_plugin(
                        _command_config(**{key: False})
                    )
                    reply = await self.run_command(plugin, text)
                    self.assertIn("权限不足", reply)
                    self.assertIn("普通用户", reply)
                    self.assertIn("仅插件管理员可用", reply)
                    self.assertEqual(source.calls, 0)
                    if key == "help":
                        self.assertNotIn("发送 /fx help", reply)
                    else:
                        self.assertIn("发送 /fx help 查看当前可用的用法。", reply)

    async def test_each_switch_keeps_other_commands_working(self) -> None:
        for key, cases in SWITCH_OTHER_COMMANDS.items():
            for text, needle in cases:
                with self.subTest(switch=key, text=text):
                    plugin, _, _ = self.build_plugin(_command_config(**{key: False}))
                    reply = await self.run_command(plugin, text)
                    self.assertNotIn("权限不足", reply)
                    self.assertIn(needle, reply)
                    if key == "help" and text == "fx list":
                        self.assertNotIn("/fx help", reply)

    async def test_admin_roles_bypass_all_switches(self) -> None:
        roles = [
            ("native", NATIVE_ADMIN_ID, True),
            ("whitelist", ADMIN_WHITELIST_ID, False),
        ]
        for key, (text, needle, expected_calls) in SWITCH_ADMIN_CASES.items():
            for role, sender_id, admin in roles:
                with self.subTest(switch=key, role=role):
                    config = _command_config(**{key: False})
                    config["basic"] = {
                        "plugin_admin_ids": [ADMIN_WHITELIST_ID]
                    }
                    plugin, source, _ = self.build_plugin(config)
                    reply = await self.run_command(
                        plugin, text, sender_id=sender_id, admin=admin
                    )
                    self.assertNotIn("权限不足", reply)
                    if needle is None:
                        self.assertEqual(reply, plugin_main.HELP_TEXT)
                    else:
                        self.assertIn(needle, reply)
                    self.assertEqual(source.calls, expected_calls)

    async def test_help_switch_off_removes_help_guidance(self) -> None:
        plugin, source, _ = self.build_plugin(
            _command_config(single=False, help=False)
        )
        reply = await self.run_command(plugin, "fx 日汇")
        self.assertIn("权限不足", reply)
        self.assertIn("仅插件管理员可用", reply)
        self.assertNotIn("/fx help", reply)
        self.assertEqual(source.calls, 0)

        plugin, source, _ = self.build_plugin(
            _command_config(single=False, help=True)
        )
        reply = await self.run_command(plugin, "fx 日汇")
        self.assertIn("发送 /fx help 查看当前可用的用法。", reply)
        self.assertEqual(source.calls, 0)

        plugin, source, _ = self.build_plugin(_command_config(help=False))
        invalid_currency = await self.run_command(plugin, "fx 10000")
        self.assertIn("请指定要换算的币种", invalid_currency)
        self.assertNotIn("/fx help", invalid_currency)
        invalid_token = await self.run_command(plugin, "fx to")
        self.assertIn("无法识别参数", invalid_token)
        self.assertNotIn("/fx help", invalid_token)
        self.assertEqual(source.calls, 0)

        plugin, source, _ = self.build_plugin(_command_config(help=False))
        unknown = await self.run_command(plugin, "fx 火星币")
        self.assertIn("无法识别的币种：火星币", unknown)
        self.assertIn("/fx list", unknown)
        self.assertNotIn("/fx help", unknown)
        self.assertEqual(source.calls, 1)

        plugin, source, _ = self.build_plugin(
            _command_config(help=False, list=False)
        )
        unknown = await self.run_command(plugin, "fx 火星币")
        self.assertIn("无法识别的币种：火星币", unknown)
        self.assertNotIn("/fx list", unknown)
        self.assertNotIn("/fx help", unknown)
        self.assertEqual(source.calls, 1)

        plugin, source, _ = self.build_plugin(
            _command_config(help=False, list=False)
        )
        denied_list = await self.run_command(plugin, "fx list")
        self.assertIn("权限不足", denied_list)
        self.assertNotIn("/fx help", denied_list)
        self.assertEqual(source.calls, 0)

        plugin, source, _ = self.build_plugin(
            _command_config(help=False, list=False, convert=False)
        )
        cny = await self.run_command(plugin, "fx 人民币")
        self.assertIn("人民币（CNY）无需查询中行外汇牌价", cny)
        self.assertNotIn("如需换算", cny)
        self.assertNotIn("/fx help", cny)
        self.assertEqual(source.calls, 1)

    async def test_dynamic_help_for_normal_users(self) -> None:
        single_only = _command_config(
            overview=False,
            single=True,
            multi=False,
            convert=False,
            list=False,
            help=True,
        )
        single_only["basic"] = {"plugin_admin_ids": [ADMIN_WHITELIST_ID]}
        plugin, source, _ = self.build_plugin(single_only)
        reply = await self.run_command(plugin, "fx help")
        self.assertNotEqual(reply, plugin_main.HELP_TEXT)
        self.assertIn("中国银行外汇牌价查询 · 使用说明", reply)
        self.assertIn("/fx 日汇", reply)
        self.assertIn("查看单个币种牌价", reply)
        self.assertIn("历史牌价与走势分析", reply)
        self.assertNotIn("常用币种速览", reply)
        self.assertNotIn("多币种", reply)
        self.assertNotIn("金额换算", reply)
        self.assertNotIn("/fx list", reply)
        self.assertNotIn("/fx 10000 日汇", reply)
        self.assertNotIn("/fx 500 人民币 日汇", reply)
        self.assertNotIn("常用简称", reply)
        self.assertNotIn("日汇=日元", reply)
        self.assertEqual(source.calls, 0)

        for text in ("/fx help", "fx 帮助", "fx -h", "fx --help", "fx ?", "fx ？"):
            with self.subTest(text=text):
                self.assertEqual(await self.run_command(plugin, text), reply)

        for role, sender_id, admin in (
            ("native", NATIVE_ADMIN_ID, True),
            ("whitelist", ADMIN_WHITELIST_ID, False),
        ):
            with self.subTest(role=role):
                admin_plugin, _, _ = self.build_plugin(single_only)
                admin_reply = await self.run_command(
                    admin_plugin, "fx help", sender_id=sender_id, admin=admin
                )
                self.assertEqual(admin_reply, plugin_main.HELP_TEXT)
                self.assertIn("/fx 日汇 美汇", admin_reply)
                self.assertIn("/fx list", admin_reply)
                self.assertIn("/fx 10000 日汇", admin_reply)

        all_on, _, _ = self.build_plugin()
        all_on_reply = await self.run_command(all_on, "fx help")
        for needle in (
            "/fx 日汇",
            "查看单个币种牌价",
            "/fx 日汇 美汇",
            "/fx 10000 日汇",
            "/fx 500 人民币 日汇",
            "/fx list",
            "历史牌价与走势分析",
        ):
            self.assertIn(needle, all_on_reply)
        self.assertNotIn("常用简称", all_on_reply)
        self.assertNotIn("日汇=日元", all_on_reply)

        combinations = [
            (
                "overview",
                _command_config(
                    single=False,
                    multi=False,
                    convert=False,
                    list=False,
                    history=False,
                ),
                ["常用币种速览"],
                ["查看单个币种牌价", "多币种", "金额换算", "/fx list", "常用简称"],
            ),
            (
                "multi",
                _command_config(
                    overview=False,
                    single=False,
                    convert=False,
                    list=False,
                    history=False,
                ),
                ["/fx 日汇 美汇", "查看多个币种"],
                ["常用币种速览", "查看单个币种牌价", "金额换算", "/fx list", "常用简称"],
            ),
            (
                "convert",
                _command_config(
                    overview=False,
                    single=False,
                    multi=False,
                    list=False,
                    history=False,
                ),
                ["金额换算", "/fx 10000 日汇", "/fx 500 人民币 日汇"],
                ["常用币种速览", "多币种", "查看单个币种牌价", "/fx list", "常用简称"],
            ),
            (
                "list",
                _command_config(
                    overview=False,
                    single=False,
                    multi=False,
                    convert=False,
                    history=False,
                ),
                ["/fx list", "查看当前可查询的币种"],
                [
                    "常用币种速览",
                    "查看单个币种牌价",
                    "多币种",
                    "金额换算",
                    "常用简称",
                ],
            ),
        ]
        for label, config, present, absent in combinations:
            with self.subTest(combination=label):
                combo_plugin, combo_source, _ = self.build_plugin(config)
                combo_reply = await self.run_command(combo_plugin, "fx help")
                for needle in present:
                    self.assertIn(needle, combo_reply)
                for needle in absent:
                    self.assertNotIn(needle, combo_reply)
                self.assertEqual(combo_source.calls, 0)

    async def test_all_non_help_switches_off_friendly_help(self) -> None:
        config = _command_config(
            overview=False,
            single=False,
            multi=False,
            convert=False,
            list=False,
            help=True,
            history=False,
        )
        config["basic"] = {"plugin_admin_ids": [ADMIN_WHITELIST_ID]}
        plugin, source, _ = self.build_plugin(config)
        reply = await self.run_command(plugin, "fx help")
        self.assertIn("暂无可用的查询指令", reply)
        self.assertIn("仅插件管理员可用", reply)
        for needle in (
            "/fx 日汇",
            "/fx 10000 日汇",
            "/fx list",
            "常用币种速览",
            "金额换算",
            "常用简称",
            "多币种",
            "日汇=日元",
        ):
            self.assertNotIn(needle, reply)
        self.assertEqual(source.calls, 0)

        denied = await self.run_command(plugin, "fx 日汇")
        self.assertIn("权限不足", denied)
        self.assertIn("仅插件管理员可用", denied)
        self.assertIn("发送 /fx help 查看当前可用的用法。", denied)
        self.assertEqual(source.calls, 0)

        for role, sender_id, admin in (
            ("native", NATIVE_ADMIN_ID, True),
            ("whitelist", ADMIN_WHITELIST_ID, False),
        ):
            with self.subTest(role=role):
                admin_plugin, _, _ = self.build_plugin(config)
                admin_reply = await self.run_command(
                    admin_plugin, "fx help", sender_id=sender_id, admin=admin
                )
                self.assertEqual(admin_reply, plugin_main.HELP_TEXT)

    async def test_command_switches_do_not_block_llm_tool(self) -> None:
        config = _command_config(
            overview=False,
            single=False,
            multi=False,
            convert=False,
            list=False,
            help=False,
            history=False,
        )
        plugin, source, _ = self.build_plugin(config)
        func_tool = FakeFuncTool()
        req = FakeProviderRequest(func_tool=func_tool)
        await plugin.on_llm_request_guard(FakeEvent("hi"), req)
        self.assertEqual(func_tool.removed, [])
        allowed = await plugin.query_boc_fx(FakeEvent("hi"), currencies="日汇")
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", allowed)
        self.assertEqual(source.calls, 1)

    async def test_enabled_switch_blocks_plugin_admins(self) -> None:
        config = {
            "basic": {
                "enabled": False,
                "plugin_admin_ids": [ADMIN_WHITELIST_ID],
            }
        }
        for role, sender_id, admin in (
            ("native", NATIVE_ADMIN_ID, True),
            ("whitelist", ADMIN_WHITELIST_ID, False),
        ):
            with self.subTest(role=role, action="command"):
                plugin, source, _ = self.build_plugin(config)
                reply = await self.run_command(
                    plugin, "/fx help", sender_id=sender_id, admin=admin
                )
                self.assertIn("插件未启用", reply)
                self.assertEqual(source.calls, 0)

            with self.subTest(role=role, action="llm_guard"):
                plugin, _, _ = self.build_plugin(config)
                func_tool = FakeFuncTool()
                await plugin.on_llm_request_guard(
                    FakeEvent("hi", sender_id=sender_id, admin=admin),
                    FakeProviderRequest(func_tool=func_tool),
                )
                self.assertEqual(func_tool.removed, ["query_boc_fx"])

            with self.subTest(role=role, action="tool"):
                plugin, source, _ = self.build_plugin(config)
                reply = await plugin.query_boc_fx(
                    FakeEvent("hi", sender_id=sender_id, admin=admin),
                    currencies="日汇",
                )
                self.assertIn("插件未启用", reply)
                self.assertEqual(source.calls, 0)


# ---------------------------------------------------------------------------
# 配置分组解析与旧版兜底
# ---------------------------------------------------------------------------


class ConfigGroupResolutionTest(PluginTestBase):
    async def test_nested_groups_are_read(self) -> None:
        config = {
            "basic": {
                "enabled": True,
                "admin_only": True,
                "plugin_admin_ids": [ADMIN_WHITELIST_ID],
            },
            "command_switches": {
                "overview": True,
                "single": False,
                "multi": True,
                "convert": False,
                "list": False,
                "help": True,
            },
            "data_and_display": {
                "currency_scope": "仅常用币种列表",
                "default_currencies": ["JPY", "USD", "TWD"],
                "include_cash_and_middle": True,
                "fallback_to_cash_when_no_spot": False,
            },
            "network_and_cache": {
                "cache_ttl_seconds": 0,
                "request_timeout_seconds": 15,
            },
        }
        plugin, source, _ = self.build_plugin(config)
        self.assertTrue(plugin._is_enabled())
        self.assertTrue(plugin._admin_only())
        self.assertEqual(plugin._plugin_admin_ids(), {ADMIN_WHITELIST_ID})
        self.assertTrue(plugin._allow_switch("overview"))
        self.assertFalse(plugin._allow_switch("single"))
        self.assertTrue(plugin._allow_switch("multi"))
        self.assertFalse(plugin._allow_switch("convert"))
        self.assertFalse(plugin._allow_switch("list"))
        self.assertTrue(plugin._allow_switch("help"))
        self.assertEqual(plugin._default_currency_codes(), ["JPY", "USD", "TWD"])
        self.assertEqual(plugin._scope_codes(), ["JPY", "USD", "TWD"])
        self.assertTrue(plugin._include_cash_and_middle())
        self.assertFalse(plugin._fallback_to_cash())
        self.assertEqual(plugin._cache_ttl(), 0)
        self.assertEqual(plugin._request_timeout(), 15)

        denied = await self.run_command(plugin, "fx")
        self.assertEqual(denied, "权限不足：当前仅限插件管理员使用 /fx。")
        self.assertEqual(source.calls, 0)

        admin_overview = await self.run_command(
            plugin, "fx", sender_id=ADMIN_WHITELIST_ID
        )
        self.assertIn("常用币种速览", admin_overview)
        self.assertIn(
            "日元 (JPY)：买入 4.1503 ｜ 卖出 4.1823 ｜ 现钞买入 4.0233",
            admin_overview,
        )
        self.assertIn("美元 (USD)", admin_overview)
        self.assertIn("新台币 (TWD)：暂无现汇牌价", admin_overview)
        self.assertNotIn("欧元 (EUR)", admin_overview)
        self.assertEqual(source.calls, 1)
        self.assertEqual(plugin._client.cache_ttl, 0.0)
        self.assertEqual(plugin._client.timeout, 15.0)

        admin_overview_again = await self.run_command(
            plugin, "fx", sender_id=ADMIN_WHITELIST_ID
        )
        self.assertIn("常用币种速览", admin_overview_again)
        self.assertEqual(source.calls, 2)

        listing = await self.run_command(
            plugin, "fx list", sender_id=ADMIN_WHITELIST_ID
        )
        self.assertIn("当前可查询币种（仅常用币种，共 3 种）", listing)
        self.assertIn("新台币 (TWD)", listing)

        scope_blocked = await self.run_command(
            plugin, "fx 英镑", sender_id=ADMIN_WHITELIST_ID
        )
        self.assertIn("不在当前可查询范围内", scope_blocked)

        twd_detail = await self.run_command(
            plugin, "fx 新台币", sender_id=ADMIN_WHITELIST_ID
        )
        self.assertIn("中行暂无该币种现汇牌价", twd_detail)
        self.assertNotIn("现钞买入价（外币换人民币）", twd_detail)

    async def test_new_group_values_override_legacy_flat_keys(self) -> None:
        config = {
            "basic": {
                "enabled": True,
                "admin_only": False,
                "plugin_admin_ids": ["new-admin"],
            },
            "command_switches": {
                "overview": True,
                "single": False,
                "multi": True,
                "convert": True,
                "list": True,
                "help": False,
            },
            "data_and_display": {
                "currency_scope": "全部 45 币种",
                "default_currencies": ["JPY"],
                "include_cash_and_middle": True,
                "fallback_to_cash_when_no_spot": False,
            },
            "network_and_cache": {
                "cache_ttl_seconds": 0,
                "request_timeout_seconds": 20,
            },
            "enabled": False,
            "admin_only": True,
            "plugin_admin_ids": ["old-admin"],
            "allow_cmd_overview": False,
            "allow_cmd_single": True,
            "allow_cmd_multi": False,
            "allow_cmd_convert": False,
            "allow_cmd_list": False,
            "allow_cmd_help": True,
            "currency_scope": "仅常用币种列表",
            "default_currencies": ["USD"],
            "include_cash_and_middle": False,
            "fallback_to_cash_when_no_spot": True,
            "cache_ttl_seconds": 99,
            "request_timeout_seconds": 99,
        }
        plugin, source, _ = self.build_plugin(config)
        self.assertTrue(plugin._is_enabled())
        self.assertFalse(plugin._admin_only())
        self.assertEqual(plugin._plugin_admin_ids(), {"new-admin"})
        self.assertTrue(plugin._allow_switch("overview"))
        self.assertFalse(plugin._allow_switch("single"))
        self.assertTrue(plugin._allow_switch("multi"))
        self.assertTrue(plugin._allow_switch("convert"))
        self.assertTrue(plugin._allow_switch("list"))
        self.assertFalse(plugin._allow_switch("help"))
        self.assertIsNone(plugin._scope_codes())
        self.assertEqual(plugin._default_currency_codes(), ["JPY"])
        self.assertTrue(plugin._include_cash_and_middle())
        self.assertFalse(plugin._fallback_to_cash())
        self.assertEqual(plugin._cache_ttl(), 0)
        self.assertEqual(plugin._request_timeout(), 20)

        old_admin = await self.run_command(plugin, "fx 日汇", sender_id="old-admin")
        self.assertIn("权限不足", old_admin)
        self.assertNotIn("发送 /fx help", old_admin)
        self.assertEqual(source.calls, 0)

        new_admin_help = await self.run_command(
            plugin, "fx help", sender_id="new-admin"
        )
        self.assertEqual(new_admin_help, plugin_main.HELP_TEXT)
        self.assertEqual(source.calls, 0)

        blocked = await self.run_command(plugin, "fx 日汇")
        self.assertIn("权限不足", blocked)
        self.assertIn("仅插件管理员可用", blocked)
        self.assertNotIn("发送 /fx help", blocked)
        self.assertEqual(source.calls, 0)

        overview = await self.run_command(plugin, "fx")
        self.assertIn("常用币种速览", overview)
        self.assertIn("日元 (JPY)：买入 4.1503", overview)
        self.assertIn("现钞买入 4.0233", overview)
        self.assertNotIn("美元 (USD)", overview)
        self.assertEqual(source.calls, 1)

        multi = await self.run_command(plugin, "fx 日汇 美汇")
        self.assertIn("多币种速览", multi)
        convert = await self.run_command(plugin, "fx 10000 日汇")
        self.assertIn("415.03 人民币 (CNY)", convert)
        listing = await self.run_command(plugin, "fx list")
        self.assertIn("共 45 种", listing)

        denied_help = await self.run_command(plugin, "fx help")
        self.assertIn("权限不足", denied_help)
        self.assertNotIn("发送 /fx help", denied_help)

    async def test_new_group_false_overrides_legacy_true(self) -> None:
        plugin, source, _ = self.build_plugin(
            {
                "basic": {"enabled": False},
                "enabled": True,
                "command_switches": {"overview": True},
                "allow_cmd_overview": True,
            }
        )
        self.assertFalse(plugin._is_enabled())
        reply = await self.run_command(plugin, "/fx", admin=True)
        self.assertIn("插件未启用", reply)
        self.assertEqual(source.calls, 0)

        plugin, source, _ = self.build_plugin(
            {
                "basic": {
                    "admin_only": True,
                    "plugin_admin_ids": ["new-admin"],
                },
                "admin_only": False,
                "plugin_admin_ids": ["old-admin"],
                "command_switches": {"overview": True},
            }
        )
        self.assertTrue(plugin._admin_only())
        self.assertEqual(plugin._plugin_admin_ids(), {"new-admin"})
        denied = await self.run_command(plugin, "fx", sender_id="old-admin")
        self.assertEqual(denied, "权限不足：当前仅限插件管理员使用 /fx。")
        self.assertEqual(source.calls, 0)
        allowed = await self.run_command(plugin, "fx", sender_id="new-admin")
        self.assertIn("常用币种速览", allowed)
        self.assertEqual(source.calls, 1)

    async def test_legacy_flat_config_fallback_when_groups_missing(self) -> None:
        legacy = {
            "enabled": True,
            "admin_only": True,
            "plugin_admin_ids": [ADMIN_WHITELIST_ID],
            "allow_cmd_overview": False,
            "allow_cmd_single": False,
            "allow_cmd_multi": False,
            "allow_cmd_convert": False,
            "allow_cmd_list": False,
            "allow_cmd_help": True,
            "currency_scope": "仅常用币种列表",
            "default_currencies": ["JPY", "USD"],
            "include_cash_and_middle": True,
            "fallback_to_cash_when_no_spot": False,
            "cache_ttl_seconds": 0,
            "request_timeout_seconds": 15,
        }
        plugin, source, _ = self.build_plugin(legacy)
        self.assertTrue(plugin._is_enabled())
        self.assertTrue(plugin._admin_only())
        self.assertEqual(plugin._plugin_admin_ids(), {ADMIN_WHITELIST_ID})
        self.assertFalse(plugin._allow_switch("overview"))
        self.assertFalse(plugin._allow_switch("single"))
        self.assertFalse(plugin._allow_switch("multi"))
        self.assertFalse(plugin._allow_switch("convert"))
        self.assertFalse(plugin._allow_switch("list"))
        self.assertTrue(plugin._allow_switch("help"))
        self.assertEqual(plugin._scope_codes(), ["JPY", "USD"])
        self.assertEqual(plugin._default_currency_codes(), ["JPY", "USD"])
        self.assertTrue(plugin._include_cash_and_middle())
        self.assertFalse(plugin._fallback_to_cash())
        self.assertEqual(plugin._cache_ttl(), 0)
        self.assertEqual(plugin._request_timeout(), 15)

        denied = await self.run_command(plugin, "fx help")
        self.assertEqual(denied, "权限不足：当前仅限插件管理员使用 /fx。")
        self.assertEqual(source.calls, 0)

        admin_help = await self.run_command(
            plugin, "fx help", sender_id=ADMIN_WHITELIST_ID
        )
        self.assertEqual(admin_help, plugin_main.HELP_TEXT)

        admin_list = await self.run_command(
            plugin, "fx list", sender_id=ADMIN_WHITELIST_ID
        )
        self.assertIn("共 2 种", admin_list)
        self.assertIn("日元 (JPY)", admin_list)
        self.assertIn("美元 (USD)", admin_list)

        admin_detail = await self.run_command(
            plugin, "fx 日汇", sender_id=ADMIN_WHITELIST_ID
        )
        self.assertIn("现钞买入价（外币换人民币）：4.0233", admin_detail)
        self.assertEqual(plugin._client.cache_ttl, 0.0)
        self.assertEqual(plugin._client.timeout, 15.0)

        calls = source.calls
        await self.run_command(plugin, "fx 日汇", sender_id=ADMIN_WHITELIST_ID)
        self.assertEqual(source.calls, calls + 1)

    def test_partial_groups_fall_back_per_key(self) -> None:
        config = {
            "basic": {"enabled": False},
            "command_switches": {"overview": False},
            "allow_cmd_single": False,
            "currency_scope": "仅常用币种列表",
            "default_currencies": ["JPY"],
        }
        plugin, _, _ = self.build_plugin(config)
        self.assertFalse(plugin._is_enabled())
        self.assertFalse(plugin._allow_switch("overview"))
        self.assertFalse(plugin._allow_switch("single"))
        self.assertTrue(plugin._allow_switch("multi"))
        self.assertEqual(plugin._scope_codes(), ["JPY"])
        self.assertEqual(plugin._default_currency_codes(), ["JPY"])


class AstrBotConfigSchemaTest(unittest.TestCase):
    def test_real_astrbot_config_parses_nested_schema(self) -> None:
        from astrbot.api import AstrBotConfig

        schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            sum(len(node["items"]) for node in schema.values()),
            24,
        )
        tmp_dir = Path(tempfile.gettempdir()) / (
            "boc_fx_config_test_" + uuid.uuid4().hex
        )
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            config_path = tmp_dir / "boc_fx_config.json"
            config = AstrBotConfig(str(config_path), schema=schema)
            self.assertTrue(config_path.exists())
            self.assertEqual(
                list(config.keys()),
                [
                    "basic",
                    "command_switches",
                    "data_and_display",
                    "network_and_cache",
                ],
            )
            self.assertEqual(
                config["basic"],
                {"enabled": True, "admin_only": False, "plugin_admin_ids": []},
            )
            self.assertEqual(
                config["command_switches"],
                {
                    "overview": True,
                    "single": True,
                    "multi": True,
                    "convert": True,
                    "list": True,
                    "help": True,
                    "history": True,
                },
            )
            self.assertEqual(
                config["data_and_display"],
                {
                    "currency_scope": "全部 45 币种",
                    "default_currencies": list(DEFAULT_CURRENCIES),
                    "include_cash_and_middle": False,
                    "fallback_to_cash_when_no_spot": True,
                    "spot_output_mode": "仅图片",
                    "history_output_mode": "仅图片",
                    "history_max_text_rows": 30,
                    "card_theme": "深色金融",
                    "convert_output_mode": "仅图片",
                    "help_output_mode": "仅图片",
                },
            )
            self.assertEqual(
                config["network_and_cache"],
                {
                    "cache_ttl_seconds": 60,
                    "request_timeout_seconds": 10,
                    "history_max_days": 730,
                    "enable_history_cache": True,
                },
            )

            config["basic"]["plugin_admin_ids"] = [ADMIN_WHITELIST_ID]
            config["command_switches"]["single"] = False
            config["data_and_display"]["currency_scope"] = "仅常用币种列表"
            config["data_and_display"]["default_currencies"] = ["JPY"]
            config["data_and_display"]["spot_output_mode"] = "仅文字"
            config["data_and_display"]["history_output_mode"] = "仅文字"
            config["data_and_display"]["history_max_text_rows"] = 12
            config["data_and_display"]["card_theme"] = "浅色简约"
            config["data_and_display"]["convert_output_mode"] = "文字 + 图片"
            config["data_and_display"]["help_output_mode"] = "仅文字"
            config["network_and_cache"]["cache_ttl_seconds"] = 0
            config["network_and_cache"]["history_max_days"] = 365
            config["network_and_cache"]["enable_history_cache"] = False
            config.save_config()

            reloaded = AstrBotConfig(str(config_path), schema=schema)
            self.assertEqual(
                reloaded["basic"]["plugin_admin_ids"], [ADMIN_WHITELIST_ID]
            )
            self.assertFalse(reloaded["command_switches"]["single"])
            self.assertEqual(
                reloaded["data_and_display"]["currency_scope"],
                "仅常用币种列表",
            )
            self.assertEqual(
                reloaded["data_and_display"]["default_currencies"], ["JPY"]
            )
            self.assertEqual(
                reloaded["data_and_display"]["spot_output_mode"], "仅文字"
            )
            self.assertEqual(
                reloaded["data_and_display"]["history_output_mode"], "仅文字"
            )
            self.assertEqual(
                reloaded["data_and_display"]["history_max_text_rows"], 12
            )
            self.assertEqual(
                reloaded["data_and_display"]["card_theme"], "浅色简约"
            )
            self.assertEqual(
                reloaded["data_and_display"]["convert_output_mode"], "文字 + 图片"
            )
            self.assertEqual(
                reloaded["data_and_display"]["help_output_mode"], "仅文字"
            )
            self.assertEqual(
                reloaded["network_and_cache"]["cache_ttl_seconds"], 0
            )
            self.assertEqual(
                reloaded["network_and_cache"]["history_max_days"], 365
            )
            self.assertFalse(reloaded["network_and_cache"]["enable_history_cache"])

            plugin = plugin_main.Main(
                context=None, config=reloaded, data_dir=tmp_dir / "data"
            )
            source = FakeSource()
            plugin._client = BocFxClient(
                fetcher=source,
                clock=FakeClock(),
                timeout=1,
                cache_ttl=60,
            )
            denied = asyncio.run(plugin.fx(FakeEvent("fx 日汇")))
            self.assertIn("权限不足", denied.get_plain_text())
            self.assertEqual(source.calls, 0)

            allowed = asyncio.run(
                plugin.fx(
                    FakeEvent("fx 日汇", sender_id=ADMIN_WHITELIST_ID)
                )
            )
            self.assertIn(
                "中国银行外汇牌价 · 日元 (JPY)", allowed.get_plain_text()
            )
            self.assertEqual(source.calls, 1)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 历史牌价解析、缓存与格式化
# ---------------------------------------------------------------------------


class HistoryTimeParsingTest(unittest.TestCase):
    TODAY = date(2026, 12, 18)

    def test_supported_history_currencies_and_thb_mapping(self) -> None:
        expected = {
            "USD",
            "GBP",
            "EUR",
            "MOP",
            "THB",
            "PHP",
            "HKD",
            "CHF",
            "SGD",
            "SEK",
            "DKK",
            "NOK",
            "JPY",
            "CAD",
            "AUD",
            "NZD",
            "KRW",
        }
        self.assertEqual(len(HISTORY_SUPPORTED_CODES), 17)
        self.assertEqual(set(HISTORY_SUPPORTED_CODES), expected)
        self.assertTrue(is_supported_history_code("thb"))
        self.assertTrue(is_supported_history_code("JPY"))
        self.assertFalse(is_supported_history_code("RUB"))
        self.assertFalse(is_supported_history_code("TWD"))
        self.assertEqual(history_client.sina_money_code("THB"), "THP")
        self.assertEqual(history_client.sina_money_code("thb"), "THP")
        self.assertEqual(history_client.sina_money_code("jpy"), "JPY")
        url = build_history_url("THB", "2026-12-01", "2026-12-18", 2)
        self.assertIn("money_code=THP", url)
        self.assertNotIn("money_code=THB", url)
        self.assertIn("type=0", url)
        self.assertIn("startdate=2026-12-01", url)
        self.assertIn("enddate=2026-12-18", url)
        self.assertIn("page=2", url)
        message = unsupported_history_message("RUB")
        self.assertIn("暂不支持该币种", message)
        self.assertIn("卢布", message)

    def test_range_span_tokens(self) -> None:
        cases = {
            "3d": (3, date(2026, 12, 15), "近 3 天"),
            "7d": (7, date(2026, 12, 11), "近 7 天"),
            "1w": (7, date(2026, 12, 11), "近 1 周"),
            "4w": (28, date(2026, 11, 20), "近 4 周"),
            "1m": (30, date(2026, 11, 18), "近 1 个月"),
            "1y": (365, date(2025, 12, 18), "近 1 年"),
            "2y": (730, date(2024, 12, 18), "近 2 年"),
        }
        for token, (span, start, label) in cases.items():
            with self.subTest(token=token):
                query = parse_history_time(token, today=self.TODAY)
                self.assertEqual(query.kind, "range")
                self.assertEqual(query.end_date, self.TODAY)
                self.assertEqual(query.start_date, start)
                self.assertEqual(query.span_days, span)
                self.assertEqual(query.label, label)
        self.assertEqual(
            parse_history_time("2Y", today=self.TODAY).span_days,
            730,
        )
        query_30m = parse_history_time("30m", today=self.TODAY, max_days=3650)
        self.assertEqual(query_30m.start_date, date(2024, 6, 18))
        self.assertEqual(query_30m.label, "近 30 个月")
        self.assertEqual(query_30m.span_days, 900)
        with self.assertRaises(HistoryError) as ctx:
            parse_history_time("30m", today=self.TODAY)
        self.assertIn("最大跨度", str(ctx.exception))
        with self.assertRaises(HistoryError):
            parse_history_time("3y", today=self.TODAY)
        with self.assertRaises(HistoryError):
            parse_history_time("0d", today=self.TODAY)
        with self.assertRaises(HistoryError):
            parse_history_time("abc", today=self.TODAY)

    def test_single_day_tokens_and_future_rejection(self) -> None:
        expected = {
            "2026-12-01": date(2026, 12, 1),
            "2026/12/01": date(2026, 12, 1),
            "12-01": date(2026, 12, 1),
            "01-05": date(2026, 1, 5),
            "昨天": date(2026, 12, 17),
            "前天": date(2026, 12, 16),
        }
        for token, target in expected.items():
            with self.subTest(token=token):
                query = parse_history_time(token, today=self.TODAY)
                self.assertEqual(query.kind, "date")
                self.assertEqual(query.start_date, target)
                self.assertEqual(query.end_date, target)
                self.assertEqual(query.requested_date, target)
        for token in ("昨天", "前天", "1w", "2026-12-01", "12-01"):
            self.assertTrue(is_history_time_token(token))
        for token in ("日汇", "100", "10000", "美汇"):
            self.assertFalse(is_history_time_token(token))
        with self.assertRaises(HistoryError) as ctx:
            parse_history_time("2027-01-01", today=self.TODAY)
        self.assertIn("未来", str(ctx.exception))
        with self.assertRaises(HistoryError):
            parse_history_time("2026-13-40", today=self.TODAY)

    def test_sina_html_table_parsing(self) -> None:
        records = parse_sina_history_html(SINA_HISTORY_HTML_JPY)
        self.assertEqual(len(records), 3)
        first = records[0]
        self.assertEqual(first.date, "2026-12-18")
        self.assertEqual(first.spot_buy, Decimal("4.1416"))
        self.assertEqual(first.cash_buy, Decimal("4.1416"))
        self.assertEqual(first.spot_sell, Decimal("4.1736"))
        self.assertEqual(first.central_parity, Decimal("4.1495"))
        self.assertEqual(first.middle, Decimal("4.1495"))
        third = records[2]
        self.assertEqual(third.date, "2026-12-12")
        self.assertIsNone(third.central_parity)
        self.assertEqual(third.middle, Decimal("4.1492"))
        with self.assertRaises(HistoryError):
            parse_sina_history_html("")
        with self.assertRaises(HistoryError):
            parse_sina_history_html("<html><body>页面改版</body></html>")
        with self.assertRaises(HistoryError):
            parse_sina_history_html(SINA_HISTORY_HTML_JPY.replace("4.1416", "abc", 1))
        self.assertEqual(parse_sina_history_html(build_sina_history_html([])), [])

    def test_history_text_formatting_and_alignment(self) -> None:
        record = HistoryRecord(
            date="2026-12-12",
            spot_buy=Decimal("4.1244"),
            cash_buy=Decimal("4.1244"),
            spot_sell=Decimal("4.1562"),
            middle=Decimal("4.1492"),
        )
        single = format_history_single(
            record,
            "JPY",
            fallback_note="目标日期 2026-12-13 休市，已取最近有效发布日 2026-12-12",
        )
        self.assertIn("中国银行历史牌价 · 日元 (JPY)", single)
        self.assertIn("日期：2026-12-12", single)
        self.assertIn("现汇买入价：4.1244", single)
        self.assertIn("现汇卖出价：4.1562", single)
        self.assertIn(
            "目标日期 2026-12-13 休市，已取最近有效发布日 2026-12-12", single
        )
        self.assertIn(HISTORY_SOURCE_TEXT, single)
        self.assertEqual(
            HISTORY_SOURCE_TEXT,
            "数据来源：中国银行历史牌价（新浪财经归档），仅供参考",
        )
        self.assertNotIn("免验证", single)

        short = make_history_records(date(2026, 10, 1), 45)
        rows_week, granularity_week = align_history_rows(short, 30)
        self.assertEqual(granularity_week, "week")
        self.assertLessEqual(len(rows_week), 30)
        weekly_text = format_history_range(short, "JPY", "近 45 天", max_rows=30)
        self.assertIn("按周对齐", weekly_text)
        self.assertIn("日期        现汇买入   现汇卖出", weekly_text)
        self.assertIn(HISTORY_FOOTER_TEXT, weekly_text)
        row_lines = [line for line in weekly_text.splitlines() if line.startswith("20")]
        self.assertLessEqual(len(row_lines), 30)

        long_records = make_history_records(date(2024, 1, 1), 800)
        rows_month, granularity_month = align_history_rows(long_records, 30)
        self.assertEqual(granularity_month, "month")
        self.assertLessEqual(len(rows_month), 30)
        monthly_text = format_history_range(
            long_records, "JPY", "近 800 天", max_rows=30
        )
        self.assertIn("按月对齐", monthly_text)
        rows_tiny, granularity_tiny = align_history_rows(long_records, 5)
        self.assertEqual(granularity_tiny, "month")
        self.assertEqual(len(rows_tiny), 5)


class HistoryClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_past_range_local_cache_zero_network(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 20)
        query = HistoryTimeQuery(
            "range", date(2026, 12, 1), date(2026, 12, 18), "近 18 天"
        )
        source = FakeHistorySource(rows)
        cache_path = TEST_DATA_ROOT / uuid.uuid4().hex / "history_cache.json"
        client = HistoryClient(
            fetcher=source,
            cache_path=cache_path,
            clock=FakeClock(),
            today_provider=lambda: today,
        )
        first = await client.get_history("JPY", query)
        self.assertEqual(len(first.records), 16)
        self.assertEqual(first.records[0].date, "2026-12-01")
        self.assertEqual(first.records[-1].date, "2026-12-18")
        self.assertEqual(len(source.calls), 1)
        self.assertTrue(cache_path.is_file())
        cache_text = cache_path.read_text(encoding="utf-8")
        self.assertIn("2026-12-18", cache_text)
        self.assertNotIn("2026-12-19", cache_text)
        cache_data = json.loads(cache_text)
        self.assertIn("JPY", cache_data["currencies"])
        self.assertIn(
            "2026-12-18", cache_data["currencies"]["JPY"]["dates"]
        )

        second = await client.get_history("JPY", query)
        self.assertEqual(len(second.records), 16)
        self.assertEqual(len(source.calls), 1)

        other_source = FakeHistorySource(rows)
        other_client = HistoryClient(
            fetcher=other_source,
            cache_path=cache_path,
            clock=FakeClock(),
            today_provider=lambda: today,
        )
        third = await other_client.get_history("JPY", query)
        self.assertEqual(len(third.records), 16)
        self.assertEqual(other_source.calls, [])

    async def test_today_uses_short_ttl_memory_cache(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 18)
        query = HistoryTimeQuery("range", today, today, "今日")
        source = FakeHistorySource(rows)
        clock = FakeClock(1000.0)
        cache_path = TEST_DATA_ROOT / uuid.uuid4().hex / "history_cache.json"
        client = HistoryClient(
            fetcher=source,
            cache_path=cache_path,
            clock=clock,
            today_provider=lambda: today,
            cache_ttl=60,
        )
        first = await client.get_history("JPY", query)
        self.assertEqual(len(first.records), 1)
        self.assertEqual(first.records[0].date, "2026-12-18")
        self.assertEqual(len(source.calls), 1)
        second = await client.get_history("JPY", query)
        self.assertEqual(len(second.records), 1)
        self.assertEqual(len(source.calls), 1)
        clock.advance(61)
        third = await client.get_history("JPY", query)
        self.assertEqual(len(third.records), 1)
        self.assertEqual(len(source.calls), 2)
        self.assertFalse(cache_path.exists())

    async def test_disabled_cache_no_disk_write(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 20)
        query = HistoryTimeQuery(
            "range", date(2026, 12, 1), date(2026, 12, 18), "近 18 天"
        )
        source = FakeHistorySource(rows)
        cache_path = TEST_DATA_ROOT / uuid.uuid4().hex / "history_cache.json"
        client = HistoryClient(
            fetcher=source,
            cache_path=cache_path,
            clock=FakeClock(),
            today_provider=lambda: today,
            enable_cache=False,
        )
        await client.get_history("JPY", query)
        self.assertFalse(cache_path.exists())
        self.assertEqual(len(source.calls), 1)
        await client.get_history("JPY", query)
        self.assertEqual(len(source.calls), 2)

    async def test_concurrent_requests_share_single_fetch(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 20)
        query = HistoryTimeQuery(
            "range", date(2026, 12, 1), date(2026, 12, 18), "近 18 天"
        )
        source = FakeHistorySource(rows, delay=0.01)
        cache_path = TEST_DATA_ROOT / uuid.uuid4().hex / "history_cache.json"
        client = HistoryClient(
            fetcher=source,
            cache_path=cache_path,
            clock=FakeClock(),
            today_provider=lambda: today,
        )
        results = await asyncio.gather(
            *[client.get_history("JPY", query) for _ in range(5)]
        )
        self.assertTrue(all(len(result.records) == 16 for result in results))
        self.assertEqual(len(source.calls), 1)

    async def test_single_day_and_weekend_fallback(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 18)
        source = FakeHistorySource(rows)
        cache_path = TEST_DATA_ROOT / uuid.uuid4().hex / "history_cache.json"
        client = HistoryClient(
            fetcher=source,
            cache_path=cache_path,
            clock=FakeClock(),
            today_provider=lambda: today,
        )
        query = parse_history_time("2026-12-13", today=today)
        result = await client.get_history("JPY", query)
        self.assertTrue(result.is_single)
        self.assertEqual(result.actual_date, "2026-12-12")
        self.assertEqual(len(result.records), 1)
        self.assertEqual(result.records[0].date, "2026-12-12")
        self.assertEqual(
            result.fallback_note,
            "目标日期 2026-12-13 休市，已取最近有效发布日 2026-12-12",
        )
        calls = len(source.calls)
        again = await client.get_history("JPY", query)
        self.assertEqual(len(source.calls), calls)
        self.assertEqual(again.fallback_note, result.fallback_note)
        today_query = parse_history_time("2026-12-18", today=today)
        today_result = await client.get_history("JPY", today_query)
        self.assertEqual(today_result.actual_date, "2026-12-18")
        self.assertEqual(today_result.fallback_note, "")

    async def test_pagination_and_thp_mapping(self) -> None:
        rows = make_history_records(date(2026, 10, 1), 60)
        today = date(2026, 12, 20)
        query = HistoryTimeQuery(
            "range", date(2026, 10, 1), date(2026, 11, 29), "近 2 个月"
        )
        source = FakeHistorySource(rows_by_money_code={"THP": rows})
        cache_path = TEST_DATA_ROOT / uuid.uuid4().hex / "history_cache.json"
        client = HistoryClient(
            fetcher=source,
            cache_path=cache_path,
            clock=FakeClock(),
            today_provider=lambda: today,
        )
        result = await client.get_history("THB", query)
        self.assertEqual(len(result.records), 60)
        self.assertEqual(len(source.calls), 2)
        first_query = parse_qs(urlparse(source.calls[0]).query)
        second_query = parse_qs(urlparse(source.calls[1]).query)
        self.assertEqual(first_query["money_code"], ["THP"])
        self.assertEqual(first_query["page"], ["1"])
        self.assertEqual(second_query["money_code"], ["THP"])
        self.assertEqual(second_query["page"], ["2"])

    async def test_unsupported_currency_and_fetch_failure(self) -> None:
        source = FakeHistorySource([])
        cache_path = TEST_DATA_ROOT / uuid.uuid4().hex / "history_cache.json"
        client = HistoryClient(
            fetcher=source,
            cache_path=cache_path,
            clock=FakeClock(),
            today_provider=lambda: date(2026, 12, 18),
        )
        with self.assertRaises(HistoryError) as ctx:
            await client.get_history(
                "RUB",
                HistoryTimeQuery(
                    "range", date(2026, 12, 1), date(2026, 12, 18), "近 1 周"
                ),
            )
        self.assertIn("暂不支持该币种", str(ctx.exception))
        self.assertEqual(source.calls, [])

        failing = FakeHistorySource(sample_history_records_jpy())
        failing.fail = True
        failing_client = HistoryClient(
            fetcher=failing,
            cache_path=cache_path,
            clock=FakeClock(),
            today_provider=lambda: date(2026, 12, 20),
        )
        with self.assertRaises(HistoryError):
            await failing_client.get_history(
                "JPY",
                HistoryTimeQuery(
                    "range", date(2026, 12, 1), date(2026, 12, 18), "近 18 天"
                ),
            )


# ---------------------------------------------------------------------------
# 纯 Pillow 本地绘图引擎
# ---------------------------------------------------------------------------


class ChartRendererTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rates = sample_rates()
        self.renderer = ChartRenderer(
            charts_dir=TEST_DATA_ROOT / uuid.uuid4().hex / "charts"
        )

    def _png_size(
        self, path: Path, expected_width: int, expected_height: int | None = None
    ) -> tuple[int, int]:
        self.assertTrue(path.is_file())
        self.assertGreater(path.stat().st_size, 500)
        with Image.open(path) as image:
            self.assertEqual(image.format, "PNG")
            width, height = image.size
        self.assertEqual(width, expected_width)
        if expected_height is not None:
            self.assertEqual(height, expected_height)
        return width, height

    def test_spot_single_card_variants(self) -> None:
        base = self.renderer.render_spot_single_card(self.rates["JPY"])
        _, base_height = self._png_size(base, 560)
        self.assertGreater(base_height, 400)
        detail = self.renderer.render_spot_single_card(
            self.rates["JPY"],
            include_cash_and_middle=True,
            from_stale_cache=True,
        )
        _, detail_height = self._png_size(detail, 560)
        self.assertGreater(detail_height, base_height)
        cash = self.renderer.render_spot_single_card(self.rates["TWD"])
        self._png_size(cash, 560)
        no_spot = self.renderer.render_spot_single_card(
            self.rates["TWD"], fallback_to_cash_when_no_spot=False
        )
        self._png_size(no_spot, 560)

    def test_spot_overview_card_adaptive_height(self) -> None:
        two = self.renderer.render_spot_overview_card(
            self.rates,
            ["JPY", "USD"],
            "中国银行外汇牌价 · 多币种速览",
        )
        _, height_two = self._png_size(two, 680)
        five = self.renderer.render_spot_overview_card(
            self.rates,
            ["JPY", "USD", "TWD", "GBP", "EUR"],
            "中国银行外汇牌价 · 多币种速览",
            include_cash_and_middle=True,
        )
        _, height_five = self._png_size(five, 680)
        self.assertGreater(height_five, height_two)

    def test_history_chart_1w_1m_1y(self) -> None:
        cases = [
            ("1w", make_history_records(date(2026, 12, 12), 7), "近 1 周"),
            ("1m", make_history_records(date(2026, 11, 18), 30), "近 1 个月"),
            ("1y", make_history_records(date(2025, 12, 18), 260), "近 1 年"),
        ]
        for label, records, period in cases:
            with self.subTest(period=label):
                path = self.renderer.render_history_chart(
                    records, "日元 (JPY)", period
                )
                width, height = self._png_size(path, 1140, 600)
                self.assertEqual((width, height), (1140, 600))
                self.assertGreater(path.stat().st_size, 2000)

        with self.assertRaises(ChartRenderError):
            build_history_chart_image(
                make_history_records(date(2026, 12, 1), 1), "日元 (JPY)", "单日"
            )

    def test_nice_axis_and_step(self) -> None:
        self.assertGreater(nice_step(0.12, 5), 0)
        axis_min, axis_max, axis_step, ticks = compute_nice_axis(
            [4.10, 4.22], target_ticks=5
        )
        self.assertLessEqual(axis_min, 4.10)
        self.assertGreaterEqual(axis_max, 4.22)
        self.assertGreater(axis_step, 0)
        self.assertTrue(5 <= len(ticks) <= 7)
        self.assertEqual(ticks, sorted(ticks))

    def test_extreme_label_avoidance_no_overlap_no_line_crossing(self) -> None:
        anchors = [
            ExtremeAnchor("sell_high", "卖高 4.2000", (120, 70), "#F57272"),
            ExtremeAnchor("sell_low", "卖低 4.1000", (260, 300), "#F57272"),
            ExtremeAnchor("buy_high", "买高 4.1800", (120, 95), "#42D3A4"),
            ExtremeAnchor("buy_low", "买低 4.0800", (260, 330), "#42D3A4"),
        ]
        segments = [
            ((80, 80), (300, 280)),
            ((80, 110), (300, 310)),
        ]
        mean_lines = [180.0, 210.0]
        fixed_rects = [(90, 170, 150, 192)]
        bounds = (60, 40, 420, 360)
        placements = plan_extreme_labels(
            anchors,
            segments=segments,
            mean_lines=mean_lines,
            fixed_rects=fixed_rects,
            bounds=bounds,
            measure=lambda text: (len(text) * 8.0, 14.0),
            line_x_range=(60, 420),
        )
        self.assertEqual(len(placements), 4)
        self.assertEqual(
            {placement.key for placement in placements},
            {"sell_high", "sell_low", "buy_high", "buy_low"},
        )
        for placement in placements:
            x0, y0, x1, y1 = placement.rect
            self.assertGreaterEqual(x0, bounds[0] - 0.01)
            self.assertGreaterEqual(y0, bounds[1] - 0.01)
            self.assertLessEqual(x1, bounds[2] + 0.01)
            self.assertLessEqual(y1, bounds[3] + 0.01)
            for seg_start, seg_end in segments:
                self.assertFalse(
                    chart_renderer._segment_hits_rect(
                        seg_start, seg_end, placement.rect, 0.5
                    )
                )
            for line_y in mean_lines:
                self.assertFalse(y0 <= line_y <= y1)
            self.assertFalse(
                chart_renderer._rects_overlap(
                    placement.rect, fixed_rects[0], 0.5
                )
            )
        for index in range(len(placements)):
            for other in range(index + 1, len(placements)):
                self.assertFalse(
                    chart_renderer._rects_overlap(
                        placements[index].rect,
                        placements[other].rect,
                        1.0,
                    )
                )

    def test_charts_dir_cleanup_old_pngs(self) -> None:
        charts_dir = TEST_DATA_ROOT / uuid.uuid4().hex / "charts"
        charts_dir.mkdir(parents=True, exist_ok=True)
        old_file = charts_dir / "old.png"
        old_file.write_bytes(b"old")
        old_time = time.time() - 700
        os.utime(old_file, (old_time, old_time))
        fresh_file = charts_dir / "fresh.png"
        fresh_file.write_bytes(b"fresh")
        renderer = ChartRenderer(charts_dir=charts_dir, max_age_seconds=600)
        path = renderer.render_spot_single_card(self.rates["JPY"])
        self.assertTrue(path.is_file())
        self.assertFalse(old_file.exists())
        self.assertTrue(fresh_file.exists())

    def test_missing_font_raises_chart_render_error(self) -> None:
        with patch.object(chart_renderer, "font_candidate_paths", return_value=[]):
            with self.assertRaises(ChartRenderError):
                self.renderer.render_spot_single_card(self.rates["JPY"])
        image = build_spot_single_image(self.rates["JPY"])
        self.assertIsNotNone(image)
        overview = build_spot_overview_image(
            self.rates, ["JPY"], "中国银行外汇牌价 · 多币种速览"
        )
        self.assertIsNotNone(overview)


# ---------------------------------------------------------------------------
# v0.6.0 主流程：输出模式、历史指令与 LLM 工具
# ---------------------------------------------------------------------------


class PluginV060Test(PluginTestBase):
    async def test_default_output_mode_generates_images(self) -> None:
        data_dir = TEST_DATA_ROOT / uuid.uuid4().hex
        plugin, source, _ = self.build_plugin(text_mode=False, data_dir=data_dir)
        self.assertEqual(plugin._spot_output_mode(), "仅图片")
        overview = await self.run_command_result(plugin, "/fx")
        self.assertEqual(overview.kind, "image")
        self.assertTrue(Path(overview.image_path).is_file())
        self.assertEqual(Path(overview.image_path).parent.parent, data_dir)
        with Image.open(overview.image_path) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size[0], 680)
        single = await self.run_command_result(plugin, "/fx 日汇")
        self.assertEqual(single.kind, "image")
        with Image.open(single.image_path) as image:
            self.assertEqual(image.size[0], 560)
        self.assertEqual(plugin._convert_output_mode(), "仅图片")
        conversion = await self.run_command_result(plugin, "/fx 10000 日汇")
        self.assertEqual(conversion.kind, "image")
        self.assertTrue(Path(conversion.image_path).is_file())
        with Image.open(conversion.image_path) as image:
            self.assertEqual(image.size[0], 560)
        self.assertEqual(source.calls, 1)

    async def test_spot_output_modes_and_fallback(self) -> None:
        text_plugin, _, _ = self.build_plugin(
            {"data_and_display": {"spot_output_mode": "仅文字"}},
            text_mode=False,
        )
        text_result = await self.run_command_result(text_plugin, "/fx 日汇")
        self.assertEqual(text_result.kind, "plain")
        self.assertIn(
            "中国银行外汇牌价 · 日元 (JPY)", text_result.get_plain_text()
        )

        both_plugin, _, _ = self.build_plugin(
            {"data_and_display": {"spot_output_mode": "文字 + 图片"}},
            text_mode=False,
        )
        both_result = await self.run_command_result(both_plugin, "/fx 日汇")
        self.assertEqual(both_result.kind, "chain")
        self.assertEqual(len(both_result.chain), 2)
        self.assertIsInstance(both_result.chain[0], Comp.Plain)
        self.assertIsInstance(both_result.chain[1], Comp.Image)
        self.assertIn(
            "中国银行外汇牌价 · 日元 (JPY)", both_result.chain[0].text
        )
        self.assertTrue(Path(both_result.chain[1].path).is_file())

        for mode in ("仅图片", "文字 + 图片"):
            with self.subTest(fallback_mode=mode):
                plugin, _, _ = self.build_plugin(
                    {"data_and_display": {"spot_output_mode": mode}},
                    text_mode=False,
                )
                with patch.object(
                    plugin._renderer,
                    "render_spot_single_card",
                    side_effect=ChartRenderError("no font"),
                ):
                    result = await self.run_command_result(plugin, "/fx 日汇")
                self.assertEqual(result.kind, "plain")
                self.assertIn(
                    "中国银行外汇牌价 · 日元 (JPY)", result.get_plain_text()
                )

    async def test_history_output_modes_and_single_day_text(self) -> None:
        rows = make_history_records(date(2026, 10, 1), 90)
        today = date(2026, 12, 18)

        def build(mode: str, **data_extra: Any):
            source = FakeHistorySource(rows)
            data = {
                "data_and_display": {
                    "history_output_mode": mode,
                    **data_extra,
                }
            }
            plugin, _, _ = self.build_plugin(
                data,
                text_mode=False,
                history_fetcher=source,
                history_today=today,
            )
            return plugin, source

        image_plugin, _ = build("仅图片")
        image_result = await self.run_command_result(image_plugin, "/fx 日汇 1w")
        self.assertEqual(image_result.kind, "image")
        self.assertTrue(Path(image_result.image_path).is_file())
        with Image.open(image_result.image_path) as image:
            self.assertEqual(image.size, (1140, 600))

        text_plugin, _ = build("仅文字")
        text_result = await self.run_command_result(text_plugin, "/fx 日汇 1w")
        self.assertEqual(text_result.kind, "plain")
        text = text_result.get_plain_text()
        self.assertIn("中国银行历史牌价 · 日元 (JPY) · 近 1 周", text)
        self.assertIn("日期        现汇买入   现汇卖出", text)
        self.assertIn(HISTORY_FOOTER_TEXT, text)

        both_plugin, _ = build("文字 + 图片")
        both_result = await self.run_command_result(both_plugin, "/fx 日汇 1w")
        self.assertEqual(both_result.kind, "chain")
        self.assertIsInstance(both_result.chain[0], Comp.Plain)
        self.assertIsInstance(both_result.chain[1], Comp.Image)
        self.assertIn(
            "中国银行历史牌价 · 日元 (JPY) · 近 1 周",
            both_result.chain[0].text,
        )
        self.assertTrue(Path(both_result.chain[1].path).is_file())

        auto_text_plugin, _ = build(
            "自动（超行数出图）", history_max_text_rows=30
        )
        auto_text = await self.run_command_result(
            auto_text_plugin, "/fx 日汇 1w"
        )
        self.assertEqual(auto_text.kind, "plain")
        self.assertIn(
            "中国银行历史牌价 · 日元 (JPY) · 近 1 周",
            auto_text.get_plain_text(),
        )

        auto_image_plugin, _ = build(
            "自动（超行数出图）", history_max_text_rows=3
        )
        auto_image = await self.run_command_result(
            auto_image_plugin, "/fx 日汇 1w"
        )
        self.assertEqual(auto_image.kind, "image")
        self.assertTrue(Path(auto_image.image_path).is_file())

        single_plugin, _ = build("仅图片")
        single_result = await self.run_command_result(
            single_plugin, "/fx 日汇 2026-12-12"
        )
        self.assertEqual(single_result.kind, "plain")
        single_text = single_result.get_plain_text()
        self.assertIn("日期：2026-12-12", single_text)
        self.assertIn(HISTORY_SOURCE_TEXT, single_text)

        fallback_plugin, _ = build("仅图片")
        with patch.object(
            fallback_plugin._renderer,
            "render_history_chart",
            side_effect=ChartRenderError("render failed"),
        ):
            fallback_result = await self.run_command_result(
                fallback_plugin, "/fx 日汇 1w"
            )
        self.assertEqual(fallback_result.kind, "plain")
        self.assertIn(
            "中国银行历史牌价 · 日元 (JPY) · 近 1 周",
            fallback_result.get_plain_text(),
        )

    async def test_history_routes_and_error_messages(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 18)
        source = FakeHistorySource(rows)
        plugin, _, _ = self.build_plugin(
            {"data_and_display": {"history_output_mode": "仅文字"}},
            text_mode=False,
            history_fetcher=source,
            history_today=today,
        )
        for command, needle in (
            ("/fx 日汇 1w", "中国银行历史牌价 · 日元 (JPY) · 近 1 周"),
            ("/fx 1w 日汇", "中国银行历史牌价 · 日元 (JPY) · 近 1 周"),
            ("/fx 历史 日汇 1w", "中国银行历史牌价 · 日元 (JPY) · 近 1 周"),
            ("/fx 走势 日汇 1m", "中国银行历史牌价 · 日元 (JPY) · 近 1 个月"),
            ("/fx 日汇 2026-12-12", "日期：2026-12-12"),
            ("/fx 日汇 12-12", "日期：2026-12-12"),
            ("/fx 日汇 2026/12/12", "日期：2026-12-12"),
            ("/fx 日汇 昨天", "日期：2026-12-17"),
            ("/fx 日汇 前天", "日期：2026-12-16"),
        ):
            with self.subTest(command=command):
                result = await self.run_command(plugin, command)
                self.assertIn(needle, result)

        fallback = await self.run_command(plugin, "/fx 日汇 2026-12-13")
        self.assertIn(
            "目标日期 2026-12-13 休市，已取最近有效发布日 2026-12-12",
            fallback,
        )

        for command, needle in (
            ("/fx 卢布 1w", "暂不支持该币种"),
            ("/fx 人民币 1m", "暂无中行历史外汇牌价"),
            ("/fx 日汇 30m", "最大跨度"),
            ("/fx 日汇 2027-01-01", "未来"),
            ("/fx 历史", "历史查询需要指定时间范围或日期"),
            ("/fx 1w", "请指定要查询历史的币种"),
            ("/fx 日汇 美汇 1m", "一次只能查询一个币种"),
            ("/fx 日汇 1w 1m", "一次只能指定一个"),
        ):
            with self.subTest(error_command=command):
                reply = await self.run_command(plugin, command)
                self.assertIn(needle, reply)

    async def test_history_switch_permission_and_admin_exemption(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 18)
        config = {
            "basic": {"plugin_admin_ids": [ADMIN_WHITELIST_ID]},
            "command_switches": {"history": False},
            "data_and_display": {
                "history_output_mode": "仅文字",
                "help_output_mode": "仅文字",
            },
        }
        source = FakeHistorySource(rows)
        plugin, _, _ = self.build_plugin(
            config,
            text_mode=False,
            history_fetcher=source,
            history_today=today,
        )
        denied = await self.run_command(plugin, "/fx 日汇 1w")
        self.assertIn("权限不足", denied)
        self.assertIn("历史与走势", denied)
        self.assertEqual(source.calls, [])

        help_reply = await self.run_command(plugin, "fx help")
        self.assertNotIn("/fx 日汇 1w", help_reply)
        self.assertNotIn("历史牌价与走势分析", help_reply)

        for role, sender_id, admin in (
            ("native", NATIVE_ADMIN_ID, True),
            ("whitelist", ADMIN_WHITELIST_ID, False),
        ):
            with self.subTest(role=role):
                admin_source = FakeHistorySource(rows)
                admin_plugin, _, _ = self.build_plugin(
                    config,
                    text_mode=False,
                    history_fetcher=admin_source,
                    history_today=today,
                )
                reply = await self.run_command(
                    admin_plugin,
                    "/fx 日汇 1w",
                    sender_id=sender_id,
                    admin=admin,
                )
                self.assertIn("中国银行历史牌价 · 日元 (JPY) · 近 1 周", reply)
                self.assertGreaterEqual(len(admin_source.calls), 1)
                admin_help = await self.run_command(
                    admin_plugin,
                    "fx help",
                    sender_id=sender_id,
                    admin=admin,
                )
                self.assertEqual(admin_help, plugin_main.HELP_TEXT)
                self.assertIn("/fx 日汇 1w", admin_help)

    async def test_history_local_cache_via_main(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 20)
        source = FakeHistorySource(rows)
        data_dir = TEST_DATA_ROOT / uuid.uuid4().hex
        plugin, _, _ = self.build_plugin(
            {"data_and_display": {"history_output_mode": "仅文字"}},
            text_mode=False,
            data_dir=data_dir,
            history_fetcher=source,
            history_today=today,
        )
        first = await self.run_command(plugin, "/fx 日汇 1w")
        self.assertIn("中国银行历史牌价 · 日元 (JPY) · 近 1 周", first)
        calls_after_first = len(source.calls)
        self.assertGreaterEqual(calls_after_first, 1)
        self.assertTrue((data_dir / "history_cache.json").is_file())
        second = await self.run_command(plugin, "/fx 日汇 1w")
        self.assertIn("中国银行历史牌价 · 日元 (JPY) · 近 1 周", second)
        self.assertEqual(len(source.calls), calls_after_first)

    async def test_llm_tool_history_period_and_date(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 18)
        source = FakeHistorySource(rows)
        plugin, _, _ = self.build_plugin(
            {"command_switches": {"history": False}},
            history_fetcher=source,
            history_today=today,
        )
        event = FakeEvent("hi")
        period_reply = await plugin.query_boc_fx(
            event, currencies="日汇", period="1w"
        )
        self.assertIn("中国银行历史牌价 · 日元 (JPY) · 近 1 周", period_reply)
        self.assertIn(HISTORY_FOOTER_TEXT, period_reply)
        date_reply = await plugin.query_boc_fx(
            event, currencies="日元", date="2026-12-12"
        )
        self.assertIn("日期：2026-12-12", date_reply)
        self.assertIn(HISTORY_SOURCE_TEXT, date_reply)
        yesterday_reply = await plugin.query_boc_fx(
            event, currencies="日元", date="昨天"
        )
        self.assertIn("日期：2026-12-17", yesterday_reply)
        both = await plugin.query_boc_fx(
            event, currencies="日元", period="1w", date="2026-12-12"
        )
        self.assertIn("只能提供一个", both)
        multi = await plugin.query_boc_fx(
            event, currencies="日汇 美汇", period="1w"
        )
        self.assertIn("一次只能指定一个币种", multi)
        with_amount = await plugin.query_boc_fx(
            event, currencies="日汇", period="1w", amount=100
        )
        self.assertIn("不支持金额换算", with_amount)
        unsupported = await plugin.query_boc_fx(
            event, currencies="卢布", period="1w"
        )
        self.assertIn("暂不支持该币种", unsupported)
        missing = await plugin.query_boc_fx(event, period="1w")
        self.assertIn("历史查询需要指定一个币种", missing)


# ---------------------------------------------------------------------------
# v0.6.1：LLM 工具同步输出形式并自动发图
# ---------------------------------------------------------------------------


class PluginV061LlmImageTest(PluginTestBase):
    def assert_sent_image(
        self, event: FakeEvent, *, width: int, height: int | None = None
    ) -> Path:
        self.assertEqual(len(event.sent), 1)
        message = event.sent[0]
        self.assertIsInstance(message, MessageChain)
        self.assertEqual(len(message.chain), 1)
        component = message.chain[0]
        self.assertIsInstance(component, Comp.Image)
        path = Path(component.path)
        self.assertTrue(path.is_file())
        with Image.open(path) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size[0], width)
            if height is not None:
                self.assertEqual(image.size[1], height)
        return path

    def _image_plugin(self, config: dict[str, Any] | None = None):
        rows = sample_history_records_jpy()
        today = date(2026, 12, 18)
        plugin, _, _ = self.build_plugin(
            config,
            text_mode=False,
            history_fetcher=FakeHistorySource(rows),
            history_today=today,
        )
        return plugin

    async def test_default_image_mode_sends_images_for_llm_queries(self) -> None:
        plugin = self._image_plugin()

        event = FakeEvent("hi")
        reply = await plugin.query_boc_fx(event)
        self.assert_sent_image(event, width=680)
        self.assertIn("日元 (JPY)：买入 4.1503 ｜ 卖出 4.1823", reply)
        self.assertIn("美元 (USD)：买入 712.34 ｜ 卖出 715.36", reply)
        self.assertIn("已直接发送到当前会话", reply)

        event = FakeEvent("hi")
        reply = await plugin.query_boc_fx(event, currencies="日汇")
        self.assert_sent_image(event, width=560)
        self.assertIn("现汇买入价（外币换人民币）：4.1503", reply)
        self.assertIn("现汇卖出价（人民币买外币）：4.1823", reply)
        self.assertIn("已直接发送到当前会话", reply)

        event = FakeEvent("hi")
        reply = await plugin.query_boc_fx(event, currencies="日汇 美汇")
        self.assert_sent_image(event, width=680)
        self.assertIn("多币种速览", reply)
        self.assertIn("4.1503", reply)
        self.assertIn("712.34", reply)
        self.assertIn("已直接发送到当前会话", reply)

        event = FakeEvent("hi")
        reply = await plugin.query_boc_fx(event, currencies="日汇", period="1w")
        self.assert_sent_image(event, width=1140, height=600)
        self.assertIn("中国银行历史牌价 · 日元 (JPY) · 近 1 周", reply)
        self.assertIn("4.1388", reply)
        self.assertIn("4.1708", reply)
        self.assertIn("已直接发送到当前会话", reply)

        event = FakeEvent("hi")
        reply = await plugin.query_boc_fx(event, currencies="日汇", amount=10000)
        self.assert_sent_image(event, width=560)
        self.assertIn("415.03 人民币 (CNY)", reply)
        self.assertIn("已直接发送到当前会话", reply)

    async def test_text_mode_does_not_send_images(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 18)
        plugin, _, _ = self.build_plugin(
            history_fetcher=FakeHistorySource(rows),
            history_today=today,
        )
        cases = [
            (),
            ("日汇",),
            ("日汇 美汇",),
            ("日汇", "1w"),
        ]
        for label, args in zip(
            ("overview", "single", "multi", "history"),
            cases,
        ):
            with self.subTest(case=label):
                event = FakeEvent("hi")
                if not args:
                    reply = await plugin.query_boc_fx(event)
                elif len(args) == 1:
                    reply = await plugin.query_boc_fx(event, currencies=args[0])
                else:
                    reply = await plugin.query_boc_fx(
                        event, currencies=args[0], period=args[1]
                    )
                self.assertEqual(event.sent, [])
                self.assertNotIn("已直接发送到当前会话", reply)
                self.assertNotIn("注：对应的外汇牌价图片", reply)

    async def test_history_single_day_never_sends_image(self) -> None:
        plugin = self._image_plugin()
        for date_text in ("2026-12-12", "昨天"):
            with self.subTest(date=date_text):
                event = FakeEvent("hi")
                reply = await plugin.query_boc_fx(
                    event, currencies="日汇", date=date_text
                )
                self.assertEqual(event.sent, [])
                self.assertNotIn("已直接发送到当前会话", reply)
                self.assertIn("中国银行历史牌价 · 日元 (JPY)", reply)
                self.assertIn(HISTORY_SOURCE_TEXT, reply)
        event = FakeEvent("hi")
        reply = await plugin.query_boc_fx(
            event, currencies="日汇", date="2026-12-12"
        )
        self.assertIn("日期：2026-12-12", reply)

    async def test_auto_history_output_mode_boundary(self) -> None:
        rows = sample_history_records_jpy()
        today = date(2026, 12, 18)
        text_plugin, _, _ = self.build_plugin(
            {
                "data_and_display": {
                    "history_output_mode": "自动（超行数出图）",
                    "history_max_text_rows": 30,
                }
            },
            text_mode=False,
            history_fetcher=FakeHistorySource(rows),
            history_today=today,
        )
        event = FakeEvent("hi")
        reply = await text_plugin.query_boc_fx(
            event, currencies="日汇", period="1w"
        )
        self.assertEqual(event.sent, [])
        self.assertIn("中国银行历史牌价 · 日元 (JPY) · 近 1 周", reply)
        self.assertNotIn("已直接发送到当前会话", reply)

        image_plugin, _, _ = self.build_plugin(
            {
                "data_and_display": {
                    "history_output_mode": "自动（超行数出图）",
                    "history_max_text_rows": 3,
                }
            },
            text_mode=False,
            history_fetcher=FakeHistorySource(rows),
            history_today=today,
        )
        event = FakeEvent("hi")
        reply = await image_plugin.query_boc_fx(
            event, currencies="日汇", period="1w"
        )
        self.assert_sent_image(event, width=1140, height=600)
        self.assertIn("中国银行历史牌价 · 日元 (JPY) · 近 1 周", reply)
        self.assertIn("已直接发送到当前会话", reply)

    async def test_send_failure_and_render_fallback_plain_text(self) -> None:
        plugin = self._image_plugin()

        event = FakeEvent("hi", send_error=RuntimeError("send failed"))
        reply = await plugin.query_boc_fx(event)
        self.assertEqual(event.sent, [])
        self.assertIn("中国银行外汇牌价 · 常用币种速览", reply)
        self.assertIn("4.1503", reply)
        self.assertNotIn("已直接发送到当前会话", reply)

        event = FakeEvent("hi", send_enabled=False)
        reply = await plugin.query_boc_fx(event, currencies="日汇")
        self.assertEqual(event.sent, [])
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", reply)
        self.assertIn("4.1503", reply)
        self.assertNotIn("已直接发送到当前会话", reply)

        event = FakeEvent("hi")
        with patch.object(
            plugin._renderer,
            "render_spot_single_card",
            side_effect=ChartRenderError("no font"),
        ):
            reply = await plugin.query_boc_fx(event, currencies="日汇")
        self.assertEqual(event.sent, [])
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", reply)
        self.assertIn("4.1503", reply)
        self.assertNotIn("已直接发送到当前会话", reply)

        event = FakeEvent("hi")
        with patch.object(
            plugin._renderer,
            "render_history_chart",
            side_effect=ChartRenderError("render failed"),
        ):
            reply = await plugin.query_boc_fx(
                event, currencies="日汇", period="1w"
            )
        self.assertEqual(event.sent, [])
        self.assertIn("中国银行历史牌价 · 日元 (JPY) · 近 1 周", reply)
        self.assertNotIn("已直接发送到当前会话", reply)


# ---------------------------------------------------------------------------
# v0.6.9：帮助图片化、尾部文字、换算卡、口语金额、双主题与异步渲染
# ---------------------------------------------------------------------------


class ChartV069Test(unittest.TestCase):
    def setUp(self) -> None:
        self.rates = sample_rates()
        self.renderer = ChartRenderer(
            charts_dir=TEST_DATA_ROOT / uuid.uuid4().hex / "charts"
        )

    def _png_size(
        self, path: Path, expected_width: int, min_height: int = 200
    ) -> tuple[int, int]:
        self.assertTrue(path.is_file())
        self.assertGreater(path.stat().st_size, 1000)
        with Image.open(path) as image:
            self.assertEqual(image.format, "PNG")
            width, height = image.size
        self.assertEqual(width, expected_width)
        self.assertGreater(height, min_height)
        return width, height

    def test_conversion_card_structures_dark_and_light(self) -> None:
        cases = [
            ("foreign_to_cny", Decimal("10000"), "JPY", None),
            ("cny_to_foreign", Decimal("500"), "CNY", "JPY"),
            ("cross", Decimal("100"), "USD", "JPY"),
            ("cash_fallback", Decimal("1000"), "TWD", None),
        ]
        source_text = (ROOT / "chart_renderer.py").read_text(encoding="utf-8")
        self.assertNotIn("↔", source_text)
        source_bytes: dict[str, dict[str, bytes]] = {}
        for label, amount, source, target in cases:
            source_bytes[label] = {}
            for theme in ("dark", "light"):
                with self.subTest(case=label, theme=theme):
                    path = self.renderer.render_conversion_card(
                        amount,
                        source,
                        target,
                        self.rates,
                        fallback_to_cash_when_no_spot=True,
                        theme=theme,
                    )
                    self._png_size(path, 560, min_height=300)
                    source_bytes[label][theme] = path.read_bytes()
                    image = build_conversion_image(
                        amount,
                        source,
                        target,
                        self.rates,
                        fallback_to_cash_when_no_spot=True,
                        theme=theme,
                    )
                    self.assertEqual(image.size[0], 560)
            with self.subTest(case=label, check="theme_diff"):
                self.assertNotEqual(
                    source_bytes[label]["dark"], source_bytes[label]["light"]
                )

    def test_all_five_cards_dark_and_light(self) -> None:
        self.assertEqual(get_theme("浅色简约").key, "light")
        self.assertEqual(get_theme("深色金融").key, "dark")
        self.assertEqual(get_theme("light").key, "light")
        self.assertEqual(get_theme("dark"), DARK_THEME)
        self.assertEqual(get_theme("浅色简约"), LIGHT_THEME)
        records = make_history_records(date(2026, 12, 1), 10)
        sections = plugin_main.make_help_sections("/")
        builders = [
            (
                "single",
                560,
                lambda theme: self.renderer.render_spot_single_card(
                    self.rates["JPY"], theme=theme
                ),
            ),
            (
                "overview",
                680,
                lambda theme: self.renderer.render_spot_overview_card(
                    self.rates,
                    ["JPY", "USD"],
                    "中国银行外汇牌价 · 多币种速览",
                    theme=theme,
                ),
            ),
            (
                "history",
                1140,
                lambda theme: self.renderer.render_history_chart(
                    records, "日元 (JPY)", "近 1 周", theme=theme
                ),
            ),
            (
                "conversion",
                560,
                lambda theme: self.renderer.render_conversion_card(
                    Decimal("10000"),
                    "JPY",
                    None,
                    self.rates,
                    theme=theme,
                ),
            ),
            (
                "help",
                760,
                lambda theme: self.renderer.render_help_card(
                    sections,
                    title=plugin_main.HELP_TITLE,
                    subtitle="完整用法",
                    footer="牌价数据仅供参考",
                    theme=theme,
                ),
            ),
        ]
        for label, width, renderer_fn in builders:
            images: dict[str, bytes] = {}
            for theme in ("dark", "light"):
                with self.subTest(card=label, theme=theme):
                    path = renderer_fn(theme)
                    self._png_size(path, width)
                    images[theme] = path.read_bytes()
            with self.subTest(card=label, check="theme_diff"):
                self.assertNotEqual(images["dark"], images["light"])

    def test_help_card_adaptive_height_and_no_abbreviation(self) -> None:
        full_sections = plugin_main.make_help_sections("/")
        filtered_sections = plugin_main.make_help_sections("/", {"overview"})
        full = build_help_image(full_sections, subtitle="完整用法")
        filtered = build_help_image(filtered_sections, subtitle="仅速览")
        self.assertEqual(full.size[0], 760)
        self.assertEqual(filtered.size[0], 760)
        self.assertGreater(full.size[1], filtered.size[1])
        joined = json.dumps(full_sections, ensure_ascii=False)
        self.assertNotIn("常用简称", joined)
        self.assertNotIn("日汇=", joined)
        self.assertNotIn("X汇", joined)
        self.assertNotIn("常用简称", plugin_main.HELP_TEXT)
        self.assertNotIn("日汇=", plugin_main.HELP_TEXT)
        self.assertNotIn("X汇", plugin_main.HELP_TEXT)

    def test_example_images_exist_and_are_valid_png(self) -> None:
        expected = {
            "spot_single.png": 560,
            "spot_overview.png": 680,
            "history_1m.png": 1140,
            "convert_jpy.png": 560,
            "help_card.png": 760,
        }
        for name, width in expected.items():
            with self.subTest(example=name):
                path = ROOT / "examples" / name
                self.assertTrue(path.is_file())
                self.assertGreater(path.stat().st_size, 2000)
                with Image.open(path) as image:
                    self.assertEqual(image.format, "PNG")
                    self.assertEqual(image.size[0], width)


class PluginV069Test(PluginTestBase):
    def _history_plugin(self, config=None, *, text_mode=True, context=None):
        rows = sample_history_records_jpy()
        today = date(2026, 12, 18)
        return self.build_plugin(
            config,
            text_mode=text_mode,
            history_fetcher=FakeHistorySource(rows),
            history_today=today,
            context=context,
        )

    async def test_help_image_dynamic_sections_and_no_abbreviation(self) -> None:
        plugin, _, _ = self.build_plugin(text_mode=False)
        result = await self.run_command_result(plugin, "/fx help")
        self.assertEqual(result.kind, "image")
        self.assertTrue(Path(result.image_path).is_file())
        with Image.open(result.image_path) as image:
            self.assertEqual(image.size[0], 760)

        sections = plugin._help_sections(FakeEvent("x"))
        self.assertEqual(
            [section["title"] for section in sections],
            ["实时牌价查询", "历史牌价与走势", "现汇金额换算"],
        )
        self.assertEqual([len(section["items"]) for section in sections], [4, 3, 3])
        text = plugin_main.HELP_TEXT
        for needle in (
            "实时牌价查询",
            "历史牌价与走势",
            "现汇金额换算",
            "/fx 日汇 1w",
            "/fx 日汇 2026-12-01",
            "/fx 日汇 1m 文字",
            "/fx 10000 日汇",
            "/fx 500 人民币 日汇",
            "/fx 100 usd -> jpy",
            "支持 1万 / 5万 / 2.5k / 1.5w",
            "尾部加「文字」可临时输出纯文本",
        ):
            self.assertIn(needle, text)
        self.assertNotIn("常用简称", text)
        self.assertNotIn("日汇=", text)
        self.assertNotIn("X汇", text)

        filtered_config = {
            "command_switches": {
                "overview": False,
                "multi": False,
                "list": False,
                "convert": False,
            },
            "data_and_display": {"help_output_mode": "仅文字"},
        }
        normal_plugin, _, _ = self.build_plugin(filtered_config, text_mode=False)
        reply = await self.run_command(normal_plugin, "fx help")
        self.assertIn("中国银行外汇牌价查询 · 使用说明", reply)
        self.assertIn("查看单个币种牌价", reply)
        self.assertIn("/fx 日汇 1w", reply)
        self.assertIn("/fx 日汇 2026-12-01", reply)
        self.assertIn("/fx 日汇 1m 文字", reply)
        for absent in (
            "常用币种速览",
            "同时查看多个币种",
            "/fx list",
            "现汇金额换算",
            "/fx 10000 日汇",
            "/fx 500 人民币 日汇",
            "常用简称",
            "日汇=",
            "X汇",
        ):
            self.assertNotIn(absent, reply)
        filtered_sections = normal_plugin._help_sections(FakeEvent("x"))
        self.assertEqual(len(filtered_sections), 2)
        self.assertEqual(filtered_sections[0]["items"][0]["command"], "/fx 日汇")

        for role, sender_id, admin in (
            ("native", NATIVE_ADMIN_ID, True),
            ("whitelist", ADMIN_WHITELIST_ID, False),
        ):
            with self.subTest(role=role):
                admin_config = {
                    **filtered_config,
                    "basic": {"plugin_admin_ids": [ADMIN_WHITELIST_ID]},
                }
                admin_plugin, _, _ = self.build_plugin(
                    admin_config, text_mode=False
                )
                admin_reply = await self.run_command(
                    admin_plugin,
                    "fx help",
                    sender_id=sender_id,
                    admin=admin,
                )
                self.assertEqual(admin_reply, plugin_main.HELP_TEXT)
                admin_sections = admin_plugin._help_sections(
                    FakeEvent("x", sender_id=sender_id, admin=admin)
                )
                self.assertEqual(len(admin_sections), 3)

    async def test_help_output_modes_and_tail_text(self) -> None:
        both_plugin, _, _ = self.build_plugin(
            {"data_and_display": {"help_output_mode": "文字 + 图片"}},
            text_mode=False,
        )
        both_result = await self.run_command_result(both_plugin, "/fx help")
        self.assertEqual(both_result.kind, "chain")
        self.assertIsInstance(both_result.chain[0], Comp.Plain)
        self.assertIsInstance(both_result.chain[1], Comp.Image)
        self.assertIn("实时牌价查询", both_result.chain[0].text)
        self.assertTrue(Path(both_result.chain[1].path).is_file())

        text_plugin, _, _ = self.build_plugin(
            {"data_and_display": {"help_output_mode": "仅文字"}},
            text_mode=False,
        )
        text_result = await self.run_command_result(text_plugin, "/fx help")
        self.assertEqual(text_result.kind, "plain")
        self.assertIn("实时牌价查询", text_result.get_plain_text())

        image_plugin, _, _ = self.build_plugin(text_mode=False)
        fallback_event = FakeEvent("/fx help")
        with patch.object(
            image_plugin._renderer,
            "render_help_card",
            side_effect=ChartRenderError("no font"),
        ):
            fallback_result = await image_plugin.fx(fallback_event)
        self.assertEqual(fallback_result.kind, "plain")
        self.assertIn("实时牌价查询", fallback_result.get_plain_text())

    async def test_help_custom_wake_prefix(self) -> None:
        context = FakeContext(["", "+", "!"])
        plugin, _, _ = self.build_plugin(text_mode=False, context=context)
        event = FakeEvent("fx help", unified_msg_origin="test:custom")
        self.assertEqual(plugin._wake_prefix(event), "+")
        sections = plugin._help_sections(event)
        self.assertEqual(len(sections), 3)
        commands = [
            item["command"]
            for section in sections
            for item in section["items"]
        ]
        self.assertEqual(len(commands), 10)
        for command in commands:
            self.assertTrue(command.startswith("+fx"), command)
        self.assertFalse(any(command.startswith("/fx") for command in commands))

        reply = await self.run_command(plugin, "fx help 文字")
        self.assertIn("+fx", reply)
        self.assertIn("+fx 日汇 1w", reply)
        self.assertIn("+fx 100 usd -> jpy", reply)
        self.assertNotIn("/fx", reply)
        self.assertNotIn("常用简称", reply)
        self.assertNotIn("日汇=", reply)

        plugin_str_prefix, _, _ = self.build_plugin(
            text_mode=True, context=FakeContext("+")
        )
        self.assertEqual(
            plugin_str_prefix._wake_prefix(FakeEvent("x")), "+"
        )
        plugin_default, _, _ = self.build_plugin(text_mode=True)
        self.assertEqual(plugin_default._wake_prefix(FakeEvent("x")), "/")

    async def test_tail_text_marker_forces_plain_text(self) -> None:
        plugin, _, _ = self._history_plugin(text_mode=False)
        cases = [
            ("/fx 文字", "常用币种速览"),
            ("/fx 日汇 文字", "中国银行外汇牌价 · 日元 (JPY)"),
            ("/fx 日汇 TEXT", "中国银行外汇牌价 · 日元 (JPY)"),
            ("/fx 日汇 1w 文字", "中国银行历史牌价 · 日元 (JPY) · 近 1 周"),
            ("/fx 1万 日汇 文字", "415.03 人民币 (CNY)"),
            ("/fx help 文字", "中国银行外汇牌价查询 · 使用说明"),
        ]
        for command, needle in cases:
            with self.subTest(command=command):
                result = await self.run_command_result(plugin, command)
                self.assertEqual(result.kind, "plain")
                self.assertIn(needle, result.get_plain_text())
        help_plain = await self.run_command(plugin, "/fx help 文字")
        self.assertNotIn("常用简称", help_plain)
        self.assertNotIn("日汇=", help_plain)
        self.assertEqual(plugin._spot_output_mode(), "仅图片")
        self.assertEqual(plugin._history_output_mode(), "仅图片")
        self.assertEqual(plugin._convert_output_mode(), "仅图片")
        self.assertEqual(plugin._help_output_mode(), "仅图片")

    async def test_amount_units_and_history_disambiguation(self) -> None:
        unit_cases = {
            "1万": Decimal("10000"),
            "5万": Decimal("50000"),
            "2.5k": Decimal("2500"),
            "3千": Decimal("3000"),
            "1.5w": Decimal("15000"),
            "1.0w": Decimal("10000"),
            "0.5w": Decimal("5000"),
            "2W": Decimal("20000"),
            "100": Decimal("100"),
            "10,000": Decimal("10000"),
        }
        for token, expected in unit_cases.items():
            with self.subTest(token=token):
                self.assertEqual(plugin_main.parse_amount_token(token), expected)
        self.assertIsNone(plugin_main.parse_amount_token("abc"))

        plugin, _, _ = self._history_plugin(text_mode=True)
        conversion_cases = [
            ("/fx 1万 日汇", ("结汇可得", "415.03 人民币 (CNY)")),
            ("/fx 5万 日汇", ("2,075.15 人民币 (CNY)",)),
            ("/fx 2.5k 日汇", ("103.76 人民币 (CNY)",)),
            ("/fx 3千 日汇", ("124.51 人民币 (CNY)",)),
            ("/fx 1.5w 日汇", ("622.55 人民币 (CNY)",)),
            ("/fx 1w 人民币 日汇", ("人民币 (CNY) → 日元 (JPY)", "购汇可得")),
            ("/fx 2w usd jpy", ("美元 (USD) → 日元 (JPY)",)),
            ("/fx 1w 人民币", ("无需换算",)),
            ("/fx 日汇 1.0w", ("结汇可得",)),
            ("/fx 日汇 999w", ("结汇可得",)),
        ]
        for command, needles in conversion_cases:
            with self.subTest(conversion=command):
                reply = await self.run_command(plugin, command)
                self.assertNotIn("中国银行历史牌价", reply)
                for needle in needles:
                    self.assertIn(needle, reply)

        history_cases = [
            ("/fx 日汇 1w", "近 1 周"),
            ("/fx 日汇 4w", "近 4 周"),
            ("/fx 1w 日汇", "近 1 周"),
        ]
        for command, period in history_cases:
            with self.subTest(history=command):
                reply = await self.run_command(plugin, command)
                self.assertIn("中国银行历史牌价 · 日元 (JPY)", reply)
                self.assertIn(period, reply)
                self.assertNotIn("结汇可得", reply)

    async def test_conversion_output_modes_and_theme(self) -> None:
        default_plugin, _, _ = self.build_plugin(text_mode=False)
        self.assertEqual(default_plugin._card_theme(), "dark")
        image_result = await self.run_command_result(
            default_plugin, "/fx 10000 日汇"
        )
        self.assertEqual(image_result.kind, "image")
        with Image.open(image_result.image_path) as image:
            self.assertEqual(image.size[0], 560)

        text_plugin, _, _ = self.build_plugin(
            {"data_and_display": {"convert_output_mode": "仅文字"}},
            text_mode=False,
        )
        text_result = await self.run_command_result(
            text_plugin, "/fx 10000 日汇"
        )
        self.assertEqual(text_result.kind, "plain")
        self.assertIn("415.03 人民币 (CNY)", text_result.get_plain_text())

        both_plugin, _, _ = self.build_plugin(
            {"data_and_display": {"convert_output_mode": "文字 + 图片"}},
            text_mode=False,
        )
        both_result = await self.run_command_result(
            both_plugin, "/fx 10000 日汇"
        )
        self.assertEqual(both_result.kind, "chain")
        self.assertIsInstance(both_result.chain[0], Comp.Plain)
        self.assertIsInstance(both_result.chain[1], Comp.Image)
        self.assertIn("415.03 人民币 (CNY)", both_result.chain[0].text)
        self.assertTrue(Path(both_result.chain[1].path).is_file())

        fallback_plugin, _, _ = self.build_plugin(text_mode=False)
        with patch.object(
            fallback_plugin._renderer,
            "render_conversion_card",
            side_effect=ChartRenderError("no font"),
        ):
            fallback = await self.run_command_result(
                fallback_plugin, "/fx 10000 日汇"
            )
        self.assertEqual(fallback.kind, "plain")
        self.assertIn("415.03 人民币 (CNY)", fallback.get_plain_text())

        light_plugin, _, _ = self.build_plugin(
            {"data_and_display": {"card_theme": "浅色简约"}},
            text_mode=False,
        )
        self.assertEqual(light_plugin._card_theme(), "light")
        light_result = await self.run_command_result(light_plugin, "/fx 日汇")
        self.assertEqual(light_result.kind, "image")
        self.assertNotEqual(
            Path(image_result.image_path).read_bytes(),
            Path(light_result.image_path).read_bytes(),
        )

    async def test_render_uses_asyncio_to_thread(self) -> None:
        plugin, _, _ = self._history_plugin(text_mode=False)
        calls: list[Any] = []

        async def fake_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append(func)
            return func(*args, **kwargs)

        with patch.object(plugin_main.asyncio, "to_thread", new=fake_to_thread):
            for index, command in enumerate(
                ("/fx 日汇", "/fx 日汇 1w", "/fx 10000 日汇", "/fx help"),
                start=1,
            ):
                with self.subTest(command=command):
                    result = await self.run_command_result(plugin, command)
                    self.assertEqual(result.kind, "image")
                    self.assertEqual(len(calls), index)
            text_result = await self.run_command_result(plugin, "/fx 日汇 文字")
            self.assertEqual(text_result.kind, "plain")
            self.assertEqual(len(calls), 4)


# ---------------------------------------------------------------------------
# 发布前静态检查
# ---------------------------------------------------------------------------


def _iter_repo_files() -> list[Path]:
    files: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(
            part in {"__pycache__", ".git", ".pytest_cache", ".venv", "venv"}
            for part in path.parts
        ):
            continue
        files.append(path)
    return files


def _iter_python_files() -> list[Path]:
    return [path for path in _iter_repo_files() if path.suffix == ".py"]


_TEXT_SUFFIXES = {
    ".py",
    ".md",
    ".json",
    ".yaml",
    ".yml",
    ".txt",
    ".toml",
    ".cfg",
    ".ini",
    ".sh",
    ".ps1",
}
_TEXT_NAMES = {"LICENSE", ".gitignore"}


def _iter_text_files() -> list[Path]:
    return [
        path
        for path in _iter_repo_files()
        if path.suffix.lower() in _TEXT_SUFFIXES or path.name in _TEXT_NAMES
    ]


def _parse_simple_yaml(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    current_key: str | None = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            match = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
            if match:
                current_key = match.group(1)
                result[current_key] = match.group(2).strip()
        elif current_key is not None:
            result[current_key] = (
                result[current_key] + "\n" + line.strip()
            ).strip()
    return result


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


class StaticReleaseChecksTest(unittest.TestCase):
    def test_no_builtin_log_module_in_any_python_file(self) -> None:
        banned = "log" + "ging"
        python_files = _iter_python_files()
        self.assertGreaterEqual(len(python_files), 3)
        for path in python_files:
            source = path.read_text(encoding="utf-8")
            with self.subTest(file=str(path.relative_to(ROOT))):
                self.assertNotIn(banned, source)
            try:
                tree = ast.parse(source, filename=str(path))
            except SyntaxError as exc:
                self.fail(f"{path} 语法错误：{exc}")
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name == banned
                            or alias.name.startswith(banned + "."),
                            f"{path} 导入了被禁止的内置日志模块",
                        )
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    self.assertFalse(
                        module == banned or module.startswith(banned + "."),
                        f"{path} 从被禁止的内置日志模块导入",
                    )
                elif isinstance(node, ast.Name):
                    self.assertNotEqual(node.id, banned)
                elif isinstance(node, ast.Attribute):
                    self.assertNotEqual(node.attr, banned)
                elif isinstance(node, ast.Call):
                    if (
                        isinstance(node.func, ast.Name)
                        and node.func.id == "getattr"
                        and len(node.args) >= 2
                        and isinstance(node.args[0], ast.Name)
                        and node.args[0].id == "self"
                        and isinstance(node.args[1], ast.Constant)
                        and node.args[1].value == "logger"
                    ):
                        self.fail(f"{path} 不应通过 getattr 访问 self 上的 logger")

        for name in (
            "main.py",
            "boc_client.py",
            "history_client.py",
            "chart_renderer.py",
        ):
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            imported = False
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "astrbot.api"
                    and any(alias.name == "logger" for alias in node.names)
                ):
                    imported = True
            self.assertTrue(imported, f"{name} 必须使用 astrbot.api.logger")

    def test_metadata_fields_and_version(self) -> None:
        text = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
        meta = _parse_simple_yaml(text)
        for field in (
            "name",
            "display_name",
            "short_desc",
            "desc",
            "version",
            "author",
            "repo",
            "astrbot_version",
        ):
            self.assertIn(field, meta, f"metadata.yaml 缺少字段 {field}")
            self.assertTrue(meta[field].strip(), f"metadata.yaml 字段 {field} 为空")

        self.assertEqual(meta["name"], "astrbot_plugin_boc_fx")
        self.assertEqual(meta["display_name"], "中国银行外汇牌价查询")
        self.assertIn("外汇牌价", meta["short_desc"])
        self.assertIn("/fx", meta["short_desc"])
        self.assertIn("LLM 工具", meta["short_desc"])
        self.assertIn("历史", meta["short_desc"])
        self.assertEqual(meta["version"], "0.6.9")
        self.assertEqual(meta["author"], "Hikasa-aoyao")
        self.assertEqual(
            meta["repo"], "https://github.com/Hikasa-aoyao/astrbot_plugin_boc_fx"
        )
        version_req = meta["astrbot_version"].strip().strip("\"'")
        self.assertIn(">=4.24.0", version_req)
        self.assertIn("<5", version_req)

        desc = meta["desc"]
        for keyword in (
            "中国银行",
            "45",
            "历史",
            "/fx",
            "query_boc_fx",
            "仅供参考",
        ):
            self.assertIn(keyword, desc)
        self.assertLessEqual(len(desc), 200)

    def test_conf_schema_has_four_drawer_groups_and_twenty_four_leaves(self) -> None:
        schema_text = (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        self.assertNotIn("allow_llm_tool", schema_text)
        self.assertNotIn("普通用户可用：", schema_text)
        self.assertNotIn("普通用户可用", schema_text)
        schema = json.loads(schema_text)
        expected_groups = {
            "basic": {
                "description": "基础与权限",
                "hint": (
                    "插件总开关与插件管理员范围；"
                    "AstrBot 原生管理员默认自动拥有本插件管理员权限。"
                ),
                "items": {
                    "enabled": ("bool", True, "启用插件总开关"),
                    "admin_only": ("bool", False, "仅插件管理员可触发"),
                    "plugin_admin_ids": ("list", [], "额外插件管理员 ID 列表"),
                },
            },
            "command_switches": {
                "description": "指令开关",
                "hint": (
                    "控制 /fx 各类用法是否开放；"
                    "插件管理员（AstrBot 原生管理员及额外插件管理员）"
                    "不受以下开关影响。"
                ),
                "items": {
                    "overview": ("bool", True, "/fx（常用币种速览）"),
                    "single": ("bool", True, "/fx <单币种>（如 /fx 日汇）"),
                    "multi": ("bool", True, "/fx <多币种>（如 /fx 日汇 美汇）"),
                    "convert": (
                        "bool",
                        True,
                        "/fx 金额换算（如 /fx 10000 日汇）",
                    ),
                    "list": ("bool", True, "/fx list（币种列表）"),
                    "help": ("bool", True, "/fx help（使用说明）"),
                    "history": ("bool", True, "/fx 历史与走势（如 /fx 日汇 1w）"),
                },
            },
            "data_and_display": {
                "description": "数据与展示",
                "hint": "控制可查询的币种范围与牌价展示口径。",
                "items": {
                    "currency_scope": ("string", "全部 45 币种", "可查询币种范围"),
                    "default_currencies": (
                        "list",
                        list(DEFAULT_CURRENCIES),
                        "默认常用币种列表",
                    ),
                    "include_cash_and_middle": (
                        "bool",
                        False,
                        "同时展示现钞价与中行折算价",
                    ),
                    "fallback_to_cash_when_no_spot": (
                        "bool",
                        True,
                        "无现汇牌价时附注现钞参考",
                    ),
                    "spot_output_mode": ("string", "仅图片", "实时牌价输出形式"),
                    "history_output_mode": ("string", "仅图片", "历史牌价输出形式"),
                    "history_max_text_rows": ("int", 30, "历史纯文字最大行数"),
                    "card_theme": ("string", "深色金融", "卡片主题配色"),
                    "convert_output_mode": ("string", "仅图片", "金额换算输出形式"),
                    "help_output_mode": ("string", "仅图片", "帮助说明输出形式"),
                },
            },
            "network_and_cache": {
                "description": "网络与缓存",
                "hint": (
                    "控制中行官网请求超时与内存缓存时长；"
                    "实时抓取失败时自动回退最近一次成功缓存。"
                ),
                "items": {
                    "cache_ttl_seconds": ("int", 60, "内存缓存时长（秒）"),
                    "request_timeout_seconds": (
                        "int",
                        10,
                        "请求中行官网超时（秒）",
                    ),
                    "history_max_days": ("int", 730, "历史查询最大跨度（天）"),
                    "enable_history_cache": ("bool", True, "启用历史牌价本地缓存"),
                },
            },
        }
        self.assertEqual(list(schema.keys()), list(expected_groups.keys()))
        leaf_count = 0
        for group, group_spec in expected_groups.items():
            with self.subTest(group=group):
                node = schema[group]
                self.assertEqual(node.get("description"), group_spec["description"])
                self.assertEqual(node.get("type"), "object")
                self.assertEqual(node.get("hint"), group_spec["hint"])
                self.assertNotIn("default", node)
                self.assertEqual(
                    list(node.get("items", {}).keys()),
                    list(group_spec["items"].keys()),
                )
                for key, (
                    expected_type,
                    expected_default,
                    expected_description,
                ) in group_spec["items"].items():
                    leaf = node["items"][key]
                    leaf_count += 1
                    with self.subTest(group=group, leaf=key):
                        self.assertEqual(leaf.get("type"), expected_type)
                        self.assertEqual(leaf.get("default"), expected_default)
                        self.assertEqual(
                            leaf.get("description"), expected_description
                        )
                        self.assertIsInstance(leaf.get("hint"), str)
                        self.assertGreaterEqual(len(leaf["hint"]), 10)
        self.assertEqual(leaf_count, 24)

        expected_switch_hints = {
            "overview": "无参数触发 /fx 查看常用币种速览。",
            "single": "查询单个币种牌价，如 /fx 日汇、/fx usd。",
            "multi": "一次查询多个币种的牌价速览。",
            "convert": "外币兑人民币、人民币购汇及外币交叉换算。",
            "list": "查看当前可查询的币种列表。",
            "help": "查看指令说明；非管理员仅展示当前开启的指令用法。",
            "history": (
                "查询历史日期或时间跨度牌价，如 /fx 日汇 1w、/fx 日汇 1m、"
                "/fx 日汇 2026-12-01。"
            ),
        }
        for key, hint in expected_switch_hints.items():
            with self.subTest(switch_hint=key):
                self.assertEqual(
                    schema["command_switches"]["items"][key]["hint"], hint
                )
                self.assertNotIn(
                    "普通用户可用",
                    schema["command_switches"]["items"][key]["description"],
                )

        expected_new_hints = {
            "spot_output_mode": (
                "作用于 /fx、/fx 日汇、/fx 日汇 美汇以及 query_boc_fx 对话工具；"
                "默认本地生成竖版金融牌价卡，缺中文字体时自动降级为纯文字。"
            ),
            "history_output_mode": (
                "作用于 /fx 日汇 1w / 1m / 1y 等区间查询与 query_boc_fx 对话工具；"
                "单日查询固定输出简洁文字，跨日区间默认生成本地双折线走势图。"
            ),
            "history_max_text_rows": (
                "「仅文字」模式下超过该行数时自动按周/按月粒度对齐；"
                "「自动（超行数出图）」模式下不超过该行数发文字列表、超过自动发折线图。"
            ),
            "card_theme": (
                "控制本地生成的所有牌价卡、换算卡、帮助卡与走势图的配色主题。"
            ),
            "convert_output_mode": (
                "作用于 /fx 金额换算与 query_boc_fx 换算；"
                "单次在指令末尾加「文字」可临时输出纯文本。"
            ),
            "help_output_mode": (
                "作用于 /fx help；发送 /fx help 文字可临时查看纯文字版。"
            ),
        }
        for key, hint in expected_new_hints.items():
            with self.subTest(new_hint=key):
                self.assertEqual(
                    schema["data_and_display"]["items"][key]["hint"], hint
                )
        self.assertEqual(
            schema["data_and_display"]["items"]["spot_output_mode"].get("options"),
            ["仅图片", "仅文字", "文字 + 图片"],
        )
        self.assertEqual(
            schema["data_and_display"]["items"]["history_output_mode"].get("options"),
            ["仅图片", "仅文字", "自动（超行数出图）", "文字 + 图片"],
        )
        self.assertEqual(
            schema["data_and_display"]["items"]["card_theme"].get("options"),
            ["深色金融", "浅色简约"],
        )
        self.assertEqual(
            schema["data_and_display"]["items"]["convert_output_mode"].get("options"),
            ["仅图片", "仅文字", "文字 + 图片"],
        )
        self.assertEqual(
            schema["data_and_display"]["items"]["help_output_mode"].get("options"),
            ["仅图片", "仅文字", "文字 + 图片"],
        )
        self.assertEqual(
            schema["network_and_cache"]["items"]["history_max_days"]["hint"],
            "限制单次历史查询的最大天数（默认 730 天即 2 年，范围 7–3650），"
            "防止超长跨度翻页过慢。",
        )
        self.assertEqual(
            schema["network_and_cache"]["items"]["enable_history_cache"]["hint"],
            "开启后将已查询过的过去日期牌价缓存在插件数据目录，二次查询免重复请求；"
            "仅按需写入，无后台任务。",
        )
        self.assertEqual(
            schema["data_and_display"]["items"]["currency_scope"].get("options"),
            ["全部 45 币种", "仅常用币种列表"],
        )
        self.assertEqual(
            schema["basic"]["items"]["plugin_admin_ids"]["default"], []
        )
        self.assertEqual(
            schema["basic"]["items"]["plugin_admin_ids"]["items"],
            {"type": "string"},
        )
        self.assertEqual(
            schema["data_and_display"]["items"]["default_currencies"]["default"],
            list(DEFAULT_CURRENCIES),
        )
        self.assertEqual(
            schema["data_and_display"]["items"]["default_currencies"]["items"],
            {"type": "string"},
        )
        self.assertIn("AstrBot", schema["basic"]["items"]["plugin_admin_ids"]["hint"])
        self.assertIn(
            "现钞参考",
            schema["data_and_display"]["items"]["fallback_to_cash_when_no_spot"][
                "hint"
            ],
        )

    def test_main_and_schema_remove_legacy_ui_prefix_and_llm_switch(self) -> None:
        files = {
            "main.py": (ROOT / "main.py").read_text(encoding="utf-8"),
            "_conf_schema.json": (ROOT / "_conf_schema.json").read_text(
                encoding="utf-8"
            ),
        }
        for name, text in files.items():
            with self.subTest(file=name):
                self.assertNotIn("allow_llm_tool", text)
                self.assertNotIn("普通用户可用：", text)
                self.assertNotIn("普通用户可用", text)
        self.assertIn("指令开关", files["main.py"])

    def test_readme_thanks_and_version(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("0.6.9", readme)
        self.assertIn("0.6.0", readme)
        self.assertIn("配置说明（24 项）", readme)
        self.assertIn("已直接发送到当前会话", readme)
        self.assertIn("examples/convert_jpy.png", readme)
        self.assertIn("examples/help_card.png", readme)
        for keyword in (
            "致谢",
            "Pillow",
            "MIT-CMU",
            "iownmmiku/astrbot_plugin_closure_garrison",
            "独立原创",
            "中国银行",
            "新浪财经",
            "AstrBot",
            "FX战士久留美",
            "福贺久留美",
            "非商业",
            "数据来源：中国银行历史牌价（新浪财经归档），仅供参考",
        ):
            with self.subTest(keyword=keyword):
                self.assertIn(keyword, readme)
        self.assertNotIn("allow_llm_tool", readme)
        self.assertNotIn("普通用户可用", readme)

    def test_requirements_and_gitignore(self) -> None:
        requirements = [
            line.strip()
            for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(
            requirements, ["httpx>=0.24.0", "Pillow>=10.0.0"]
        )

        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in (
            "__pycache__/",
            "*.py[cod]",
            "data/",
            "*_config.json",
            ".env",
            "*.bak*",
            ".venv/",
            "venv/",
        ):
            self.assertIn(pattern, gitignore)

        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)
        self.assertIn("Copyright (c) 2026 Hikasa-aoyao", license_text)

    def test_desensitized_repository(self) -> None:
        fragments = [
            "Program" + " Files",
            "DSH-" + "AstrBot",
            "DSH-" + "workspace",
            "Ast" + "Bot",
            "Ten" + "cent",
            "C" + ":" + chr(92),
            "C" + ":/" + "Users",
            "/" + "Users/",
            "/" + "home/",
        ]
        for path in _iter_text_files():
            text = path.read_text(encoding="utf-8", errors="ignore").lower()
            for fragment in fragments:
                with self.subTest(file=str(path.relative_to(ROOT)), fragment=fragment):
                    self.assertNotIn(fragment.lower(), text)

        for name in ("metadata.yaml", "_conf_schema.json"):
            text = (ROOT / name).read_text(encoding="utf-8")
            long_numbers = re.findall(r"\b\d{5,}\b", text)
            unexpected = [number for number in long_numbers if number != "10000"]
            self.assertEqual(
                unexpected,
                [],
                f"{name} 中疑似包含私人账号/群号等长数字",
            )

        schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            schema["basic"]["items"]["plugin_admin_ids"]["default"], []
        )

    def test_main_registers_single_public_command_and_single_tool(self) -> None:
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("PermissionType", source)
        production_sources = {
            "main.py": source,
            "boc_client.py": (ROOT / "boc_client.py").read_text(encoding="utf-8"),
            "history_client.py": (ROOT / "history_client.py").read_text(
                encoding="utf-8"
            ),
            "chart_renderer.py": (ROOT / "chart_renderer.py").read_text(
                encoding="utf-8"
            ),
        }
        for name, text in production_sources.items():
            with self.subTest(file=name):
                self.assertNotIn("create_task", text)
                self.assertNotIn("system_prompt", text)
                self.assertNotIn("mkdtemp", text)
        self.assertNotIn("PermissionType", production_sources["history_client.py"])
        self.assertNotIn("PermissionType", production_sources["chart_renderer.py"])

        tree = ast.parse(source)
        commands: list[tuple[str, bool]] = []
        tools: list[str] = []
        llm_request_hooks = 0
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                name = _call_name(decorator)
                if name == "command":
                    arg = decorator.args[0].value if decorator.args else None
                    uses_permission = any(
                        _call_name(item) == "permission_type"
                        for item in node.decorator_list
                        if isinstance(item, ast.Call)
                    )
                    commands.append((arg, uses_permission))
                elif name == "llm_tool":
                    tool_name = ""
                    for kw in decorator.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                            tool_name = str(kw.value.value)
                    tools.append(tool_name)
                elif name == "on_llm_request":
                    llm_request_hooks += 1

        self.assertEqual(commands, [("fx", False)])
        self.assertEqual(tools, ["query_boc_fx"])
        self.assertEqual(llm_request_hooks, 1)
        self.assertIn('name="query_boc_fx"', source)
        self.assertIn('req.func_tool.remove_tool', source)


if __name__ == "__main__":
    unittest.main()
