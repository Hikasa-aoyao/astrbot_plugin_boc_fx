"""中国银行外汇牌价的数据抓取、解析、币种识别、缓存与文本格式化。

数据来源：中国银行官网外汇牌价页面（静态 HTML 表格，单页包含全部挂牌币种）。
本模块仅依赖 Python 标准库、httpx 以及 AstrBot 提供的 logger。
"""

from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html.parser import HTMLParser

import httpx

from astrbot.api import logger

BOC_FX_URL = "https://www.boc.cn/sourcedb/whpj/index.html"
CNY_CODE = "CNY"

DEFAULT_CURRENCIES: tuple[str, ...] = (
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
)

PRICE_UNIT_NOTE = "单位：100外币兑人民币，仅供参考"


class BocFxError(Exception):
    """获取或解析中国银行外汇牌价失败。"""


# ---------------------------------------------------------------------------
# 币种映射表：覆盖中国银行官网全部 45 个挂牌币种
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CurrencyInfo:
    name: str
    code: str
    aliases: tuple[str, ...] = ()


CURRENCIES: tuple[CurrencyInfo, ...] = (
    CurrencyInfo("美元", "USD", ("美元", "美金", "美圆", "美刀", "美汇", "美元汇")),
    CurrencyInfo("港币", "HKD", ("港元", "港纸", "港汇", "港元汇")),
    CurrencyInfo("澳大利亚元", "AUD", ("澳元", "澳币", "澳汇", "澳大利亚元汇")),
    CurrencyInfo("欧元", "EUR", ("欧元", "欧圆", "欧币", "欧汇")),
    CurrencyInfo("日元", "JPY", ("日元", "日圆", "日币", "日汇", "日元汇", "円")),
    CurrencyInfo("英镑", "GBP", ("英镑", "英磅", "英汇")),
    CurrencyInfo("加拿大元", "CAD", ("加元", "加币", "加汇")),
    CurrencyInfo("新加坡元", "SGD", ("新元", "新加坡币", "坡币", "新汇", "坡汇")),
    CurrencyInfo("新西兰元", "NZD", ("纽元", "纽币", "纽汇")),
    CurrencyInfo("泰国铢", "THB", ("泰铢", "泰币", "泰汇")),
    CurrencyInfo("韩国元", "KRW", ("韩元", "韩币", "韩圆", "韩汇")),
    CurrencyInfo("澳门元", "MOP", ("澳门币", "澳门汇")),
    CurrencyInfo("瑞士法郎", "CHF", ("瑞郎", "瑞士法朗", "瑞汇")),
    CurrencyInfo("瑞典克朗", "SEK", ("瑞典克郎",)),
    CurrencyInfo("卢布", "RUB", ("俄罗斯卢布", "俄卢布", "俄汇")),
    CurrencyInfo("丹麦克朗", "DKK", ("丹麦克郎",)),
    CurrencyInfo("印尼卢比", "IDR", ("印尼盾", "印度尼西亚卢比", "印尼币")),
    CurrencyInfo("挪威克朗", "NOK", ("挪威克郎",)),
    CurrencyInfo("阿联酋迪拉姆", "AED", ("迪拉姆",)),
    CurrencyInfo("新台币", "TWD", ("台币", "台湾元", "台汇", "新台币汇")),
    CurrencyInfo("菲律宾比索", "PHP", ("菲律宾披索", "菲币", "菲汇")),
    CurrencyInfo("南非兰特", "ZAR", ("兰特",)),
    CurrencyInfo("沙特里亚尔", "SAR", ("沙特里亚",)),
    CurrencyInfo("巴西雷亚尔", "BRL", ("巴西瑞尔", "雷亚尔")),
    CurrencyInfo("土耳其里拉", "TRY", ("里拉",)),
    CurrencyInfo("印度卢比", "INR", ("印度币", "印汇")),
    CurrencyInfo("越南盾", "VND", ("越南币", "越汇")),
    CurrencyInfo("蒙古图格里克", "MNT", ("图格里克", "蒙古币")),
    CurrencyInfo("林吉特", "MYR", ("马来西亚林吉特", "马币", "马元", "马汇")),
    CurrencyInfo("尼泊尔卢比", "NPR", ()),
    CurrencyInfo("捷克克朗", "CZK", ("捷克克郎",)),
    CurrencyInfo("卡塔尔里亚尔", "QAR", ("卡塔尔里亚",)),
    CurrencyInfo("以色列谢克尔", "ILS", ("谢克尔",)),
    CurrencyInfo("墨西哥比索", "MXN", ("墨币",)),
    CurrencyInfo("匈牙利福林", "HUF", ("福林",)),
    CurrencyInfo("科威特第纳尔", "KWD", ("第纳尔",)),
    CurrencyInfo("巴基斯坦卢比", "PKR", ("巴卢比",)),
    CurrencyInfo("柬埔寨瑞尔", "KHR", ("柬币", "瑞尔")),
    CurrencyInfo("文莱元", "BND", ("文莱币", "汶莱元")),
    CurrencyInfo("塞尔维亚第纳尔", "RSD", ()),
    CurrencyInfo("哈萨克斯坦坚戈", "KZT", ("坚戈",)),
    CurrencyInfo("波兰兹罗提", "PLN", ("兹罗提",)),
    CurrencyInfo("罗马尼亚列伊", "RON", ("列伊",)),
    CurrencyInfo("赞比亚克瓦查", "ZMW", ("克瓦查",)),
    CurrencyInfo("毛里求斯卢比", "MUR", ()),
)

