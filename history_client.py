"""中国银行历史外汇牌价查询与本地不可变缓存。

数据来源：新浪财经维护的中国银行历史外汇牌价归档页面。
本模块仅依赖 Python 标准库、httpx 以及 AstrBot 提供的 logger。
"""

from __future__ import annotations

import asyncio
import calendar
import json
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from astrbot.api import logger

try:
    from .boc_client import currency_label, format_decimal
except ImportError:  # pragma: no cover - 兼容直接导入方式
    from boc_client import currency_label, format_decimal  # type: ignore[no-redef]

try:
    from astrbot.api.star import StarTools
except Exception:  # pragma: no cover - 兼容测试或轻量环境
    StarTools = None  # type: ignore[assignment]

SINA_HISTORY_BASE_URL = "https://biz.finance.sina.com.cn/forex/forex.php"
HISTORY_SOURCE_TEXT = "数据来源：中国银行历史牌价（新浪财经归档），仅供参考"
HISTORY_FOOTER_TEXT = (
    "单位：100外币兑人民币｜来源：中国银行历史牌价（新浪财经归档），仅供参考"
)
HISTORY_UNSUPPORTED_PREFIX = "当前历史牌价归档暂不支持该币种："

HISTORY_SUPPORTED_CODES: tuple[str, ...] = (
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
)
SINA_CODE_MAP: dict[str, str] = {"THB": "THP"}
DEFAULT_HISTORY_MAX_DAYS = 730
HISTORY_PAGE_SIZE = 50
HISTORY_MAX_PAGES = 120
HISTORY_CACHE_VERSION = 1

RANGE_TOKEN_RE = re.compile(r"^(\d+)([dwmy])$", re.IGNORECASE)
FULL_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
MONTH_DAY_RE = re.compile(r"^(\d{1,2})[-/](\d{1,2})$")
RELATIVE_DAY_WORDS: dict[str, int] = {"昨天": 1, "前天": 2}

_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_EMPTY_PRICE_MARKS: frozenset[str] = frozenset(
    {"", "-", "--", "—", "/", "N/A", "n/a", "NA", "null", "None"}
)


class HistoryError(Exception):
    """历史牌价查询或解析失败。"""


def is_supported_history_code(code: str) -> bool:
    return str(code or "").strip().upper() in HISTORY_SUPPORTED_CODES


def unsupported_history_message(code: str) -> str:
    label = currency_label(str(code or "").strip().upper())
    names = "、".join(
        currency_label(item).split(" (")[0] for item in HISTORY_SUPPORTED_CODES
    )
    return (
        f"{HISTORY_UNSUPPORTED_PREFIX}{label}。\n"
        f"历史牌价目前支持：{names}。"
    )


def sina_money_code(code: str) -> str:
    normalized = str(code or "").strip().upper()
    return SINA_CODE_MAP.get(normalized, normalized)


def build_history_url(
    code: str,
    start_date: str,
    end_date: str,
    page: int = 1,
) -> str:
    params = {
        "money_code": sina_money_code(code),
        "type": "0",
        "startdate": str(start_date),
        "enddate": str(end_date),
        "page": str(max(1, int(page))),
    }
    return f"{SINA_HISTORY_BASE_URL}?{urlencode(params)}"


def decode_sina_html(content: bytes | str) -> str:
    if isinstance(content, bytes):
        return content.decode("gbk", errors="replace")
    return str(content or "")


