"""astrbot_plugin_boc_fx 单元测试与发布前静态检查。

运行方式（在任意目录均可，推荐使用 AstrBot 的 Python 解释器）：
    python -m unittest discover -s tests -p "test_*.py" -v
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import re
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import boc_client  # noqa: E402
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
    def __init__(self, text: str) -> None:
        self.text = text

    def get_plain_text(self) -> str:
        return self.text


class FakeEvent:
    def __init__(
        self,
        message: str = "",
        sender_id: str = "user-a",
        admin: bool = False,
    ) -> None:
        self.message_str = message
        self.sender_id = sender_id
        self.admin = admin
        self.results: list[FakeResult] = []

    def is_admin(self) -> bool:
        return self.admin

    def get_sender_id(self) -> str:
        return self.sender_id

    def get_message_str(self) -> str:
        return self.message_str

    def plain_result(self, text: str) -> FakeResult:
        result = FakeResult(text)
        self.results.append(result)
        return result


class FakeFuncTool:
    def __init__(self) -> None:
        self.removed: list[str] = []

    def remove_tool(self, name: str) -> None:
        self.removed.append(name)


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
    def build_plugin(self, config: dict[str, Any] | None = None):
        source = FakeSource()
        clock = FakeClock()
        plugin = plugin_main.Main(context=None, config=config or {})
        plugin._client = BocFxClient(
            fetcher=source,
            clock=clock,
            timeout=1,
            cache_ttl=60,
        )
        return plugin, source, clock

    async def run_command(
        self,
        plugin,
        text: str,
        *,
        sender_id: str = "user-a",
        admin: bool = False,
    ) -> str:
        event = FakeEvent(text, sender_id=sender_id, admin=admin)
        result = await plugin.fx(event)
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
                self.assertIn("日汇=日元", reply)
                self.assertIn("美汇=美元", reply)
                self.assertIn("/fx 500 人民币 日汇", reply)
                self.assertIn("历史牌价与走势分析", reply)
                self.assertNotIn("折合单价", reply)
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

SWITCH_COMMAND_CASES = {
    "allow_cmd_overview": ["/fx", "fx", "/fx   "],
    "allow_cmd_single": ["/fx 日汇", "fx 日元", "fx USD"],
    "allow_cmd_multi": ["/fx 日汇 美汇", "fx 美元 欧元"],
    "allow_cmd_convert": [
        "/fx 10000 日汇",
        "/fx 500 人民币 日汇",
        "/fx 100 usd jpy",
        "fx 日汇 10000",
    ],
    "allow_cmd_list": ["/fx list", "/fx 列表", "fx ls"],
    "allow_cmd_help": [
        "/fx help",
        "/fx 帮助",
        "fx -h",
        "fx --help",
        "fx ?",
    ],
}

SWITCH_OTHER_COMMANDS = {
    "allow_cmd_overview": [
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx list", "共 45 种"),
        ("fx help", "/fx 10000 日汇"),
    ],
    "allow_cmd_single": [
        ("fx", "常用币种速览"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx list", "共 45 种"),
        ("fx help", "/fx 10000 日汇"),
    ],
    "allow_cmd_multi": [
        ("fx", "常用币种速览"),
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx list", "共 45 种"),
        ("fx help", "/fx 10000 日汇"),
    ],
    "allow_cmd_convert": [
        ("fx", "常用币种速览"),
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx list", "共 45 种"),
        ("fx help", "/fx 日汇"),
    ],
    "allow_cmd_list": [
        ("fx", "常用币种速览"),
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx help", "/fx 10000 日汇"),
    ],
    "allow_cmd_help": [
        ("fx", "常用币种速览"),
        ("fx 日汇", "中国银行外汇牌价 · 日元 (JPY)"),
        ("fx 日汇 美汇", "多币种速览"),
        ("fx 10000 日汇", "415.03 人民币 (CNY)"),
        ("fx list", "共 45 种"),
    ],
}

SWITCH_ADMIN_CASES = {
    "allow_cmd_overview": ("/fx", "常用币种速览", 1),
    "allow_cmd_single": ("/fx 日汇", "中国银行外汇牌价 · 日元 (JPY)", 1),
    "allow_cmd_multi": ("/fx 日汇 美汇", "多币种速览", 1),
    "allow_cmd_convert": ("/fx 10000 日汇", "415.03 人民币 (CNY)", 1),
    "allow_cmd_list": ("/fx list", "共 45 种", 0),
    "allow_cmd_help": ("/fx help", None, 0),
}


class PluginFineGrainedSwitchTest(PluginTestBase):
    async def test_each_switch_blocks_normal_user_without_network(self) -> None:
        for key, texts in SWITCH_COMMAND_CASES.items():
            for text in texts:
                with self.subTest(switch=key, text=text):
                    plugin, source, _ = self.build_plugin({key: False})
                    reply = await self.run_command(plugin, text)
                    self.assertIn("权限不足", reply)
                    self.assertIn("普通用户", reply)
                    self.assertIn("仅插件管理员可用", reply)
                    self.assertEqual(source.calls, 0)
                    if key == "allow_cmd_help":
                        self.assertNotIn("发送 /fx help", reply)
                    else:
                        self.assertIn("发送 /fx help 查看当前可用的用法。", reply)

    async def test_each_switch_keeps_other_commands_working(self) -> None:
        for key, cases in SWITCH_OTHER_COMMANDS.items():
            for text, needle in cases:
                with self.subTest(switch=key, text=text):
                    plugin, _, _ = self.build_plugin({key: False})
                    reply = await self.run_command(plugin, text)
                    self.assertNotIn("权限不足", reply)
                    self.assertIn(needle, reply)
                    if key == "allow_cmd_help" and text == "fx list":
                        self.assertNotIn("/fx help", reply)

    async def test_admin_roles_bypass_all_switches(self) -> None:
        roles = [
            ("native", NATIVE_ADMIN_ID, True),
            ("whitelist", ADMIN_WHITELIST_ID, False),
        ]
        for key, (text, needle, expected_calls) in SWITCH_ADMIN_CASES.items():
            for role, sender_id, admin in roles:
                with self.subTest(switch=key, role=role):
                    plugin, source, _ = self.build_plugin(
                        {key: False, "plugin_admin_ids": [ADMIN_WHITELIST_ID]}
                    )
                    reply = await self.run_command(
                        plugin, text, sender_id=sender_id, admin=admin
                    )
                    self.assertNotIn("权限不足", reply)
                    if needle is None:
                        self.assertEqual(reply, plugin_main.HELP_TEXT)
                    else:
                        self.assertIn(needle, reply)
                    self.assertEqual(source.calls, expected_calls)

    async def test_allow_cmd_help_false_removes_help_guidance(self) -> None:
        plugin, source, _ = self.build_plugin(
            {"allow_cmd_single": False, "allow_cmd_help": False}
        )
        reply = await self.run_command(plugin, "fx 日汇")
        self.assertIn("权限不足", reply)
        self.assertIn("仅插件管理员可用", reply)
        self.assertNotIn("/fx help", reply)
        self.assertEqual(source.calls, 0)

        plugin, source, _ = self.build_plugin(
            {"allow_cmd_single": False, "allow_cmd_help": True}
        )
        reply = await self.run_command(plugin, "fx 日汇")
        self.assertIn("发送 /fx help 查看当前可用的用法。", reply)
        self.assertEqual(source.calls, 0)

        plugin, source, _ = self.build_plugin({"allow_cmd_help": False})
        invalid_currency = await self.run_command(plugin, "fx 10000")
        self.assertIn("请指定要换算的币种", invalid_currency)
        self.assertNotIn("/fx help", invalid_currency)
        invalid_token = await self.run_command(plugin, "fx to")
        self.assertIn("无法识别参数", invalid_token)
        self.assertNotIn("/fx help", invalid_token)
        self.assertEqual(source.calls, 0)

        plugin, source, _ = self.build_plugin({"allow_cmd_help": False})
        unknown = await self.run_command(plugin, "fx 火星币")
        self.assertIn("无法识别的币种：火星币", unknown)
        self.assertIn("/fx list", unknown)
        self.assertNotIn("/fx help", unknown)
        self.assertEqual(source.calls, 1)

        plugin, source, _ = self.build_plugin(
            {"allow_cmd_help": False, "allow_cmd_list": False}
        )
        unknown = await self.run_command(plugin, "fx 火星币")
        self.assertIn("无法识别的币种：火星币", unknown)
        self.assertNotIn("/fx list", unknown)
        self.assertNotIn("/fx help", unknown)
        self.assertEqual(source.calls, 1)

        plugin, source, _ = self.build_plugin(
            {"allow_cmd_help": False, "allow_cmd_list": False}
        )
        denied_list = await self.run_command(plugin, "fx list")
        self.assertIn("权限不足", denied_list)
        self.assertNotIn("/fx help", denied_list)
        self.assertEqual(source.calls, 0)

        plugin, source, _ = self.build_plugin(
            {
                "allow_cmd_help": False,
                "allow_cmd_list": False,
                "allow_cmd_convert": False,
            }
        )
        cny = await self.run_command(plugin, "fx 人民币")
        self.assertIn("人民币（CNY）无需查询中行外汇牌价", cny)
        self.assertNotIn("如需换算", cny)
        self.assertNotIn("/fx help", cny)
        self.assertEqual(source.calls, 1)

    async def test_dynamic_help_for_normal_users(self) -> None:
        single_only = {
            "allow_cmd_overview": False,
            "allow_cmd_single": True,
            "allow_cmd_multi": False,
            "allow_cmd_convert": False,
            "allow_cmd_list": False,
            "allow_cmd_help": True,
            "plugin_admin_ids": [ADMIN_WHITELIST_ID],
        }
        plugin, source, _ = self.build_plugin(single_only)
        reply = await self.run_command(plugin, "fx help")
        self.assertNotEqual(reply, plugin_main.HELP_TEXT)
        self.assertIn("使用说明（普通用户）", reply)
        self.assertIn("/fx 日汇", reply)
        self.assertIn("查看单个币种牌价", reply)
        self.assertIn("日汇=日元", reply)
        self.assertIn("历史牌价与走势分析", reply)
        self.assertNotIn("常用币种速览", reply)
        self.assertNotIn("多币种", reply)
        self.assertNotIn("金额换算", reply)
        self.assertNotIn("/fx list", reply)
        self.assertNotIn("/fx 10000 日汇", reply)
        self.assertNotIn("/fx 500 人民币 日汇", reply)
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
            "日汇=日元",
            "历史牌价与走势分析",
        ):
            self.assertIn(needle, all_on_reply)

        combinations = [
            (
                "overview",
                {
                    "allow_cmd_single": False,
                    "allow_cmd_multi": False,
                    "allow_cmd_convert": False,
                    "allow_cmd_list": False,
                },
                ["常用币种速览"],
                ["查看单个币种牌价", "多币种", "金额换算", "/fx list", "日汇=日元"],
            ),
            (
                "multi",
                {
                    "allow_cmd_overview": False,
                    "allow_cmd_single": False,
                    "allow_cmd_convert": False,
                    "allow_cmd_list": False,
                },
                ["/fx 日汇 美汇", "查看多个币种", "日汇=日元"],
                ["常用币种速览", "查看单个币种牌价", "金额换算", "/fx list"],
            ),
            (
                "convert",
                {
                    "allow_cmd_overview": False,
                    "allow_cmd_single": False,
                    "allow_cmd_multi": False,
                    "allow_cmd_list": False,
                },
                ["金额换算", "/fx 10000 日汇", "/fx 500 人民币 日汇", "日汇=日元"],
                ["常用币种速览", "多币种", "查看单个币种牌价", "/fx list"],
            ),
            (
                "list",
                {
                    "allow_cmd_overview": False,
                    "allow_cmd_single": False,
                    "allow_cmd_multi": False,
                    "allow_cmd_convert": False,
                },
                ["/fx list", "查看当前可查询的币种"],
                [
                    "常用币种速览",
                    "查看单个币种牌价",
                    "多币种",
                    "金额换算",
                    "日汇=日元",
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
        config = {
            "allow_cmd_overview": False,
            "allow_cmd_single": False,
            "allow_cmd_multi": False,
            "allow_cmd_convert": False,
            "allow_cmd_list": False,
            "allow_cmd_help": True,
            "plugin_admin_ids": [ADMIN_WHITELIST_ID],
        }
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

    async def test_allow_llm_tool_switch(self) -> None:
        config = {"allow_llm_tool": False, "plugin_admin_ids": [ADMIN_WHITELIST_ID]}
        plugin, source, _ = self.build_plugin(config)
        func_tool = FakeFuncTool()
        req = FakeProviderRequest(func_tool=func_tool, system_prompt="BASE")
        await plugin.on_llm_request_guard(FakeEvent("hi", sender_id="user-a"), req)
        self.assertEqual(func_tool.removed, ["query_boc_fx"])
        self.assertEqual(req.system_prompt, "BASE")

        denied = await plugin.query_boc_fx(
            FakeEvent("hi", sender_id="user-a"), currencies="日汇"
        )
        self.assertEqual(
            denied,
            "权限不足：当前未向普通用户开放外汇牌价查询工具，仅插件管理员可用。",
        )
        denied_default = await plugin.query_boc_fx(
            FakeEvent("hi", sender_id="user-a")
        )
        self.assertIn("权限不足", denied_default)
        self.assertIn("仅插件管理员可用", denied_default)
        self.assertEqual(source.calls, 0)

        for role, sender_id, admin in (
            ("native", NATIVE_ADMIN_ID, True),
            ("whitelist", ADMIN_WHITELIST_ID, False),
        ):
            with self.subTest(role=role):
                admin_plugin, admin_source, _ = self.build_plugin(config)
                func_tool_admin = FakeFuncTool()
                req_admin = FakeProviderRequest(func_tool=func_tool_admin)
                await admin_plugin.on_llm_request_guard(
                    FakeEvent("hi", sender_id=sender_id, admin=admin), req_admin
                )
                self.assertEqual(func_tool_admin.removed, [])
                allowed = await admin_plugin.query_boc_fx(
                    FakeEvent("hi", sender_id=sender_id, admin=admin),
                    currencies="日汇",
                )
                self.assertIn("中国银行外汇牌价 · 日元 (JPY)", allowed)
                self.assertEqual(admin_source.calls, 1)

    async def test_command_switches_do_not_block_llm_tool(self) -> None:
        config = {
            "allow_cmd_overview": False,
            "allow_cmd_single": False,
            "allow_cmd_multi": False,
            "allow_cmd_convert": False,
            "allow_cmd_list": False,
            "allow_cmd_help": False,
            "allow_llm_tool": True,
        }
        plugin, source, _ = self.build_plugin(config)
        func_tool = FakeFuncTool()
        req = FakeProviderRequest(func_tool=func_tool)
        await plugin.on_llm_request_guard(FakeEvent("hi"), req)
        self.assertEqual(func_tool.removed, [])
        allowed = await plugin.query_boc_fx(FakeEvent("hi"), currencies="日汇")
        self.assertIn("中国银行外汇牌价 · 日元 (JPY)", allowed)
        self.assertEqual(source.calls, 1)

    async def test_enabled_switch_blocks_plugin_admins(self) -> None:
        config = {"enabled": False, "plugin_admin_ids": [ADMIN_WHITELIST_ID]}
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

        for name in ("main.py", "boc_client.py"):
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
        self.assertEqual(meta["version"], "0.5.1")
        self.assertEqual(meta["author"], "Hikasa-aoyao")
        self.assertEqual(
            meta["repo"], "https://github.com/Hikasa-aoyao/astrbot_plugin_boc_fx"
        )
        version_req = meta["astrbot_version"].strip().strip("\"'")
        self.assertIn(">=4.24.0", version_req)
        self.assertIn("<5", version_req)

        desc = meta["desc"]
        for keyword in (
            "45",
            "/fx",
            "日汇",
            "美汇",
            "/fx list",
            "/fx help",
            "query_boc_fx",
            "插件管理员",
            "内存缓存",
            "0.5.1",
            "普通用户",
            "指令形态",
            "历史牌价",
            "走势分析",
        ):
            self.assertIn(keyword, desc)

    def test_conf_schema_has_exactly_sixteen_items(self) -> None:
        schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        expected_keys = [
            "enabled",
            "admin_only",
            "plugin_admin_ids",
            "allow_cmd_overview",
            "allow_cmd_single",
            "allow_cmd_multi",
            "allow_cmd_convert",
            "allow_cmd_list",
            "allow_cmd_help",
            "allow_llm_tool",
            "currency_scope",
            "default_currencies",
            "include_cash_and_middle",
            "fallback_to_cash_when_no_spot",
            "cache_ttl_seconds",
            "request_timeout_seconds",
        ]
        self.assertEqual(list(schema.keys()), expected_keys)
        self.assertEqual(len(schema), 16)

        expected_types = {
            "enabled": "bool",
            "admin_only": "bool",
            "plugin_admin_ids": "list",
            "allow_cmd_overview": "bool",
            "allow_cmd_single": "bool",
            "allow_cmd_multi": "bool",
            "allow_cmd_convert": "bool",
            "allow_cmd_list": "bool",
            "allow_cmd_help": "bool",
            "allow_llm_tool": "bool",
            "currency_scope": "string",
            "default_currencies": "list",
            "include_cash_and_middle": "bool",
            "fallback_to_cash_when_no_spot": "bool",
            "cache_ttl_seconds": "int",
            "request_timeout_seconds": "int",
        }
        expected_defaults = {
            "enabled": True,
            "admin_only": False,
            "plugin_admin_ids": [],
            "allow_cmd_overview": True,
            "allow_cmd_single": True,
            "allow_cmd_multi": True,
            "allow_cmd_convert": True,
            "allow_cmd_list": True,
            "allow_cmd_help": True,
            "allow_llm_tool": True,
            "currency_scope": "全部 45 币种",
            "default_currencies": [
                "JPY",
                "USD",
                "EUR",
                "HKD",
                "GBP",
                "AUD",
                "CAD",
                "SGD",
                "CHF",
                "KRW",
            ],
            "include_cash_and_middle": False,
            "fallback_to_cash_when_no_spot": True,
            "cache_ttl_seconds": 60,
            "request_timeout_seconds": 10,
        }
        for key, item in schema.items():
            with self.subTest(key=key):
                self.assertIsInstance(item.get("description"), str)
                self.assertGreaterEqual(len(item["description"]), 4)
                self.assertIsInstance(item.get("hint"), str)
                self.assertGreaterEqual(len(item["hint"]), 15)
                self.assertEqual(item.get("type"), expected_types[key])
                self.assertEqual(item.get("default"), expected_defaults[key])

        expected_switch_descriptions = {
            "allow_cmd_overview": "普通用户可用：/fx（常用币种速览）",
            "allow_cmd_single": "普通用户可用：/fx <单币种>（如 /fx 日汇）",
            "allow_cmd_multi": "普通用户可用：/fx <多币种>（如 /fx 日汇 美汇）",
            "allow_cmd_convert": "普通用户可用：/fx 金额换算（如 /fx 10000 日汇）",
            "allow_cmd_list": "普通用户可用：/fx list（币种列表）",
            "allow_cmd_help": "普通用户可用：/fx help（使用说明）",
            "allow_llm_tool": "普通用户可用：LLM 对话工具（query_boc_fx）",
        }
        for key, description in expected_switch_descriptions.items():
            with self.subTest(description=key):
                self.assertEqual(schema[key]["description"], description)
                self.assertIn("普通用户", schema[key]["hint"])
                self.assertIn("插件管理员", schema[key]["hint"])

        self.assertIn("plugin_admin_ids", schema["allow_cmd_overview"]["hint"])
        self.assertIn("/fx 日汇", schema["allow_cmd_single"]["hint"])
        self.assertIn("/fx 日汇 美汇", schema["allow_cmd_multi"]["hint"])
        self.assertIn("外币交叉换算", schema["allow_cmd_convert"]["hint"])
        self.assertIn("/fx list", schema["allow_cmd_list"]["hint"])
        self.assertIn(
            "只展示其当前被允许使用的指令", schema["allow_cmd_help"]["hint"]
        )
        self.assertIn("query_boc_fx", schema["allow_llm_tool"]["hint"])
        self.assertIn("移除", schema["allow_llm_tool"]["hint"])

        self.assertEqual(
            schema["currency_scope"].get("options"),
            ["全部 45 币种", "仅常用币种列表"],
        )
        self.assertEqual(schema["plugin_admin_ids"]["default"], [])
        self.assertEqual(
            schema["default_currencies"]["default"],
            list(DEFAULT_CURRENCIES),
        )
        self.assertEqual(schema["cache_ttl_seconds"]["default"], 60)
        self.assertEqual(schema["request_timeout_seconds"]["default"], 10)
        self.assertIn("插件管理员", schema["admin_only"]["hint"])
        self.assertIn("AstrBot", schema["plugin_admin_ids"]["hint"])
        self.assertIn("现钞参考", schema["fallback_to_cash_when_no_spot"]["hint"])

    def test_requirements_and_gitignore(self) -> None:
        requirements = [
            line.strip()
            for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(requirements, ["httpx>=0.24.0"])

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
        self.assertEqual(schema["plugin_admin_ids"]["default"], [])

    def test_main_registers_single_public_command_and_single_tool(self) -> None:
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("PermissionType", source)
        self.assertNotIn("system_prompt", source)
        self.assertNotIn("create_task", source)
        self.assertNotIn("system_prompt", (ROOT / "boc_client.py").read_text(encoding="utf-8"))
        self.assertNotIn(
            "create_task", (ROOT / "boc_client.py").read_text(encoding="utf-8")
        )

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