CURRENCY_BY_CODE: dict[str, CurrencyInfo] = {
    info.code: info for info in CURRENCIES
}
CURRENCY_BY_NAME: dict[str, CurrencyInfo] = {
    info.name: info for info in CURRENCIES
}

_CNY_ALIASES: tuple[str, ...] = ("CNY", "RMB", "CNH", "人民币", "人民币元", "人币")


def _alias_key(token: str) -> str:
    text = unicodedata.normalize("NFKC", str(token or ""))
    return re.sub(r"\s+", "", text).upper()


def _build_alias_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for info in CURRENCIES:
        for alias in (info.name, info.code, *info.aliases):
            key = _alias_key(alias)
            if key and key not in index:
                index[key] = info.code
    return index


_ALIAS_INDEX: dict[str, str] = _build_alias_index()
_CNY_KEYS: frozenset[str] = frozenset(_alias_key(alias) for alias in _CNY_ALIASES)


def resolve_currency_code(token: str) -> str | None:
    """把中文名、ISO 代码、简称或人民币别名解析为币种代码。"""
    key = _alias_key(token)
    if not key:
        return None
    if key in _CNY_KEYS:
        return CNY_CODE
    if key in _ALIAS_INDEX:
        return _ALIAS_INDEX[key]
    if len(key) > 1 and key.endswith("汇"):
        base = key[:-1]
        if base in _CNY_KEYS:
            return CNY_CODE
        if base in _ALIAS_INDEX:
            return _ALIAS_INDEX[base]
    return None


def resolve_currency(
    token: str,
    rates: Mapping[str, "FXRate"] | None = None,
) -> str | None:
    """解析用户输入的币种；同时支持中行未来新增的未知币种按原名查询。"""
    code = resolve_currency_code(token)
    if code is not None:
        return code
    key = _alias_key(token)
    if not key or not rates:
        return None
    for rate in rates.values():
        if key in {_alias_key(rate.name), _alias_key(rate.code)}:
            return rate.code
    return None


def currency_label(code: str, rates: Mapping[str, "FXRate"] | None = None) -> str:
    """返回用于展示的币种标签，例如「日元 (JPY)」。"""
    if code == CNY_CODE:
        return "人民币 (CNY)"
    info = CURRENCY_BY_CODE.get(code)
    if info is not None:
        return f"{info.name} ({info.code})"
    if rates and code in rates:
        rate = rates[code]
        if rate.code and rate.code != rate.name:
            return f"{rate.name} ({rate.code})"
        return rate.name
    return code


# ---------------------------------------------------------------------------
# 牌价数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FXRate:
    name: str
    code: str
    spot_buy: Decimal | None = None
    cash_buy: Decimal | None = None
    spot_sell: Decimal | None = None
    cash_sell: Decimal | None = None
    middle: Decimal | None = None
    publish_date: str = ""
    publish_time: str = ""

    @property
    def has_spot(self) -> bool:
        return self.spot_buy is not None or self.spot_sell is not None

    @property
    def has_cash(self) -> bool:
        return self.cash_buy is not None or self.cash_sell is not None

    @property
    def published_at(self) -> str:
        date = self.publish_date.strip().replace(".", "/").replace("-", "/")
        time_text = self.publish_time.strip()
        return " ".join(part for part in (date, time_text) if part)