def default_history_cache_path() -> Path:
    if StarTools is not None:
        try:
            return Path(StarTools.get_data_dir("astrbot_plugin_boc_fx")) / "history_cache.json"
        except Exception:
            logger.debug("获取 AstrBot 插件数据目录失败，回退历史缓存路径。")
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return (
            Path(get_astrbot_data_path())
            / "plugin_data"
            / "astrbot_plugin_boc_fx"
            / "history_cache.json"
        )
    except Exception:
        return (
            Path.home()
            / ".astrbot"
            / "plugin_data"
            / "astrbot_plugin_boc_fx"
            / "history_cache.json"
        )


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HistoryRecord:
    date: str
    spot_buy: Decimal | None = None
    cash_buy: Decimal | None = None
    spot_sell: Decimal | None = None
    central_parity: Decimal | None = None
    middle: Decimal | None = None

    @property
    def has_spot(self) -> bool:
        return self.spot_buy is not None or self.spot_sell is not None

    def to_cache_dict(self) -> dict[str, str | None]:
        return {
            "spot_buy": _decimal_to_text(self.spot_buy),
            "cash_buy": _decimal_to_text(self.cash_buy),
            "spot_sell": _decimal_to_text(self.spot_sell),
            "central_parity": _decimal_to_text(self.central_parity),
            "middle": _decimal_to_text(self.middle),
        }

    @classmethod
    def from_cache_dict(cls, date_text: str, data: Mapping[str, Any]) -> "HistoryRecord | None":
        if not isinstance(data, Mapping):
            return None
        try:
            return cls(
                date=date_text,
                spot_buy=_text_to_decimal(data.get("spot_buy")),
                cash_buy=_text_to_decimal(data.get("cash_buy")),
                spot_sell=_text_to_decimal(data.get("spot_sell")),
                central_parity=_text_to_decimal(data.get("central_parity")),
                middle=_text_to_decimal(data.get("middle")),
            )
        except (InvalidOperation, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class HistoryTimeQuery:
    kind: str
    start_date: date
    end_date: date
    label: str
    span_days: int = 0
    requested_date: date | None = None


@dataclass(frozen=True)
class HistoryResult:
    currency_code: str
    start_date: str
    end_date: str
    period_label: str
    records: tuple[HistoryRecord, ...] = ()
    single_date: str | None = None
    actual_date: str | None = None
    fallback_note: str = ""

    @property
    def is_single(self) -> bool:
        return self.single_date is not None


def _decimal_to_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def _text_to_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not result.is_finite():
        return None
    return result


# ---------------------------------------------------------------------------
# 时间参数解析
# ---------------------------------------------------------------------------


def _subtract_months(day: date, months: int) -> date:
    total = day.year * 12 + (day.month - 1) - months
    year, month_index = divmod(total, 12)
    month = month_index + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def is_history_time_token(token: str) -> bool:
    text = unicodedata.normalize("NFKC", str(token or "")).strip()
    if not text:
        return False
    if text in RELATIVE_DAY_WORDS:
        return True
    if RANGE_TOKEN_RE.match(text):
        return True
    if FULL_DATE_RE.match(text):
        return True
    if MONTH_DAY_RE.match(text):
        return True
    return False


def parse_history_time(
    token: str,
    *,
    today: date | None = None,
    max_days: int = DEFAULT_HISTORY_MAX_DAYS,
) -> HistoryTimeQuery:
    reference = today or date.today()
    text = unicodedata.normalize("NFKC", str(token or "")).strip()
    if not text:
        raise HistoryError("历史查询需要指定时间范围或日期，例如 1w、2026-12-01、昨天。")
    if text in RELATIVE_DAY_WORDS:
        target = reference - timedelta(days=RELATIVE_DAY_WORDS[text])
        return HistoryTimeQuery(
            kind="date",
            start_date=target,
            end_date=target,
            label=target.isoformat(),
            span_days=1,
            requested_date=target,
        )

    range_match = RANGE_TOKEN_RE.match(text)
    if range_match:
        count = int(range_match.group(1))
        unit = range_match.group(2).lower()
        if count <= 0:
            raise HistoryError("时间跨度必须为正整数，例如 3d、1w、1m、1y。")
        limit = max(1, int(max_days))
        if unit == "d":
            nominal_days = count
            start = reference - timedelta(days=count)
            label = f"近 {count} 天"
        elif unit == "w":
            nominal_days = count * 7
            start = reference - timedelta(days=count * 7)
            label = f"近 {count} 周"
        elif unit == "m":
            nominal_days = count * 30
            start = _subtract_months(reference, count)
            label = f"近 {count} 个月"
        else:
            nominal_days = count * 365
            start = _subtract_months(reference, count * 12)
            label = f"近 {count} 年"
        if nominal_days > limit:
            raise HistoryError(
                f"历史查询最大跨度为 {limit} 天，请缩短时间范围（例如 /fx 日汇 1m）。"
            )
        return HistoryTimeQuery(
            kind="range",
            start_date=start,
            end_date=reference,
            label=label,
            span_days=nominal_days,
        )

    full_match = FULL_DATE_RE.match(text)
    if full_match:
        year, month, day = (int(part) for part in full_match.groups())
        try:
            target = date(year, month, day)
        except ValueError as exc:
            raise HistoryError(
                f"无法识别的历史日期：{text}。请使用 YYYY-MM-DD、MM-DD、昨天或前天。"
            ) from exc
        if target > reference:
            raise HistoryError("不支持查询未来日期的历史牌价。")
        return HistoryTimeQuery(
            kind="date",
            start_date=target,
            end_date=target,
            label=target.isoformat(),
            span_days=1,
            requested_date=target,
        )

    month_day_match = MONTH_DAY_RE.match(text)
    if month_day_match:
        month, day = (int(part) for part in month_day_match.groups())
        target: date | None = None
        for year in (reference.year, reference.year - 1):
            try:
                candidate = date(year, month, day)
            except ValueError:
                continue
            if candidate <= reference:
                target = candidate
                break
        if target is None:
            raise HistoryError(
                f"无法识别的历史日期：{text}。请使用 YYYY-MM-DD、MM-DD、昨天或前天。"
            )
        return HistoryTimeQuery(
            kind="date",
            start_date=target,
            end_date=target,
            label=target.isoformat(),
            span_days=1,
            requested_date=target,
        )

    raise HistoryError(
        f"无法识别的时间参数：{text}。支持 3d、7d、1w、4w、1m、1y 等跨度，"
        "以及 YYYY-MM-DD、YYYY/MM/DD、MM-DD、昨天、前天。"
    )


# ---------------------------------------------------------------------------
# 新浪历史牌价 HTML 表格解析
# ---------------------------------------------------------------------------


class _HistoryTableParser(HTMLParser):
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


def _normalize_header(cell: str) -> str:
    return re.sub(r"\s+", "", cell or "")


def _parse_price_cell(cell: str, field_name: str) -> Decimal | None:
    text = re.sub(r"\s+", "", str(cell or "")).replace(",", "").replace("\\", "")
    if text in _EMPTY_PRICE_MARKS or (text and set(text) <= {"-", "—"}):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise HistoryError(
            f"解析新浪历史牌价的{field_name}失败（单元格内容：{cell!r}）。"
        ) from exc
    if not value.is_finite():
        raise HistoryError(
            f"解析新浪历史牌价的{field_name}失败（单元格内容：{cell!r}）。"
        )
    return value


def _normalize_history_date(text: str) -> str | None:
    match = _DATE_RE.match(str(text or "").strip())
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _find_header_columns(row: list[str]) -> dict[str, int]:
    columns: dict[str, int] = {}
    for index, raw in enumerate(row):
        header = _normalize_header(raw)
        if not header:
            continue
        if "日期" in header and "date" not in columns:
            columns["date"] = index
        elif "汇买价" in header and "spot_buy" not in columns:
            columns["spot_buy"] = index
        elif "钞买价" in header and "cash_buy" not in columns:
            columns["cash_buy"] = index
        elif (
            ("钞卖价" in header and "汇卖价" in header)
            or "汇卖价" in header
            or "钞卖价/汇卖价" in header
        ) and "spot_sell" not in columns:
            columns["spot_sell"] = index
        elif "折算价" in header and "middle" not in columns:
            columns["middle"] = index
        elif "中间价" in header and "central_parity" not in columns:
            columns["central_parity"] = index
    return columns


def parse_sina_history_html(html: str) -> list[HistoryRecord]:
    """解析新浪历史外汇牌价页面，返回按页面顺序排列的历史记录。"""
    if not html or not str(html).strip():
        raise HistoryError("新浪历史牌价页面内容为空。")

    parser = _HistoryTableParser()
    parser.feed(str(html))
    parser.close()

    for table in parser.tables:
        header_index: int | None = None
        columns: dict[str, int] = {}
        for row_index, row in enumerate(table):
            candidate = _find_header_columns(row)
            if "date" in candidate and (
                "spot_buy" in candidate or "spot_sell" in candidate
            ):
                header_index = row_index
                columns = candidate
                break
        if header_index is None:
            continue

        records: list[HistoryRecord] = []
        for row in table[header_index + 1 :]:
            if not row or not any(cell.strip() for cell in row):
                continue
            date_index = columns.get("date")
            if date_index is None or date_index >= len(row):
                continue
            date_text = _normalize_history_date(row[date_index])
            if date_text is None:
                continue

            def cell(field: str) -> str:
                idx = columns.get(field)
                if idx is None or idx >= len(row):
                    return ""
                return row[idx]

            spot_buy = _parse_price_cell(cell("spot_buy"), "中行汇买价")
            cash_buy = _parse_price_cell(cell("cash_buy"), "中行钞买价")
            spot_sell = _parse_price_cell(cell("spot_sell"), "中行汇卖/钞卖价")
            central_parity = _parse_price_cell(cell("central_parity"), "央行中间价")
            middle = _parse_price_cell(cell("middle"), "中行折算价")
            if all(
                value is None
                for value in (spot_buy, cash_buy, spot_sell, central_parity, middle)
            ):
                continue
            records.append(
                HistoryRecord(
                    date=date_text,
                    spot_buy=spot_buy,
                    cash_buy=cash_buy,
                    spot_sell=spot_sell,
                    central_parity=central_parity,
                    middle=middle,
                )
            )
        return records

    raise HistoryError("未能从新浪历史牌价页面解析到表格，页面结构可能已变化。")


# ---------------------------------------------------------------------------
# 本地不可变缓存 + 内存短缓存客户端
# ---------------------------------------------------------------------------


def _empty_disk_cache() -> dict[str, Any]:
    return {"version": HISTORY_CACHE_VERSION, "currencies": {}}


def _merge_ranges(
    ranges: Iterable[Any], new_start: str, new_end: str
) -> list[list[str]]:
    items: list[tuple[str, str]] = []
    for item in ranges:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            start_text, end_text = str(item[0]), str(item[1])
            if start_text and end_text and start_text <= end_text:
                items.append((start_text, end_text))
    if new_start <= new_end:
        items.append((new_start, new_end))
    items.sort()
    merged: list[list[str]] = []
    for start_text, end_text in items:
        if not merged or start_text > merged[-1][1]:
            merged.append([start_text, end_text])
        else:
            if end_text > merged[-1][1]:
                merged[-1][1] = end_text
    return merged


class HistoryClient:
    """按需抓取新浪中国银行历史牌价，支持过去日期不可变本地缓存与今日短缓存。"""

    def __init__(
        self,
        *,
        timeout: float = 10.0,
        cache_ttl: float = 60.0,
        max_days: int = DEFAULT_HISTORY_MAX_DAYS,
        enable_cache: bool = True,
        cache_path: Path | str | None = None,
        fetcher: Callable[[str], Awaitable[bytes | str]] | None = None,
        clock: Callable[[], float] | None = None,
        today_provider: Callable[[], date] | None = None,
    ) -> None:
        self.timeout = float(timeout)
        self.cache_ttl = float(cache_ttl)
        self.max_days = int(max_days)
        self.enable_cache = bool(enable_cache)
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self._fetcher = fetcher
        self._clock = clock or time.monotonic
        self._today_provider = today_provider or date.today
        self._lock = asyncio.Lock()
        self._disk_cache: dict[str, Any] | None = None
        self._today_cache: dict[str, tuple[str, float, HistoryRecord | None]] = {}

    def _today(self) -> date:
        return self._today_provider()

    def current_date(self) -> date:
        return self._today()

    def _resolve_cache_path(self) -> Path:
        if self.cache_path is not None:
            return self.cache_path
        return default_history_cache_path()

    def _ensure_disk_cache(self) -> dict[str, Any]:
        if self._disk_cache is not None:
            return self._disk_cache
        cache = _empty_disk_cache()
        if self.enable_cache:
            path = self._resolve_cache_path()
            try:
                if path.is_file():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and isinstance(
                        data.get("currencies"), dict
                    ):
                        cache = data
            except Exception as exc:
                logger.warning(f"读取历史牌价本地缓存失败，将忽略旧缓存：{exc}")
        self._disk_cache = cache
        return cache

    def _save_disk_cache(self) -> None:
        if not self.enable_cache or self._disk_cache is None:
            return
        path = self._resolve_cache_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = path.with_name(path.name + ".tmp")
            text = json.dumps(
                self._disk_cache,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            temp_path.write_text(text, encoding="utf-8")
            temp_path.replace(path)
        except Exception as exc:
            logger.warning(f"写入历史牌价本地缓存失败：{exc}")

    def _cache_currency(self, code: str) -> dict[str, Any]:
        cache = self._ensure_disk_cache()
        currencies = cache.setdefault("currencies", {})
        if not isinstance(currencies, dict):
            currencies = {}
            cache["currencies"] = currencies
        entry = currencies.get(code)
        if not isinstance(entry, dict):
            entry = {"dates": {}, "ranges": []}
            currencies[code] = entry
        if not isinstance(entry.get("dates"), dict):
            entry["dates"] = {}
        if not isinstance(entry.get("ranges"), list):
            entry["ranges"] = []
        return entry

    def _past_segment_from_cache(
        self, code: str, start: date, end: date
    ) -> tuple[bool, dict[str, HistoryRecord]]:
        if not self.enable_cache or end < start:
            return False, {}
        entry = self._cache_currency(code)
        start_iso, end_iso = start.isoformat(), end.isoformat()
        covered = False
        for item in entry.get("ranges", []):
            if isinstance(item, (list, tuple)) and len(item) == 2:
                if str(item[0]) <= start_iso and end_iso <= str(item[1]):
                    covered = True
                    break
        if not covered:
            return False, {}
        records: dict[str, HistoryRecord] = {}
        for date_text, raw in entry.get("dates", {}).items():
            if start_iso <= date_text <= end_iso:
                record = HistoryRecord.from_cache_dict(date_text, raw)
                if record is not None:
                    records[date_text] = record
        return True, records

    def _store_past_segment(
        self, code: str, records: Iterable[HistoryRecord], start: date, end: date
    ) -> None:
        if not self.enable_cache or end < start:
            return
        entry = self._cache_currency(code)
        dates = entry["dates"]
        for record in records:
            if start.isoformat() <= record.date <= end.isoformat():
                dates[record.date] = record.to_cache_dict()
        entry["ranges"] = _merge_ranges(
            entry.get("ranges", []), start.isoformat(), end.isoformat()
        )
        self._save_disk_cache()

    async def _fetch_url(self, url: str) -> bytes | str:
        try:
            if self._fetcher is not None:
                return await self._fetcher(url)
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
                response = await client.get(url)
                response.raise_for_status()
                return response.content
        except Exception as exc:
            raise HistoryError(f"请求新浪历史牌价页面失败：{exc}") from exc

    async def _fetch_range(self, code: str, start: date, end: date) -> list[HistoryRecord]:
        start_iso, end_iso = start.isoformat(), end.isoformat()
        records: list[HistoryRecord] = []
        seen_dates: set[str] = set()
        for page in range(1, HISTORY_MAX_PAGES + 1):
            url = build_history_url(code, start_iso, end_iso, page)
            content = await self._fetch_url(url)
            html = decode_sina_html(content)
            if page > 1 and "list_table" not in html:
                break
            try:
                page_records = parse_sina_history_html(html)
            except HistoryError:
                if page > 1:
                    break
                raise
            if not page_records:
                break
            added = 0
            in_range: list[HistoryRecord] = []
            for record in page_records:
                if not (start_iso <= record.date <= end_iso):
                    continue
                in_range.append(record)
                if record.date not in seen_dates:
                    seen_dates.add(record.date)
                    records.append(record)
                    added += 1
            if added == 0 or len(page_records) < HISTORY_PAGE_SIZE:
                break
            oldest = min(record.date for record in page_records)
            if oldest <= start_iso:
                break
        records.sort(key=lambda item: item.date)
        return records

    async def _today_record(self, code: str, today: date) -> HistoryRecord | None:
        today_iso = today.isoformat()
        now = self._clock()
        cached = self._today_cache.get(code)
        if (
            cached is not None
            and cached[0] == today_iso
            and (now - cached[1]) < self.cache_ttl
        ):
            return cached[2]
        records = await self._fetch_range(code, today, today)
        record = next((item for item in records if item.date == today_iso), None)
        self._today_cache[code] = (today_iso, self._clock(), record)
        return record

    async def _past_segment(
        self, code: str, start: date, end: date
    ) -> dict[str, HistoryRecord]:
        if end < start:
            return {}
        covered, cached = self._past_segment_from_cache(code, start, end)
        if covered:
            return cached
        fetched = await self._fetch_range(code, start, end)
        self._store_past_segment(code, fetched, start, end)
        return {record.date: record for record in fetched}

    async def _get_range(
        self, code: str, start: date, end: date, label: str, today: date
    ) -> HistoryResult:
        if end > today:
            end = today
        records_by_date: dict[str, HistoryRecord] = {}
        if start <= end:
            past_end = min(end, today - timedelta(days=1))
            if start <= past_end:
                records_by_date.update(
                    await self._past_segment(code, start, past_end)
                )
            if end >= today:
                today_record = await self._today_record(code, today)
                if today_record is not None:
                    records_by_date[today_record.date] = today_record
        records = sorted(records_by_date.values(), key=lambda item: item.date)
        start_iso, end_iso = start.isoformat(), end.isoformat()
        records = [
            record for record in records if start_iso <= record.date <= end_iso
        ]
        return HistoryResult(
            currency_code=code,
            start_date=start_iso,
            end_date=end_iso,
            period_label=label,
            records=tuple(records),
        )

    async def _get_single_day(
        self, code: str, target: date, today: date
    ) -> HistoryResult:
        if target > today:
            raise HistoryError("不支持查询未来日期的历史牌价。")
        if target == today:
            today_record = await self._today_record(code, today)
            if today_record is not None:
                return HistoryResult(
                    currency_code=code,
                    start_date=target.isoformat(),
                    end_date=target.isoformat(),
                    period_label=target.isoformat(),
                    records=(today_record,),
                    single_date=target.isoformat(),
                    actual_date=today_record.date,
                )

        window_start = target - timedelta(days=7)
        records_by_date: dict[str, HistoryRecord] = {}
        past_end = min(target, today - timedelta(days=1))
        if window_start <= past_end:
            records_by_date.update(
                await self._past_segment(code, window_start, past_end)
            )
        window_records = sorted(
            (
                record
                for record in records_by_date.values()
                if record.date <= target.isoformat()
            ),
            key=lambda item: item.date,
            reverse=True,
        )
        if not window_records:
            raise HistoryError(
                f"目标日期 {target.isoformat()} 附近 7 天内暂无历史牌价记录。"
            )
        record = window_records[0]
        actual_date = record.date
        fallback_note = ""
        if actual_date != target.isoformat():
            fallback_note = (
                f"目标日期 {target.isoformat()} 休市，"
                f"已取最近有效发布日 {actual_date}"
            )
        return HistoryResult(
            currency_code=code,
            start_date=target.isoformat(),
            end_date=target.isoformat(),
            period_label=target.isoformat(),
            records=(record,),
            single_date=target.isoformat(),
            actual_date=actual_date,
            fallback_note=fallback_note,
        )

    async def get_history(
        self, code: str, query: HistoryTimeQuery
    ) -> HistoryResult:
        normalized = str(code or "").strip().upper()
        if not is_supported_history_code(normalized):
            raise HistoryError(unsupported_history_message(normalized))
        today = self._today()
        async with self._lock:
            if query.kind == "date":
                target = query.requested_date or query.start_date
                return await self._get_single_day(normalized, target, today)
            return await self._get_range(
                normalized,
                query.start_date,
                query.end_date,
                query.label,
                today,
            )

    # 兼容语义清晰的别名
    async def get_range(
        self, code: str, query: HistoryTimeQuery
    ) -> HistoryResult:
        return await self.get_history(code, query)

    async def get_single_day(
        self,
        code: str,
        target: date,
        *,
        today: date | None = None,
    ) -> HistoryResult:
        normalized = str(code or "").strip().upper()
        if not is_supported_history_code(normalized):
            raise HistoryError(unsupported_history_message(normalized))
        reference = today or self._today()
        async with self._lock:
            return await self._get_single_day(normalized, target, reference)


# ---------------------------------------------------------------------------
# 纯文字格式化与粒度对齐
# ---------------------------------------------------------------------------


def align_history_rows(
    records: Sequence[HistoryRecord], max_rows: int = 30
) -> tuple[list[HistoryRecord], str]:
    """限制展示行数：超过上限时按周聚合，仍超过再按月聚合。"""
    limit = max(1, int(max_rows))
    ordered = sorted(records, key=lambda item: item.date, reverse=True)
    if len(ordered) <= limit:
        return ordered, "day"

    def aggregate(rows: list[HistoryRecord], key_func: Callable[[str], Any]) -> list[HistoryRecord]:
        groups: dict[Any, list[HistoryRecord]] = {}
        for row in rows:
            groups.setdefault(key_func(row.date), []).append(row)
        representatives = [
            max(group, key=lambda item: item.date) for group in groups.values()
        ]
        representatives.sort(key=lambda item: item.date, reverse=True)
        return representatives

    weekly = aggregate(
        ordered,
        lambda date_text: tuple(date.fromisoformat(date_text).isocalendar()[:2]),
    )
    if len(weekly) <= limit:
        return weekly, "week"

    monthly = aggregate(ordered, lambda date_text: date_text[:7])
    if len(monthly) <= limit:
        return monthly, "month"

    return monthly[:limit], "month"


def format_history_single(
    record: HistoryRecord,
    code: str,
    *,
    fallback_note: str = "",
) -> str:
    label = currency_label(str(code or "").strip().upper())
    lines = [
        f"中国银行历史牌价 · {label}",
        f"日期：{record.date}",
        f"现汇买入价：{format_decimal(record.spot_buy)}",
        f"现汇卖出价：{format_decimal(record.spot_sell)}",
    ]
    if fallback_note:
        lines.append(fallback_note)
    lines.append(HISTORY_SOURCE_TEXT)
    return "\n".join(lines)


def format_history_range(
    records: Sequence[HistoryRecord],
    code: str,
    period_label: str,
    *,
    max_rows: int = 30,
) -> str:
    label = currency_label(str(code or "").strip().upper())
    title = f"中国银行历史牌价 · {label} · {period_label}"
    if not records:
        return "\n".join(
            [
                title,
                "所选时间范围内暂无历史牌价记录。",
                HISTORY_FOOTER_TEXT,
            ]
        )
    rows, granularity = align_history_rows(records, max_rows)
    if granularity == "week":
        title += " · 按周对齐"
    elif granularity == "month":
        title += " · 按月对齐"
    lines = [
        title,
        "日期        现汇买入   现汇卖出",
    ]
    for record in rows:
        buy = format_decimal(record.spot_buy)
        sell = format_decimal(record.spot_sell)
        lines.append(f"{record.date:<10}   {buy:>8}   {sell:>8}")
    lines.append(HISTORY_FOOTER_TEXT)
    return "\n".join(lines)


def format_history_result(result: HistoryResult, *, max_rows: int = 30) -> str:
    if result.is_single:
        record = result.records[0] if result.records else None
        if record is None:
            return "\n".join(
                [
                    f"中国银行历史牌价 · {currency_label(result.currency_code)}",
                    "暂无历史牌价记录。",
                    HISTORY_SOURCE_TEXT,
                ]
            )
        return format_history_single(
            record,
            result.currency_code,
            fallback_note=result.fallback_note,
        )
    return format_history_range(
        result.records,
        result.currency_code,
        result.period_label,
        max_rows=max_rows,
    )
