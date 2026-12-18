"""AstrBot 插件：中国银行外汇牌价查询（/fx 指令 + query_boc_fx LLM 工具）。"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger, star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.core.message import components as Comp
from astrbot.core.message.message_event_result import MessageChain

try:
    from .boc_client import (
        CNY_CODE,
        CURRENCIES,
        DEFAULT_CURRENCIES,
        BocFxClient,
        BocFxError,
        FxSnapshot,
        currency_label,
        format_conversion,
        format_currency_detail,
        format_rates_overview,
        format_stale_notice,
        resolve_currency,
        resolve_currency_code,
    )
    from .chart_renderer import ChartRenderer
    from .history_client import (
        HistoryClient,
        HistoryError,
        HistoryResult,
        HistoryTimeQuery,
        format_history_range,
        format_history_result,
        is_history_time_token,
        is_supported_history_code,
        parse_history_time,
        unsupported_history_message,
    )
except ImportError:  # pragma: no cover - 兼容直接导入方式
    from boc_client import (  # type: ignore[no-redef]
        CNY_CODE,
        CURRENCIES,
        DEFAULT_CURRENCIES,
        BocFxClient,
        BocFxError,
        FxSnapshot,
        currency_label,
        format_conversion,
        format_currency_detail,
        format_rates_overview,
        format_stale_notice,
        resolve_currency,
        resolve_currency_code,
    )
    from chart_renderer import (  # type: ignore[no-redef]
        ChartRenderer,
    )
    from history_client import (  # type: ignore[no-redef]
        HistoryClient,
        HistoryError,
        HistoryResult,
        HistoryTimeQuery,
        format_history_range,
        format_history_result,
        is_history_time_token,
        is_supported_history_code,
        parse_history_time,
        unsupported_history_message,
    )

TOOL_NAME = "query_boc_fx"
FULL_SCOPE = "全部 45 币种"
RESTRICTED_SCOPE = "仅常用币种列表"
DEFAULT_SCOPE = FULL_SCOPE

HELP_COMMANDS = frozenset({"help", "帮助", "-h", "--help", "?", "？"})
LIST_COMMANDS = frozenset({"list", "列表", "币种", "币种列表", "ls"})
HISTORY_MARKERS = frozenset({"历史", "走势", "历史牌价", "走势图", "history"})
SPOT_OUTPUT_MODES = ("仅图片", "仅文字", "文字 + 图片")
HISTORY_OUTPUT_MODES = ("仅图片", "仅文字", "自动（超行数出图）", "文字 + 图片")
CONVERT_OUTPUT_MODES = ("仅图片", "仅文字", "文字 + 图片")
HELP_OUTPUT_MODES = ("仅图片", "仅文字", "文字 + 图片")
DEFAULT_SPOT_OUTPUT_MODE = "仅图片"
DEFAULT_HISTORY_OUTPUT_MODE = "仅图片"
DEFAULT_CONVERT_OUTPUT_MODE = "仅图片"
DEFAULT_HELP_OUTPUT_MODE = "仅图片"
CARD_THEME_DARK = "深色金融"
CARD_THEME_LIGHT = "浅色简约"
DEFAULT_CARD_THEME = CARD_THEME_DARK
TEXT_FORCE_MARKERS = frozenset({"文字", "text"})
WEEK_AMOUNT_RE = re.compile(r"^(\d+)[wW]$")
FX_SWITCH_LEGACY_KEYS = {
    "overview": "allow_cmd_overview",
    "single": "allow_cmd_single",
    "multi": "allow_cmd_multi",
    "convert": "allow_cmd_convert",
    "list": "allow_cmd_list",
    "help": "allow_cmd_help",
    "history": "allow_cmd_history",
}
FX_SWITCH_LABELS = {
    "overview": "/fx 常用币种速览",
    "single": "/fx 单币种查询",
    "multi": "/fx 多币种查询",
    "convert": "/fx 金额换算",
    "list": "/fx list 币种列表",
    "help": "/fx help 使用说明",
    "history": "/fx 历史与走势",
}
CONNECTORS = frozenset(
    {"to", "in", "->", "→", "=>", "兑", "换", "换成", "换算", "转", "转成", "到"}
)
TOKEN_SPLIT_RE = re.compile(r"[\s,，、;；/|]+")
SLASH_DATE_RE = re.compile(r"(?<!\d)(\d{4})/(\d{1,2})/(\d{1,2})(?!\d)")
THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}(?:\D|$))")
AMOUNT_RE = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))(k|K|千|万|w|W)?$")
AMOUNT_UNIT_MULTIPLIERS: dict[str, Decimal] = {
    "k": Decimal(1000),
    "K": Decimal(1000),
    "千": Decimal(1000),
    "万": Decimal(10000),
    "w": Decimal(10000),
    "W": Decimal(10000),
}


@dataclass(frozen=True)
class FxReply:
    text: str = ""
    image_path: Path | None = None
    with_text: bool = False

HELP_TITLE = "中国银行外汇牌价查询 · 使用说明"
HELP_EMPTY_TEXT = (
    "中国银行外汇牌价查询 · 使用说明\n\n"
    "当前暂无可用的查询指令：指令开关均已被关闭，仅插件管理员可用。\n"
    "如需使用，请联系插件管理员调整「插件配置 → 指令开关」中的开关。"
)
HELP_SECTION_TEMPLATES: tuple[
    tuple[str, tuple[tuple[str, str, str], ...]], ...
] = (
    (
        "实时牌价查询",
        (
            ("overview", "{p}fx", "查看常用币种速览"),
            ("single", "{p}fx 日汇", "查看单个币种牌价"),
            ("multi", "{p}fx 日汇 美汇", "同时查看多个币种"),
            ("list", "{p}fx list", "查看当前可查询的币种"),
        ),
    ),
    (
        "历史牌价与走势",
        (
            (
                "history",
                "{p}fx 日汇 1w",
                "查看近 1 周历史牌价与走势（支持 3d/7d/1w/4w/1m/1y/2y）",
            ),
            (
                "history",
                "{p}fx 日汇 2026-12-01",
                "查看指定日期历史牌价（支持 12-01/昨天/前天）",
            ),
            (
                "history",
                "{p}fx 日汇 1m 文字",
                "尾部加「文字」可临时输出纯文本",
            ),
        ),
    ),
    (
        "现汇金额换算",
        (
            (
                "convert",
                "{p}fx 10000 日汇",
                "外币兑人民币（支持 1万 / 5万 / 2.5k / 1.5w）",
            ),
            ("convert", "{p}fx 500 人民币 日汇", "人民币购汇"),
            ("convert", "{p}fx 100 usd -> jpy", "外币交叉换算"),
        ),
    ),
)


def make_help_sections(
    prefix: str = "/", allowed: set[str] | None = None
) -> list[dict[str, Any]]:
    safe_prefix = prefix or "/"
    sections: list[dict[str, Any]] = []
    for title, items in HELP_SECTION_TEMPLATES:
        built: list[dict[str, str]] = []
        for switch_key, command_template, description in items:
            if allowed is not None and switch_key not in allowed:
                continue
            built.append(
                {
                    "command": command_template.format(p=safe_prefix),
                    "description": description,
                }
            )
        if built:
            sections.append({"title": title, "items": built})
    return sections


def build_help_text(sections: list[dict[str, Any]]) -> str:
    lines = [HELP_TITLE, ""]
    for section in sections:
        lines.append(f"【{section['title']}】")
        for item in section["items"]:
            command = str(item.get("command", ""))
            description = str(item.get("description", ""))
            lines.append(f"{command:<20}{description}")
        lines.append("")
    lines.append(
        "· 牌价单位为 100 外币兑人民币，数据来自中国银行官网，仅供参考，实际以银行成交为准。"
    )
    if any(section.get("title") == "历史牌价与走势" for section in sections):
        lines.append(
            "· 历史牌价与走势分析数据来自中国银行历史牌价（新浪财经归档），仅供参考。"
        )
    return "\n".join(lines).rstrip()


HELP_TEXT = build_help_text(make_help_sections("/"))


def normalize_args_text(text: str) -> str:
    """规范化用户输入：全角转半角、连接符转空格、去除金额千分位逗号。"""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    normalized = (
        normalized.replace("->", " ").replace("→", " ").replace("=>", " ")
    )
    return THOUSANDS_RE.sub("", normalized)


def parse_amount_token(token: str) -> Decimal | None:
    cleaned = str(token or "").strip().replace(",", "")
    match = AMOUNT_RE.match(cleaned)
    if not match:
        return None
    try:
        value = Decimal(match.group(1))
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    unit = match.group(2)
    if unit:
        value *= AMOUNT_UNIT_MULTIPLIERS[unit]
    return value


class Main(star.Star):
    def __init__(
        self,
        context: star.Context | None = None,
        config: AstrBotConfig | dict[str, Any] | None = None,
        *,
        data_dir: Path | str | None = None,
        history_cache_path: Path | str | None = None,
    ) -> None:
        super().__init__(context)
        self.config: dict[str, Any] = config if config is not None else {}
        self._client = BocFxClient()
        self._data_dir = Path(data_dir) if data_dir is not None else None
        if history_cache_path is not None:
            cache_path: Path | None = Path(history_cache_path)
        elif self._data_dir is not None:
            cache_path = self._data_dir / "history_cache.json"
        else:
            cache_path = None
        self._history = HistoryClient(cache_path=cache_path)
        charts_dir = (
            (self._data_dir / "charts") if self._data_dir is not None else None
        )
        self._renderer = ChartRenderer(charts_dir=charts_dir)

    # ------------------------------------------------------------------
    # 配置读取
    # ------------------------------------------------------------------

    def _config_value(
        self,
        group: str,
        group_key: str,
        legacy_key: str | None,
        default: Any,
    ) -> Any:
        getter = getattr(self.config, "get", None)
        if getter is None:
            return default
        group_config = getter(group, None)
        if group_config is not None and hasattr(group_config, "get"):
            sentinel = object()
            value = group_config.get(group_key, sentinel)
            if value is not sentinel:
                return default if value is None else value
        if legacy_key is None:
            return default
        value = getter(legacy_key, default)
        return default if value is None else value

    def _is_enabled(self) -> bool:
        return bool(self._config_value("basic", "enabled", "enabled", True))

    def _admin_only(self) -> bool:
        return bool(self._config_value("basic", "admin_only", "admin_only", False))

    def _allow_switch(self, key: str) -> bool:
        legacy_key = FX_SWITCH_LEGACY_KEYS[key]
        return bool(self._config_value("command_switches", key, legacy_key, True))

    def _include_cash_and_middle(self) -> bool:
        return bool(
            self._config_value(
                "data_and_display",
                "include_cash_and_middle",
                "include_cash_and_middle",
                False,
            )
        )

    def _fallback_to_cash(self) -> bool:
        return bool(
            self._config_value(
                "data_and_display",
                "fallback_to_cash_when_no_spot",
                "fallback_to_cash_when_no_spot",
                True,
            )
        )

    def _cache_ttl(self) -> int:
        raw = self._config_value(
            "network_and_cache", "cache_ttl_seconds", "cache_ttl_seconds", 60
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 60
        return max(0, value)

    def _request_timeout(self) -> int:
        raw = self._config_value(
            "network_and_cache",
            "request_timeout_seconds",
            "request_timeout_seconds",
            10,
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 10
        return min(120, max(1, value))

    def _plugin_admin_ids(self) -> set[str]:
        raw = self._config_value(
            "basic", "plugin_admin_ids", "plugin_admin_ids", []
        )
        if isinstance(raw, str):
            items: list[Any] = re.split(r"[\s,，;；]+", raw)
        elif isinstance(raw, (list, tuple, set)):
            items = list(raw)
        else:
            return set()
        ids: set[str] = set()
        for item in items:
            sender = str(item).strip()
            if sender:
                ids.add(sender)
        return ids

    def _default_currency_codes(self) -> list[str]:
        raw = self._config_value(
            "data_and_display",
            "default_currencies",
            "default_currencies",
            list(DEFAULT_CURRENCIES),
        )
        if isinstance(raw, str):
            raw_items: list[Any] = [
                part for part in re.split(r"[\s,，、;；]+", raw) if part.strip()
            ]
        elif isinstance(raw, (list, tuple, set)):
            raw_items = list(raw)
        else:
            raw_items = []
        codes: list[str] = []
        for item in raw_items:
            code = resolve_currency(str(item))
            if code and code != CNY_CODE and code not in codes:
                codes.append(code)
        if not codes:
            codes = list(DEFAULT_CURRENCIES)
        return codes

    def _scope_codes(self) -> list[str] | None:
        scope = str(
            self._config_value(
                "data_and_display",
                "currency_scope",
                "currency_scope",
                DEFAULT_SCOPE,
            )
        ).strip()
        if scope != RESTRICTED_SCOPE:
            return None
        return self._default_currency_codes()

    def _spot_output_mode(self) -> str:
        value = str(
            self._config_value(
                "data_and_display",
                "spot_output_mode",
                "spot_output_mode",
                DEFAULT_SPOT_OUTPUT_MODE,
            )
        ).strip()
        return value if value in SPOT_OUTPUT_MODES else DEFAULT_SPOT_OUTPUT_MODE

    def _history_output_mode(self) -> str:
        value = str(
            self._config_value(
                "data_and_display",
                "history_output_mode",
                "history_output_mode",
                DEFAULT_HISTORY_OUTPUT_MODE,
            )
        ).strip()
        return value if value in HISTORY_OUTPUT_MODES else DEFAULT_HISTORY_OUTPUT_MODE

    def _convert_output_mode(self) -> str:
        value = str(
            self._config_value(
                "data_and_display",
                "convert_output_mode",
                "convert_output_mode",
                DEFAULT_CONVERT_OUTPUT_MODE,
            )
        ).strip()
        return value if value in CONVERT_OUTPUT_MODES else DEFAULT_CONVERT_OUTPUT_MODE

    def _help_output_mode(self) -> str:
        value = str(
            self._config_value(
                "data_and_display",
                "help_output_mode",
                "help_output_mode",
                DEFAULT_HELP_OUTPUT_MODE,
            )
        ).strip()
        return value if value in HELP_OUTPUT_MODES else DEFAULT_HELP_OUTPUT_MODE

    def _card_theme(self) -> str:
        value = str(
            self._config_value(
                "data_and_display",
                "card_theme",
                "card_theme",
                DEFAULT_CARD_THEME,
            )
        ).strip()
        if value in {CARD_THEME_LIGHT, "light", "浅色"}:
            return "light"
        return "dark"

    def _history_max_text_rows(self) -> int:
        raw = self._config_value(
            "data_and_display",
            "history_max_text_rows",
            "history_max_text_rows",
            30,
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 30
        return min(1000, max(1, value))

    def _history_max_days(self) -> int:
        raw = self._config_value(
            "network_and_cache",
            "history_max_days",
            "history_max_days",
            730,
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 730
        return min(3650, max(7, value))

    def _enable_history_cache(self) -> bool:
        return bool(
            self._config_value(
                "network_and_cache",
                "enable_history_cache",
                "enable_history_cache",
                True,
            )
        )

    # ------------------------------------------------------------------
    # 权限与门禁
    # ------------------------------------------------------------------

    def _is_plugin_admin(self, event: AstrMessageEvent | None) -> bool:
        if event is None:
            return False
        try:
            if event.is_admin():
                return True
        except Exception:
            logger.debug("检查 AstrBot 管理员身份失败，回退到插件管理员白名单。")
        try:
            raw_sender = event.get_sender_id()
        except Exception:
            raw_sender = None
        sender_id = str(raw_sender).strip() if raw_sender is not None else ""
        if not sender_id:
            return False
        return sender_id in self._plugin_admin_ids()

    def _command_gate(self, event: AstrMessageEvent | None) -> str | None:
        if not self._is_enabled():
            return (
                "中国银行外汇牌价插件未启用。"
                "请在 AstrBot 插件配置中开启「启用插件总开关」后重试。"
            )
        if self._admin_only() and not self._is_plugin_admin(event):
            return "权限不足：当前仅限插件管理员使用 /fx。"
        return None

    def _fx_switch_denial(
        self, event: AstrMessageEvent | None, key: str
    ) -> str | None:
        if self._is_plugin_admin(event):
            return None
        if self._allow_switch(key):
            return None
        label = FX_SWITCH_LABELS[key]
        message = f"权限不足：当前未向普通用户开放「{label}」指令，仅插件管理员可用。"
        if key != "help" and self._allow_switch("help"):
            message += "\n发送 /fx help 查看当前可用的用法。"
        return message

    def _help_available(self, event: AstrMessageEvent | None) -> bool:
        if event is None:
            return True
        return self._is_plugin_admin(event) or self._allow_switch("help")

    def _list_available(self, event: AstrMessageEvent | None) -> bool:
        if event is None:
            return True
        return self._is_plugin_admin(event) or self._allow_switch("list")

    def _llm_tool_allowed(self, event: AstrMessageEvent | None) -> bool:
        if not self._is_enabled():
            return False
        if self._is_plugin_admin(event):
            return True
        return not self._admin_only()

    def _llm_gate(self, event: AstrMessageEvent | None) -> str | None:
        if not self._is_enabled():
            return "中国银行外汇牌价插件未启用，暂时无法查询牌价。"
        if self._is_plugin_admin(event):
            return None
        if self._admin_only():
            return "权限不足：当前仅限插件管理员使用外汇牌价查询工具。"
        return None

    @filter.on_llm_request()
    async def on_llm_request_guard(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """按插件启用状态、管理员配置与普通用户开关决定本轮是否暴露工具。"""
        if self._llm_tool_allowed(event):
            return
        func_tool = getattr(req, "func_tool", None)
        if func_tool is not None:
            req.func_tool.remove_tool("query_boc_fx")

    # ------------------------------------------------------------------
    # 数据获取
    # ------------------------------------------------------------------

    def _prepare_client(self) -> BocFxClient:
        self._client.timeout = float(self._request_timeout())
        self._client.cache_ttl = float(self._cache_ttl())
        return self._client

    def _prepare_history_client(self) -> HistoryClient:
        self._history.timeout = float(self._request_timeout())
        self._history.cache_ttl = float(self._cache_ttl())
        self._history.max_days = self._history_max_days()
        self._history.enable_cache = self._enable_history_cache()
        return self._history

    async def _fetch_snapshot_or_message(self) -> FxSnapshot | str:
        try:
            return await self._prepare_client().get_rates()
        except BocFxError as exc:
            logger.warning(f"获取中国银行外汇牌价失败：{exc}")
            return f"获取中国银行外汇牌价失败，请稍后重试。\n（{exc}）"

    def _append_stale_notice(self, text: str, snapshot: FxSnapshot) -> str:
        if snapshot.from_stale_cache:
            return f"{text}\n{format_stale_notice(snapshot.rates)}"
        return text

    # ------------------------------------------------------------------
    # 回复构造
    # ------------------------------------------------------------------

    def _unknown_currency_message(
        self, tokens: list[str], event: AstrMessageEvent | None = None
    ) -> str:
        names = "、".join(dict.fromkeys(token for token in tokens if token)) or "（空）"
        lines = [
            f"无法识别的币种：{names}。",
            "请使用中文名（如 日元、美元）、ISO 代码（如 JPY、USD）或常用简称（如 日汇、美汇）。",
        ]
        list_available = self._list_available(event)
        help_available = self._help_available(event)
        if list_available and help_available:
            lines.append("可发送 /fx list 查看支持的币种，或发送 /fx help 查看用法。")
        elif list_available:
            lines.append("可发送 /fx list 查看支持的币种。")
        elif help_available:
            lines.append("可发送 /fx help 查看用法。")
        return "\n".join(lines)

    def _scope_error(self, codes: list[str]) -> str | None:
        allowed = self._scope_codes()
        if allowed is None:
            return None
        allowed_set = set(allowed)
        blocked = [
            code for code in codes if code != CNY_CODE and code not in allowed_set
        ]
        if not blocked:
            return None
        blocked_labels = "、".join(currency_label(code) for code in blocked)
        allowed_labels = "、".join(currency_label(code) for code in allowed)
        return (
            f"币种 {blocked_labels} 不在当前可查询范围内。\n"
            f"当前插件配置仅允许查询常用币种：{allowed_labels}。\n"
            "如需查询更多币种，请在插件配置中将「可查询币种范围」改为「全部 45 币种」，"
            "或把该币种加入「默认常用币种列表」。"
        )

    def _build_currency_list(self, event: AstrMessageEvent | None = None) -> str:
        scope_codes = self._scope_codes()
        if scope_codes is None:
            codes = [info.code for info in CURRENCIES]
            lines = [f"中国银行外汇牌价 · 支持币种（共 {len(codes)} 种）"]
            examples: list[str] = []
            can_single = (
                event is None
                or self._is_plugin_admin(event)
                or self._allow_switch("single")
            )
            can_convert = (
                event is None
                or self._is_plugin_admin(event)
                or self._allow_switch("convert")
            )
            if can_single:
                examples.append("/fx 日汇")
            if can_convert:
                examples.append("/fx 100 美元 日元")
            base = "提示：查询时可使用中文名、ISO 代码或简称"
            if examples:
                base += f"（如 {'、'.join(examples)}）"
            if self._help_available(event):
                footer = f"{base}；发送 /fx help 查看完整用法。"
            else:
                footer = f"{base}。"
        else:
            codes = scope_codes
            lines = [
                f"中国银行外汇牌价 · 当前可查询币种（仅常用币种，共 {len(codes)} 种）"
            ]
            footer = (
                "提示：如需查询更多币种，请在插件配置中将「可查询币种范围」改为「全部 45 币种」，"
                "或把该币种加入「默认常用币种列表」。"
            )
        labels = [currency_label(code) for code in codes]
        per_line = 4
        for start in range(0, len(labels), per_line):
            lines.append("、".join(labels[start : start + per_line]))
        lines.append(footer)
        return "\n".join(lines)

    def _wake_prefix(self, event: AstrMessageEvent | None) -> str:
        try:
            context = getattr(self, "context", None)
            get_config = getattr(context, "get_config", None)
            if callable(get_config):
                umo = (
                    getattr(event, "unified_msg_origin", None)
                    if event is not None
                    else None
                )
                config = get_config(umo=umo) if umo else get_config()
                if config is not None:
                    if hasattr(config, "get"):
                        prefixes = config.get("wake_prefix")
                    else:
                        prefixes = getattr(config, "wake_prefix", None)
                    if isinstance(prefixes, str):
                        if prefixes.strip():
                            return prefixes.strip()
                    elif isinstance(prefixes, (list, tuple)):
                        for item in prefixes:
                            if isinstance(item, str) and item.strip():
                                return item.strip()
        except Exception:
            logger.debug("读取会话唤醒前缀失败，回退默认前缀。")
        return "/"

    def _help_allowed_switches(
        self, event: AstrMessageEvent | None
    ) -> set[str] | None:
        if self._is_plugin_admin(event):
            return None
        return {
            key
            for key in (
                "overview",
                "single",
                "multi",
                "convert",
                "list",
                "history",
            )
            if self._allow_switch(key)
        }

    def _help_sections(self, event: AstrMessageEvent | None) -> list[dict[str, Any]]:
        return make_help_sections(
            self._wake_prefix(event), self._help_allowed_switches(event)
        )

    def _normal_user_help_text(
        self, event: AstrMessageEvent | None = None
    ) -> str:
        sections = self._help_sections(event)
        if not sections:
            return HELP_EMPTY_TEXT
        return build_help_text(sections)

    def _help_text_for(self, event: AstrMessageEvent | None = None) -> str:
        sections = self._help_sections(event)
        if not sections:
            return HELP_EMPTY_TEXT
        return build_help_text(sections)

    async def _reply_help(
        self, event: AstrMessageEvent, *, force_text: bool = False
    ) -> str | FxReply:
        sections = self._help_sections(event)
        if not sections:
            return HELP_EMPTY_TEXT
        text = build_help_text(sections)
        mode = "仅文字" if force_text else self._help_output_mode()
        if mode == "仅文字":
            return text
        prefix = self._wake_prefix(event)
        if self._is_plugin_admin(event):
            subtitle = f"命令前缀：{prefix}　·　插件管理员完整用法"
        else:
            subtitle = f"命令前缀：{prefix}　·　仅展示当前已开启的指令"
        footer = (
            "牌价数据仅供参考，实际成交以中国银行各渠道为准；历史牌价来自新浪财经归档"
        )

        def render() -> Path:
            return self._renderer.render_help_card(
                sections,
                title=HELP_TITLE,
                subtitle=subtitle,
                footer=footer,
                theme=self._card_theme(),
            )

        return await self._render_or_text(text, render, mode)

    async def _render_or_text(
        self,
        text: str,
        render: Callable[[], Path],
        mode: str,
    ) -> str | FxReply:
        if mode == "仅文字":
            return text
        try:
            path = await asyncio.to_thread(render)
        except Exception as exc:
            logger.warning(f"生成本地牌价图片失败，已自动降级为纯文字：{exc}")
            return text
        if mode == "文字 + 图片":
            return FxReply(text=text, image_path=path, with_text=True)
        return FxReply(text=text, image_path=path, with_text=False)

    async def _deliver_llm_reply(
        self, event: AstrMessageEvent, reply: str | FxReply
    ) -> str:
        if isinstance(reply, str):
            return reply
        if reply.image_path is None:
            return reply.text
        send = getattr(event, "send", None)
        if not callable(send):
            logger.warning(
                "当前事件不支持 send，无法直接发送外汇牌价图片，已降级为纯文字返回。"
            )
            return reply.text
        try:
            await send(MessageChain().file_image(str(reply.image_path)))
        except Exception as exc:
            logger.warning(
                f"向当前会话发送外汇牌价图片失败，已降级为纯文字返回：{exc}"
            )
            return reply.text
        return (
            f"{reply.text}\n\n注：对应的外汇牌价图片已直接发送到当前会话，"
            "无需重复发图，也无需逐行重抄表格，结合关键信息自然简短回应即可。"
        )

    async def _reply_default_overview(
        self, *, output_mode: str = "仅文字"
    ) -> str | FxReply:
        snapshot = await self._fetch_snapshot_or_message()
        if isinstance(snapshot, str):
            return snapshot
        codes = self._default_currency_codes()
        title = "中国银行外汇牌价 · 常用币种速览"
        text = format_rates_overview(
            snapshot.rates,
            codes,
            title=title,
            include_cash_and_middle=self._include_cash_and_middle(),
            fallback_to_cash_when_no_spot=self._fallback_to_cash(),
        )
        text = self._append_stale_notice(text, snapshot)
        if output_mode == "仅文字":
            return text

        def render() -> Path:
            return self._renderer.render_spot_overview_card(
                snapshot.rates,
                codes,
                title,
                include_cash_and_middle=self._include_cash_and_middle(),
                fallback_to_cash_when_no_spot=self._fallback_to_cash(),
                from_stale_cache=snapshot.from_stale_cache,
                stale_notice=(
                    format_stale_notice(snapshot.rates)
                    if snapshot.from_stale_cache
                    else ""
                ),
                theme=self._card_theme(),
            )

        return await self._render_or_text(text, render, output_mode)

    async def _reply_query_tokens(
        self,
        tokens: list[str],
        *,
        title: str,
        event: AstrMessageEvent | None = None,
        output_mode: str = "仅文字",
    ) -> str | FxReply:
        snapshot = await self._fetch_snapshot_or_message()
        if isinstance(snapshot, str):
            return snapshot
        rates = snapshot.rates
        codes: list[str] = []
        unknown: list[str] = []
        cny_requested = False
        for token in tokens:
            code = resolve_currency(token, rates)
            if code is None:
                unknown.append(token)
            elif code == CNY_CODE:
                cny_requested = True
            elif code not in codes:
                codes.append(code)
        if unknown:
            return self._unknown_currency_message(unknown, event)
        if cny_requested:
            message = "人民币（CNY）无需查询中行外汇牌价。"
            if (
                event is None
                or self._is_plugin_admin(event)
                or self._allow_switch("convert")
            ):
                message += "如需换算，请写明金额与目标币种，例如：/fx 500 人民币 日汇。"
            return message
        scope_error = self._scope_error(codes)
        if scope_error is not None:
            return scope_error
        missing = [code for code in codes if code not in rates]
        if missing:
            labels = "、".join(currency_label(code, rates) for code in missing)
            return f"中行最新牌价中暂未找到：{labels}，请稍后重试。"
        if not codes:
            return self._unknown_currency_message(tokens, event)
        if len(codes) == 1:
            text = format_currency_detail(
                rates[codes[0]],
                include_cash_and_middle=self._include_cash_and_middle(),
                fallback_to_cash_when_no_spot=self._fallback_to_cash(),
            )
        else:
            text = format_rates_overview(
                rates,
                codes,
                title=title,
                include_cash_and_middle=self._include_cash_and_middle(),
                fallback_to_cash_when_no_spot=self._fallback_to_cash(),
            )
        text = self._append_stale_notice(text, snapshot)
        if output_mode == "仅文字":
            return text
        stale_notice = (
            format_stale_notice(snapshot.rates)
            if snapshot.from_stale_cache
            else ""
        )
        if len(codes) == 1:
            rate = rates[codes[0]]

            def render_single() -> Path:
                return self._renderer.render_spot_single_card(
                    rate,
                    include_cash_and_middle=self._include_cash_and_middle(),
                    fallback_to_cash_when_no_spot=self._fallback_to_cash(),
                    from_stale_cache=snapshot.from_stale_cache,
                    stale_notice=stale_notice,
                    theme=self._card_theme(),
                )

            return await self._render_or_text(text, render_single, output_mode)

        def render_overview() -> Path:
            return self._renderer.render_spot_overview_card(
                rates,
                codes,
                title,
                include_cash_and_middle=self._include_cash_and_middle(),
                fallback_to_cash_when_no_spot=self._fallback_to_cash(),
                from_stale_cache=snapshot.from_stale_cache,
                stale_notice=stale_notice,
                theme=self._card_theme(),
            )

        return await self._render_or_text(text, render_overview, output_mode)

    async def _reply_conversion(
        self,
        amount: Decimal,
        source_token: str,
        target_token: str | None,
        *,
        event: AstrMessageEvent | None = None,
        output_mode: str = "仅文字",
    ) -> str | FxReply:
        snapshot = await self._fetch_snapshot_or_message()
        if isinstance(snapshot, str):
            return snapshot
        rates = snapshot.rates
        source_code = resolve_currency(source_token, rates)
        if source_code is None:
            return self._unknown_currency_message([source_token], event)
        if target_token is None:
            target_code = CNY_CODE
        else:
            target_code = resolve_currency(target_token, rates)
            if target_code is None:
                return self._unknown_currency_message([target_token], event)
        scope_error = self._scope_error(
            [code for code in (source_code, target_code) if code != CNY_CODE]
        )
        if scope_error is not None:
            return scope_error
        if source_code == CNY_CODE and target_code == CNY_CODE:
            return "源币种和目标币种都是人民币，无需换算。"
        for code in (source_code, target_code):
            if code != CNY_CODE and code not in rates:
                return f"中行最新牌价中暂未找到 {currency_label(code, rates)}，无法换算。"
        try:
            text = format_conversion(
                amount,
                source_code,
                target_code,
                rates,
                fallback_to_cash_when_no_spot=self._fallback_to_cash(),
            )
        except BocFxError as exc:
            return str(exc)
        text = self._append_stale_notice(text, snapshot)
        if output_mode == "仅文字" or source_code == target_code:
            return text
        stale_notice = (
            format_stale_notice(snapshot.rates)
            if snapshot.from_stale_cache
            else ""
        )

        def render() -> Path:
            return self._renderer.render_conversion_card(
                amount,
                source_code,
                target_code,
                rates,
                fallback_to_cash_when_no_spot=self._fallback_to_cash(),
                from_stale_cache=snapshot.from_stale_cache,
                stale_notice=stale_notice,
                theme=self._card_theme(),
            )

        return await self._render_or_text(text, render, output_mode)

    # ------------------------------------------------------------------
    # /fx 指令
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_command_args(message: str) -> str:
        text = normalize_args_text(str(message or "").strip())
        text = text.lstrip("/").strip()
        if text[:2].lower() == "fx":
            rest = text[2:]
            if not rest or rest[0].isspace() or rest[0] == "/":
                text = rest.strip()
        return text.lstrip("/").strip()

    @staticmethod
    def _split_tokens(text: str) -> list[str]:
        normalized = normalize_args_text(text)
        normalized = SLASH_DATE_RE.sub(r"\1-\2-\3", normalized)
        return [part for part in TOKEN_SPLIT_RE.split(normalized) if part]

    def _help_hint_clause(self, event: AstrMessageEvent) -> str:
        if self._help_available(event):
            return "发送 /fx help 查看当前可用的用法。"
        return ""

    def _resolve_history_code(
        self, token: str, event: AstrMessageEvent | None = None
    ) -> tuple[str | None, str | None]:
        code = resolve_currency_code(token)
        if code is None:
            return None, self._unknown_currency_message([token], event)
        if code == CNY_CODE:
            return None, "人民币（CNY）暂无中行历史外汇牌价，请指定外币币种。"
        if not is_supported_history_code(code):
            return None, unsupported_history_message(code)
        scope_error = self._scope_error([code])
        if scope_error is not None:
            return None, scope_error
        return code, None

    async def _fetch_history_or_message(
        self, code: str, query: HistoryTimeQuery
    ) -> HistoryResult | str:
        try:
            return await self._prepare_history_client().get_history(code, query)
        except HistoryError as exc:
            logger.warning(f"获取中国银行历史牌价失败：{exc}")
            return str(exc)

    async def _reply_history(
        self,
        event: AstrMessageEvent | None,
        code: str,
        query: HistoryTimeQuery,
        *,
        output_mode: str | None = None,
    ) -> str | FxReply:
        result = await self._fetch_history_or_message(code, query)
        if isinstance(result, str):
            return result
        max_rows = self._history_max_text_rows()
        if result.is_single or len(result.records) < 2:
            return format_history_result(result, max_rows=max_rows)
        text = format_history_range(
            result.records,
            code,
            result.period_label,
            max_rows=max_rows,
        )
        mode = output_mode if output_mode is not None else self._history_output_mode()
        if mode == "仅文字":
            return text
        if mode == "自动（超行数出图）" and len(result.records) <= max_rows:
            return text
        image_mode = "文字 + 图片" if mode == "文字 + 图片" else "仅图片"

        def render() -> Path:
            return self._renderer.render_history_chart(
                result.records,
                currency_label(code),
                result.period_label,
                theme=self._card_theme(),
            )

        return await self._render_or_text(text, render, image_mode)

    def _week_token_is_amount(self, tokens: list[str], token: str) -> bool:
        match = WEEK_AMOUNT_RE.match(str(token or ""))
        if match is None:
            return False
        weeks = int(match.group(1))
        if weeks <= 0:
            return False
        max_weeks = max(1, self._history_max_days() // 7)
        if weeks > max_weeks:
            return True
        others = [item for item in tokens if item != token]
        if any(resolve_currency_code(item) == CNY_CODE for item in others):
            return True
        currency_tokens = [
            item for item in others if resolve_currency_code(item) is not None
        ]
        return len(currency_tokens) >= 2

    async def _try_history_command(
        self,
        event: AstrMessageEvent,
        tokens: list[str],
        *,
        force_text: bool = False,
    ) -> str | FxReply | None:
        amount_week_tokens = {
            token
            for token in tokens
            if self._week_token_is_amount(tokens, token)
        }
        time_tokens = [
            token
            for token in tokens
            if is_history_time_token(token) and token not in amount_week_tokens
        ]
        has_marker = any(token.lower() in HISTORY_MARKERS for token in tokens)
        if not has_marker and not time_tokens:
            return None
        denied = self._fx_switch_denial(event, "history")
        if denied is not None:
            return denied
        if has_marker and not time_tokens:
            return (
                "历史查询需要指定时间范围或日期，例如：/fx 日汇 1w、"
                "/fx 日汇 2026-12-01、/fx 历史 日汇 1w。"
            )
        if len(time_tokens) > 1:
            return "一次只能指定一个历史时间范围或日期，例如：/fx 日汇 1w。"
        time_token = time_tokens[0]
        remaining = [
            token
            for token in tokens
            if token.lower() not in HISTORY_MARKERS
            and token not in time_tokens
            and token not in amount_week_tokens
        ]
        if not remaining:
            return "请指定要查询历史的币种，例如：/fx 日汇 1w。"
        if len(remaining) > 1:
            return "历史牌价一次只能查询一个币种，例如：/fx 日汇 1w。"
        code, error = self._resolve_history_code(remaining[0], event)
        if error is not None:
            return error
        assert code is not None
        try:
            query = parse_history_time(
                time_token,
                today=self._history.current_date(),
                max_days=self._history_max_days(),
            )
        except HistoryError as exc:
            return str(exc)
        return await self._reply_history(
            event,
            code,
            query,
            output_mode="仅文字" if force_text else None,
        )

    async def _handle_fx_command(self, event: AstrMessageEvent) -> str | FxReply:
        gate = self._command_gate(event)
        if gate is not None:
            return gate
        args_text = self._extract_command_args(event.get_message_str())
        raw_tokens = self._split_tokens(args_text) if args_text else []
        force_text = False
        if raw_tokens and raw_tokens[-1].lower() in TEXT_FORCE_MARKERS:
            raw_tokens = raw_tokens[:-1]
            force_text = True
        if not raw_tokens:
            denied = self._fx_switch_denial(event, "overview")
            if denied is not None:
                return denied
            return await self._reply_default_overview(
                output_mode="仅文字" if force_text else self._spot_output_mode()
            )

        first = raw_tokens[0].lower()
        if first in HELP_COMMANDS:
            denied = self._fx_switch_denial(event, "help")
            if denied is not None:
                return denied
            return await self._reply_help(event, force_text=force_text)
        if first in LIST_COMMANDS:
            denied = self._fx_switch_denial(event, "list")
            if denied is not None:
                return denied
            return self._build_currency_list(event)

        tokens = [
            token for token in raw_tokens if token.lower() not in CONNECTORS
        ]
        if not tokens:
            hint = self._help_hint_clause(event)
            return (
                "无法识别参数。"
                + hint
                + "例如：/fx 日汇、/fx 10000 日汇、/fx 500 人民币 日汇。"
            )

        history_reply = await self._try_history_command(
            event, tokens, force_text=force_text
        )
        if history_reply is not None:
            return history_reply

        convert_mode = "仅文字" if force_text else self._convert_output_mode()
        spot_mode = "仅文字" if force_text else self._spot_output_mode()
        numeric: list[tuple[int, Decimal]] = []
        for index, token in enumerate(tokens):
            value = parse_amount_token(token)
            if value is not None:
                numeric.append((index, value))
        if numeric:
            denied = self._fx_switch_denial(event, "convert")
            if denied is not None:
                return denied
        if len(numeric) > 1:
            return (
                "参数中出现了多个金额，无法识别。请只写一个金额，例如：/fx 10000 日汇。"
                + self._help_hint_clause(event)
            )
        if len(numeric) == 1:
            amount_index, amount = numeric[0]
            if amount <= 0:
                return "金额必须大于 0，例如：/fx 10000 日汇。"
            rest = [
                token for index, token in enumerate(tokens) if index != amount_index
            ]
            if not rest:
                return (
                    "请指定要换算的币种，例如：/fx 10000 日汇、/fx 500 人民币 日汇、"
                    "/fx 100 美元 日元。"
                    + self._help_hint_clause(event)
                )
            if len(rest) > 2:
                return (
                    "参数过多，无法识别。换算格式为 /fx 金额 [源币种] [目标币种]，例如："
                    "/fx 10000 日汇、/fx 500 人民币 日汇、/fx 100 美元 日元。"
                    + self._help_hint_clause(event)
                )
            if len(rest) == 1:
                if resolve_currency_code(rest[0]) == CNY_CODE:
                    return (
                        "人民币（CNY）无需换算，请指定要兑换的外币，"
                        "例如：/fx 500 人民币 日汇。"
                    )
                return await self._reply_conversion(
                    amount,
                    rest[0],
                    None,
                    event=event,
                    output_mode=convert_mode,
                )
            return await self._reply_conversion(
                amount,
                rest[0],
                rest[1],
                event=event,
                output_mode=convert_mode,
            )

        denied = self._fx_switch_denial(
            event, "single" if len(tokens) == 1 else "multi"
        )
        if denied is not None:
            return denied
        return await self._reply_query_tokens(
            tokens,
            title="中国银行外汇牌价 · 多币种速览",
            event=event,
            output_mode=spot_mode,
        )

    def _build_event_result(self, event: AstrMessageEvent, reply: FxReply):
        if reply.image_path is None:
            return event.plain_result(reply.text)
        if not reply.with_text:
            return event.image_result(str(reply.image_path))
        try:
            components = [
                Comp.Plain(reply.text),
                Comp.Image.fromFileSystem(str(reply.image_path)),
            ]
        except Exception as exc:
            logger.warning(f"构建图文消息失败，已自动降级为纯文字：{exc}")
            return event.plain_result(reply.text)
        return event.chain_result(components)

    @filter.command("fx")
    async def fx(self, event: AstrMessageEvent):
        """中国银行外汇牌价查询与换算（/fx）。"""
        reply = await self._handle_fx_command(event)
        if isinstance(reply, FxReply):
            return self._build_event_result(event, reply)
        return event.plain_result(reply)

    # ------------------------------------------------------------------
    # LLM 工具
    # ------------------------------------------------------------------

    @staticmethod
    def _coerce_tool_amount(value: Any) -> Decimal:
        if value is None or value == "" or value is False:
            return Decimal(0)
        if isinstance(value, bool):
            raise ValueError("金额格式不正确，请提供大于 0 的数字。")
        if isinstance(value, str):
            text = unicodedata.normalize("NFKC", value).strip().replace(",", "")
            if not text:
                return Decimal(0)
            try:
                amount = Decimal(text)
            except InvalidOperation as exc:
                raise ValueError("金额格式不正确，请提供大于 0 的数字。") from exc
        else:
            try:
                amount = Decimal(str(value))
            except (InvalidOperation, ValueError) as exc:
                raise ValueError("金额格式不正确，请提供大于 0 的数字。") from exc
        if not amount.is_finite():
            raise ValueError("金额格式不正确，请提供大于 0 的数字。")
        if amount < 0:
            raise ValueError("金额必须大于 0。")
        return amount

    @staticmethod
    def _same_currency_token(left: str, right: str) -> bool:
        left_code = resolve_currency_code(left)
        right_code = resolve_currency_code(right)
        if left_code is not None or right_code is not None:
            return left_code == right_code
        return str(left).strip().upper() == str(right).strip().upper()

    def _plan_tool_conversion(
        self,
        tokens: list[str],
        from_token: str,
        to_token: str,
    ) -> tuple[str, str | None] | str:
        if from_token:
            source = from_token
            if to_token:
                return source, to_token
            if not tokens:
                return source, None
            if len(tokens) == 1:
                if self._same_currency_token(tokens[0], source):
                    return source, None
                return source, tokens[0]
            if self._same_currency_token(tokens[0], source):
                return source, tokens[1]
            return source, tokens[0]
        if to_token:
            if len(tokens) == 1:
                return tokens[0], to_token
            return CNY_CODE, to_token
        if not tokens:
            return (
                "换算需要指定币种，例如 currencies=\"日元\" 表示日元兑人民币，"
                "或提供 from_currency 与 to_currency。"
            )
        if len(tokens) == 1:
            return tokens[0], None
        if len(tokens) == 2:
            return tokens[0], tokens[1]
        return (
            "币种参数过多，无法确定换算的源币种和目标币种。"
            "请使用 from_currency 和 to_currency 指定。"
        )

    async def _llm_history_reply(
        self,
        event: AstrMessageEvent,
        tokens: list[str],
        from_token: str,
        amount_value: Decimal,
        period_text: str,
        date_text: str,
    ) -> str | FxReply:
        if amount_value > 0:
            return "历史牌价查询不支持金额换算，请仅指定币种与 period 或 date。"
        if period_text and date_text:
            return "period 与 date 只能提供一个。"
        if len(tokens) > 1:
            return "历史查询一次只能指定一个币种。"
        currency_token = tokens[0] if tokens else from_token
        if not currency_token:
            return "历史查询需要指定一个币种，例如 currencies=\"日元\", period=\"1w\"。"
        code, error = self._resolve_history_code(currency_token, None)
        if error is not None:
            return error
        assert code is not None
        time_token = period_text or date_text
        try:
            query = parse_history_time(
                time_token,
                today=self._history.current_date(),
                max_days=self._history_max_days(),
            )
        except HistoryError as exc:
            return str(exc)
        return await self._reply_history(event, code, query)

    @filter.llm_tool(name="query_boc_fx")
    async def query_boc_fx(
        self,
        event: AstrMessageEvent,
        currencies: str = "",
        amount: float = 0,
        from_currency: str = "",
        to_currency: str = "",
        period: str = "",
        date: str = "",
    ) -> str:
        """查询中国银行官方实时或历史外汇牌价，或按现汇买入价/卖出价换算人民币与外币金额。仅在用户询问外汇牌价、汇率、历史牌价或换汇金额时调用。

        Args:
            currencies(string): 要查询或换算的币种，可用中文名、ISO 代码或简称，多个用空格、逗号或顿号分隔，例如 "日元,美元"、"日汇 美汇"；查询牌价时留空表示查看默认常用币种
            amount(number): 换算金额；0 表示只查牌价不换算；大于 0 时进行换算
            from_currency(string): 换算的源币种，例如 "日元"、"USD"、"人民币"；留空时从 currencies 推断（单个币种时默认折算为人民币）
            to_currency(string): 换算的目标币种；留空表示折算为人民币（外币金额会同时给出结汇可得与购汇需要）
            period(string): 历史查询时间跨度，例如 "1w"、"1m"、"30d"、"1y"；留空表示不查询历史区间
            date(string): 历史查询日期，例如 "2026-12-01"、"昨天"；留空表示不查询历史单日
        """
        gate = self._llm_gate(event)
        if gate is not None:
            return gate

        try:
            amount_value = self._coerce_tool_amount(amount)
        except ValueError as exc:
            return str(exc)

        tokens = self._split_tokens(str(currencies or ""))
        tokens = [
            token for token in tokens if token.lower() not in CONNECTORS
        ]
        from_token = str(from_currency or "").strip()
        to_token = str(to_currency or "").strip()

        period_text = str(period or "").strip()
        date_text = str(date or "").strip()
        if period_text or date_text:
            history_reply = await self._llm_history_reply(
                event,
                tokens,
                from_token,
                amount_value,
                period_text,
                date_text,
            )
            return await self._deliver_llm_reply(event, history_reply)

        if amount_value == 0:
            numeric: list[tuple[int, Decimal]] = []
            for index, token in enumerate(tokens):
                value = parse_amount_token(token)
                if value is not None:
                    numeric.append((index, value))
            if len(numeric) > 1:
                return "参数中出现了多个金额，无法识别。请只提供一个换算金额。"
            if len(numeric) == 1:
                index, value = numeric[0]
                if value <= 0:
                    return "金额必须大于 0。"
                tokens.pop(index)
                amount_value = value

        if (from_token or to_token) and amount_value <= 0:
            return "换算需要提供大于 0 的金额 amount。"

        if amount_value > 0:
            plan = self._plan_tool_conversion(tokens, from_token, to_token)
            if isinstance(plan, str):
                return plan
            source_token, target_token = plan
            reply = await self._reply_conversion(
                amount_value,
                source_token,
                target_token,
                output_mode=self._convert_output_mode(),
            )
            return await self._deliver_llm_reply(event, reply)

        if tokens:
            reply = await self._reply_query_tokens(
                tokens,
                title="中国银行外汇牌价 · 多币种速览",
                output_mode=self._spot_output_mode(),
            )
            return await self._deliver_llm_reply(event, reply)
        reply = await self._reply_default_overview(
            output_mode=self._spot_output_mode()
        )
        return await self._deliver_llm_reply(event, reply)