@dataclass(frozen=True)
class FxSnapshot:
    rates: dict[str, FXRate]
    from_stale_cache: bool = False


# ---------------------------------------------------------------------------
# HTML 表格解析
# ---------------------------------------------------------------------------


class _BocTableParser(HTMLParser):
    """收集页面内所有表格的单元格文本（仅处理最外层表格结构）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._depth = 0
        self._table: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._skip = 0

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip += 1
            return
        if tag == "table":
            self._depth += 1
            if self._depth == 1:
                self._table = []
            return
        if self._depth != 1:
            return
        if tag == "tr":
            self._close_row()
            self._row = []
        elif tag in ("td", "th"):
            self._close_cell()
            if self._row is None:
                self._row = []
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            if self._skip:
                self._skip -= 1
            return
        if self._depth != 1:
            if tag == "table" and self._depth > 0:
                self._depth -= 1
            return
        if tag in ("td", "th"):
            self._close_cell()
        elif tag == "tr":
            self._close_row()
        elif tag == "table":
            self._close_row()
            if self._table:
                self.tables.append(self._table)
            self._table = None
            self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._cell is not None and self._depth == 1 and self._skip == 0:
            self._cell.append(data)

    def close(self) -> None:
        super().close()
        if self._depth == 1:
            self._close_row()
            if self._table:
                self.tables.append(self._table)
            self._table = None
            self._depth = 0

    def _close_cell(self) -> None:
        if self._cell is not None and self._row is not None:
            text = "".join(self._cell).replace("\xa0", " ").replace("\u3000", " ")
            text = re.sub(r"\s+", " ", text).replace("\u200b", "").strip()
            self._row.append(text)
        self._cell = None

    def _close_row(self) -> None:
        self._close_cell()
        if self._row is not None:
            if self._row and self._table is not None:
                self._table.append(self._row)
            self._row = None


_HEADER_FIELDS: dict[str, str] = {
    "货币名称": "name",
    "现汇买入价": "spot_buy",
    "现钞买入价": "cash_buy",
    "现汇卖出价": "spot_sell",
    "现钞卖出价": "cash_sell",
    "中行折算价": "middle",
    "发布日期": "publish_date",
    "发布时间": "publish_time",
}

_EMPTY_PRICE_MARKS: frozenset[str] = frozenset(
    {"", "-", "--", "—", "/", "N/A", "n/a", "NA", "null", "None"}
)

_DATETIME_RE = re.compile(
    r"^\s*(\d{4}[./-]\d{1,2}[./-]\d{1,2})(?:\s+(.*))?$"
)


def _normalize_header(cell: str) -> str:
    return re.sub(r"\s+", "", cell)


def _cell(row: list[str], index: int | None) -> str:
    if index is None or index < 0 or index >= len(row):
        return ""
    return row[index].strip()


def _split_datetime(text: str) -> tuple[str, str] | None:
    match = _DATETIME_RE.match(text or "")
    if not match:
        return None
    return match.group(1), (match.group(2) or "").strip()


def _parse_price(cell: str, name: str, field: str) -> Decimal | None:
    text = re.sub(r"\s+", "", cell or "").replace(",", "")
    if text in _EMPTY_PRICE_MARKS:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise BocFxError(
            f"解析 {name} 的{field}失败（单元格内容：{cell!r}）。"
        ) from exc
    if not value.is_finite():
        raise BocFxError(f"解析 {name} 的{field}失败（单元格内容：{cell!r}）。")
    return value


def parse_boc_html(html: str) -> dict[str, FXRate]:
    """解析中国银行外汇牌价页面，返回按页面顺序排列的牌价字典。"""
    if not html or not str(html).strip():
        raise BocFxError("中国银行外汇牌价页面内容为空。")

    parser = _BocTableParser()
    parser.feed(str(html))
    parser.close()

    for table in parser.tables:
        header_index: int | None = None
        columns: dict[str, int] = {}
        for row_index, row in enumerate(table):
            normalized = [_normalize_header(cell) for cell in row]
            if "货币名称" not in normalized:
                continue
            candidate: dict[str, int] = {}
            for cell_index, cell in enumerate(normalized):
                field = _HEADER_FIELDS.get(cell)
                if field and field not in candidate:
                    candidate[field] = cell_index
            if "name" in candidate and (
                "spot_buy" in candidate or "spot_sell" in candidate
            ):
                header_index = row_index
                columns = candidate
                break
        if header_index is None:
            continue

        rates: dict[str, FXRate] = {}
        for row in table[header_index + 1 :]:
            if not row or not any(cell.strip() for cell in row):
                continue
            name = _cell(row, columns.get("name"))
            if not name or name == "货币名称":
                continue
            clean_name = re.sub(r"\s+", "", name)
            code = resolve_currency_code(clean_name)
            if code == CNY_CODE:
                continue
            info = CURRENCY_BY_CODE.get(code or "")
            canonical_name = info.name if info is not None else clean_name
            rate_code = info.code if info is not None else clean_name

            publish_date = _cell(row, columns.get("publish_date"))
            publish_time = _cell(row, columns.get("publish_time"))
            # 中行页面的「发布日期」单元格常同时带有时间，需要拆出日期避免重复展示。
            parsed_date = _split_datetime(publish_date)
            if parsed_date is not None:
                publish_date, embedded_time = parsed_date
                if not publish_time:
                    publish_time = embedded_time
            if not publish_date and publish_time:
                parsed_datetime = _split_datetime(publish_time)
                if parsed_datetime is not None:
                    publish_date, publish_time = parsed_datetime

            spot_buy = _parse_price(
                _cell(row, columns.get("spot_buy")), canonical_name, "现汇买入价"
            )
            cash_buy = _parse_price(
                _cell(row, columns.get("cash_buy")), canonical_name, "现钞买入价"
            )
            spot_sell = _parse_price(
                _cell(row, columns.get("spot_sell")), canonical_name, "现汇卖出价"
            )
            cash_sell = _parse_price(
                _cell(row, columns.get("cash_sell")), canonical_name, "现钞卖出价"
            )
            middle = _parse_price(
                _cell(row, columns.get("middle")), canonical_name, "中行折算价"
            )

            if all(
                value is None
                for value in (spot_buy, cash_buy, spot_sell, cash_sell, middle)
            ):
                continue
            rate = FXRate(
                name=canonical_name,
                code=rate_code,
                spot_buy=spot_buy,
                cash_buy=cash_buy,
                spot_sell=spot_sell,
                cash_sell=cash_sell,
                middle=middle,
                publish_date=publish_date,
                publish_time=publish_time,
            )
            rates.setdefault(rate.code, rate)

        if rates:
            return rates

    raise BocFxError("未能从中国银行页面解析到外汇牌价表格，页面结构可能已变化。")


# ---------------------------------------------------------------------------
# 缓存客户端
# ---------------------------------------------------------------------------


class BocFxClient:
    """按需抓取中行牌价，带内存缓存、并发防击穿与旧缓存回退。"""

    def __init__(
        self,
        *,
        timeout: float = 10.0,
        cache_ttl: float = 60.0,
        fetcher: Callable[[], Awaitable[str]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.timeout = float(timeout)
        self.cache_ttl = float(cache_ttl)
        self._fetcher = fetcher
        self._clock = clock or time.monotonic
        self._cache: dict[str, FXRate] | None = None
        self._fetched_at: float | None = None
        self._lock = asyncio.Lock()

    def _cache_is_fresh(self, now: float) -> bool:
        return (
            self._cache is not None
            and self._fetched_at is not None
            and (now - self._fetched_at) < self.cache_ttl
        )

    async def _fetch_html(self) -> str:
        if self._fetcher is not None:
            return await self._fetcher()
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        async with httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=True,
            headers=headers,
        ) as client:
            response = await client.get(BOC_FX_URL)
            response.raise_for_status()
            return response.content.decode("utf-8", errors="replace")

    async def get_rates(self, force: bool = False) -> FxSnapshot:
        now = self._clock()
        if not force and self._cache is not None and self._cache_is_fresh(now):
            return FxSnapshot(dict(self._cache), False)

        async with self._lock:
            now = self._clock()
            if not force and self._cache is not None and self._cache_is_fresh(now):
                return FxSnapshot(dict(self._cache), False)

            cached = self._cache
            try:
                html = await self._fetch_html()
                rates = parse_boc_html(html)
            except Exception as exc:
                if cached is not None:
                    logger.warning(
                        f"实时抓取中国银行外汇牌价失败，回退到最近一次成功缓存：{exc}"
                    )
                    return FxSnapshot(dict(cached), True)
                if isinstance(exc, BocFxError):
                    raise
                raise BocFxError(f"请求中国银行官网失败：{exc}") from exc

            self._cache = rates
            self._fetched_at = self._clock()
            return FxSnapshot(dict(rates), False)


# ---------------------------------------------------------------------------
# 数值与时间格式化
# ---------------------------------------------------------------------------


def _plain_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def format_decimal(value: Decimal | None) -> str:
    if value is None:
        return "暂无"
    return _plain_decimal(value)


def format_input_amount(value: Decimal) -> str:
    return _plain_decimal(value)


def format_amount(value: Decimal) -> str:
    """按量级自适应小数位并添加千分位，用于换算结果展示。"""
    magnitude = abs(value)
    if magnitude >= Decimal("1"):
        quantized = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{quantized:,.2f}"
    if magnitude >= Decimal("0.01"):
        quantized = value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        return f"{quantized:,.4f}"
    quantized = value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return f"{quantized:,.6f}"


def latest_publish_time(rates: Iterable[FXRate]) -> str:
    latest = ""
    for rate in rates:
        published = rate.published_at
        if published > latest:
            latest = published
    return latest


def _publish_line(rates: Iterable[FXRate]) -> str:
    published = latest_publish_time(rates)
    return f"发布时间：{published or '暂无'}（{PRICE_UNIT_NOTE}）"


def _rate_label(rate: FXRate) -> str:
    if rate.code and rate.code != rate.name:
        return f"{rate.name} ({rate.code})"
    return rate.name


def format_stale_notice(rates: Mapping[str, FXRate] | Iterable[FXRate]) -> str:
    values = rates.values() if isinstance(rates, Mapping) else rates
    published = latest_publish_time(values)
    return (
        "提示：实时抓取中国银行官网失败，以上为最近一次成功获取的缓存数据"
        f"（发布时间：{published or '暂无'}）。"
    )


# ---------------------------------------------------------------------------
# 文本格式化：详单、多币种速览、金额换算
# ---------------------------------------------------------------------------


def format_currency_detail(
    rate: FXRate,
    *,
    include_cash_and_middle: bool = False,
    fallback_to_cash_when_no_spot: bool = True,
) -> str:
    lines = [f"中国银行外汇牌价 · {_rate_label(rate)}"]
    if rate.has_spot:
        lines.append(f"现汇买入价（外币换人民币）：{format_decimal(rate.spot_buy)}")
        lines.append(f"现汇卖出价（人民币买外币）：{format_decimal(rate.spot_sell)}")
        if include_cash_and_middle:
            lines.append(f"现钞买入价（外币换人民币）：{format_decimal(rate.cash_buy)}")
            lines.append(f"现钞卖出价（人民币买外币）：{format_decimal(rate.cash_sell)}")
            lines.append(f"中行折算价：{format_decimal(rate.middle)}")
    elif fallback_to_cash_when_no_spot and rate.has_cash:
        lines.append("中行无现汇牌价，以下为现钞参考")
        lines.append(f"现钞买入价（外币换人民币）：{format_decimal(rate.cash_buy)}")
        lines.append(f"现钞卖出价（人民币买外币）：{format_decimal(rate.cash_sell)}")
        if include_cash_and_middle:
            lines.append(f"中行折算价：{format_decimal(rate.middle)}")
    elif rate.has_cash:
        lines.append("中行暂无该币种现汇牌价（现汇买入价、现汇卖出价均为空）。")
        lines.append(
            "如需查看现钞参考价，请在插件配置中开启「无现汇牌价时附注现钞参考」。"
        )
    else:
        lines.append("中行暂未提供该币种的牌价（现汇价与现钞价均为空）。")
    lines.append(_publish_line([rate]))
    return "\n".join(lines)


def _overview_line(
    rate: FXRate,
    *,
    include_cash_and_middle: bool,
    fallback_to_cash_when_no_spot: bool,
) -> str:
    label = _rate_label(rate)
    if rate.has_spot:
        parts = [
            f"买入 {format_decimal(rate.spot_buy)}",
            f"卖出 {format_decimal(rate.spot_sell)}",
        ]
        if include_cash_and_middle:
            parts.extend(
                [
                    f"现钞买入 {format_decimal(rate.cash_buy)}",
                    f"现钞卖出 {format_decimal(rate.cash_sell)}",
                    f"折算 {format_decimal(rate.middle)}",
                ]
            )
        return f"{label}：{' ｜ '.join(parts)}"
    if fallback_to_cash_when_no_spot and rate.has_cash:
        parts = [
            f"现钞参考买入 {format_decimal(rate.cash_buy)}",
            f"现钞参考卖出 {format_decimal(rate.cash_sell)}",
        ]
        if include_cash_and_middle:
            parts.append(f"折算 {format_decimal(rate.middle)}")
        return f"{label}：无现汇牌价 ｜ {' ｜ '.join(parts)}"
    if rate.has_cash:
        return f"{label}：暂无现汇牌价"
    return f"{label}：暂无牌价"


def format_rates_overview(
    rates: Mapping[str, FXRate],
    codes: Iterable[str],
    *,
    title: str = "中国银行外汇牌价 · 多币种速览",
    include_cash_and_middle: bool = False,
    fallback_to_cash_when_no_spot: bool = True,
) -> str:
    lines = [title]
    shown: list[FXRate] = []
    for code in codes:
        rate = rates.get(code)
        if rate is None:
            lines.append(f"{currency_label(code, rates)}：暂无牌价")
            continue
        shown.append(rate)
        lines.append(
            _overview_line(
                rate,
                include_cash_and_middle=include_cash_and_middle,
                fallback_to_cash_when_no_spot=fallback_to_cash_when_no_spot,
            )
        )
    if shown:
        lines.append(_publish_line(shown))
    else:
        lines.append(f"发布时间：暂无（{PRICE_UNIT_NOTE}）")
    return "\n".join(lines)


@dataclass(frozen=True)
class _Quote:
    value: Decimal
    is_cash: bool
    side: str

    @property
    def label(self) -> str:
        base = "买入价" if self.side == "buy" else "卖出价"
        return f"现钞参考{base}" if self.is_cash else f"现汇{base}"


def _pick_quote(
    rate: FXRate,
    side: str,
    fallback_to_cash_when_no_spot: bool,
) -> _Quote | None:
    if side == "buy":
        spot, cash = rate.spot_buy, rate.cash_buy
    else:
        spot, cash = rate.spot_sell, rate.cash_sell
    if spot is not None:
        return _Quote(spot, False, side)
    # 仅当整条牌价都没有现汇价时，才回退到现钞参考价，避免现汇与现钞混算。
    if not rate.has_spot and fallback_to_cash_when_no_spot and cash is not None:
        return _Quote(cash, True, side)
    return None


def _require_rate(code: str, rates: Mapping[str, FXRate]) -> FXRate:
    rate = rates.get(code)
    if rate is None:
        raise BocFxError(f"中行最新牌价中暂未找到 {currency_label(code, rates)}，无法换算。")
    return rate


def _missing_quote_message(
    rate: FXRate,
    side: str,
    fallback_to_cash_when_no_spot: bool,
) -> str:
    label = _rate_label(rate)
    if not rate.has_spot:
        message = f"无法换算：{label} 中行无现汇牌价，无法按现汇口径计算。"
        if not fallback_to_cash_when_no_spot and rate.has_cash:
            message += (
                "如需按现钞参考价换算，请在插件配置中开启「无现汇牌价时附注现钞参考」。"
            )
        else:
            cash_name = "现钞买入价" if side == "buy" else "现钞卖出价"
            message += f"该币种缺少可用的{cash_name}。"
        return message
    side_name = "现汇买入价" if side == "buy" else "现汇卖出价"
    return f"无法换算：{label} 缺少{side_name}，无法计算。"


def format_conversion(
    amount: Decimal,
    source_code: str,
    target_code: str | None,
    rates: Mapping[str, FXRate],
    *,
    fallback_to_cash_when_no_spot: bool = True,
) -> str:
    """按银行现汇口径格式化换算结果。

    - 外币 -> 人民币：按现汇买入价给出结汇可得，按现汇卖出价给出购汇需要。
    - 人民币 -> 外币：按目标币种现汇卖出价计算可购得的外币。
    - 外币 A -> 外币 B：先按 A 现汇买入价折成人民币，再按 B 现汇卖出价折成 B。
    """
    target = target_code or CNY_CODE
    source_label = currency_label(source_code, rates)
    target_label = currency_label(target, rates)
    amount_text = format_input_amount(amount)

    if source_code == CNY_CODE and target == CNY_CODE:
        raise BocFxError("源币种和目标币种都是人民币，无需换算。")
    if source_code == target:
        _require_rate(source_code, rates)
        return (
            f"{source_label} 与 {target_label} 为同一币种，无需换算："
            f"{amount_text} {source_label}。"
        )

    lines = [
        f"中国银行外汇牌价 · {source_label} → {target_label}",
        f"金额：{amount_text} {source_label}",
    ]
    used_cash = False

    if source_code == CNY_CODE:
        rate = _require_rate(target, rates)
        quote = _pick_quote(rate, "sell", fallback_to_cash_when_no_spot)
        if quote is None:
            raise BocFxError(
                _missing_quote_message(rate, "sell", fallback_to_cash_when_no_spot)
            )
        used_cash = quote.is_cash
        result = amount * Decimal(100) / quote.value
        lines.append(
            f"按{quote.label} {format_decimal(quote.value)} 购汇可得："
            f"{format_amount(result)} {target_label}"
        )
    elif target == CNY_CODE:
        rate = _require_rate(source_code, rates)
        buy = _pick_quote(rate, "buy", fallback_to_cash_when_no_spot)
        sell = _pick_quote(rate, "sell", fallback_to_cash_when_no_spot)
        if buy is None:
            raise BocFxError(
                _missing_quote_message(rate, "buy", fallback_to_cash_when_no_spot)
            )
        if sell is None:
            raise BocFxError(
                _missing_quote_message(rate, "sell", fallback_to_cash_when_no_spot)
            )
        used_cash = buy.is_cash or sell.is_cash
        cny_buy = amount * buy.value / Decimal(100)
        cny_sell = amount * sell.value / Decimal(100)
        lines.append(
            f"结汇可得（按{buy.label} {format_decimal(buy.value)}）："
            f"{format_amount(cny_buy)} 人民币 (CNY)"
        )
        lines.append(
            f"购汇需要（按{sell.label} {format_decimal(sell.value)}）："
            f"{format_amount(cny_sell)} 人民币 (CNY)"
        )
    else:
        source_rate = _require_rate(source_code, rates)
        target_rate = _require_rate(target, rates)
        buy = _pick_quote(source_rate, "buy", fallback_to_cash_when_no_spot)
        if buy is None:
            raise BocFxError(
                _missing_quote_message(
                    source_rate, "buy", fallback_to_cash_when_no_spot
                )
            )
        sell = _pick_quote(target_rate, "sell", fallback_to_cash_when_no_spot)
        if sell is None:
            raise BocFxError(
                _missing_quote_message(
                    target_rate, "sell", fallback_to_cash_when_no_spot
                )
            )
        used_cash = buy.is_cash or sell.is_cash
        cny = amount * buy.value / Decimal(100)
        result = cny * Decimal(100) / sell.value
        lines.append(
            f"第一步：按 {source_label} {buy.label} {format_decimal(buy.value)} "
            f"结汇可得人民币 {format_amount(cny)} 元"
        )
        lines.append(
            f"第二步：按 {target_label} {sell.label} {format_decimal(sell.value)} "
            f"用人民币购汇可得 {format_amount(result)} {target_label}"
        )

    if used_cash:
        lines.append("注：中行无现汇牌价，已按现钞参考价计算，结果仅供参考。")
    publish_rates = [
        rate
        for rate in (
            rates.get(source_code) if source_code != CNY_CODE else None,
            rates.get(target) if target != CNY_CODE else None,
        )
        if rate is not None
    ]
    lines.append(_publish_line(publish_rates))
    return "\n".join(lines)
