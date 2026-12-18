"""AstrBot 插件：中国银行外汇牌价查询（/fx 指令 + query_boc_fx LLM 工具）。"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any

from astrbot.api import AstrBotConfig, logger, star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest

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

TOOL_NAME = "query_boc_fx"
FULL_SCOPE = "全部 45 币种"
RESTRICTED_SCOPE = "仅常用币种列表"
DEFAULT_SCOPE = FULL_SCOPE

HELP_COMMANDS = frozenset({"help", "帮助", "-h", "--help", "?", "？"})
LIST_COMMANDS = frozenset({"list", "列表", "币种", "币种列表", "ls"})
FX_SWITCH_LABELS = {
    "allow_cmd_overview": "/fx 常用币种速览",
    "allow_cmd_single": "/fx 单币种查询",
    "allow_cmd_multi": "/fx 多币种查询",
    "allow_cmd_convert": "/fx 金额换算",
    "allow_cmd_list": "/fx list 币种列表",
    "allow_cmd_help": "/fx help 使用说明",
}
CONNECTORS = frozenset(
    {"to", "in", "->", "→", "=>", "兑", "换", "换成", "换算", "转", "转成", "到"}
)
TOKEN_SPLIT_RE = re.compile(r"[\s,，、;；/|]+")
THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}(?:\D|$))")
AMOUNT_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")

HELP_TEXT = """中国银行外汇牌价查询 · 使用说明

【查询牌价】
/fx                查看常用币种速览
/fx 日汇            查看单个币种牌价
/fx 日汇 美汇       同时查看多个币种
/fx list           查看当前可查询的币种

【金额换算】
/fx 10000 日汇          日元兑人民币：同时给出结汇可得与购汇需要
/fx 500 人民币 日汇      人民币购汇：按现汇卖出价计算可购得的外币
/fx 100 美元 日元        外币交叉换算：先按美元现汇买入价折人民币，再按日元现汇卖出价折日元
/fx 500 cny to jpy      支持 to / -> 连接，例如 /fx 100 usd -> jpy

【常用简称】
日汇=日元  美汇=美元  欧汇=欧元  港汇=港币  英汇=英镑  澳汇=澳大利亚元
加汇=加拿大元  新汇/坡汇=新加坡元  纽汇=新西兰元  泰汇=泰国铢  韩汇=韩国元
瑞汇=瑞士法郎  台汇=新台币  马汇=林吉特  越汇=越南盾  印汇=印度卢比
俄汇=卢布  菲汇=菲律宾比索
也可以直接使用中文名（日元、美元、欧元等）或 ISO 代码（JPY、USD、EUR 等）。

【说明】
· 牌价单位为 100 外币兑人民币，数据来自中国银行官网，仅供参考，实际以银行成交为准。
· 发送 /fx list 可查看当前配置下支持的全部币种。
· 历史牌价与走势分析将在后续版本提供。"""


def normalize_args_text(text: str) -> str:
    """规范化用户输入：全角转半角、连接符转空格、去除金额千分位逗号。"""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    normalized = (
        normalized.replace("->", " ").replace("→", " ").replace("=>", " ")
    )
    return THOUSANDS_RE.sub("", normalized)


def parse_amount_token(token: str) -> Decimal | None:
    cleaned = str(token or "").strip().replace(",", "")
    if not AMOUNT_RE.match(cleaned):
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    return value


class Main(star.Star):
    def __init__(
        self,
        context: star.Context | None = None,
        config: AstrBotConfig | dict[str, Any] | None = None,
    ) -> None:
        super().__init__(context)
        self.config: dict[str, Any] = config if config is not None else {}
        self._client = BocFxClient()

    # ------------------------------------------------------------------
    # 配置读取
    # ------------------------------------------------------------------

    def _config_value(self, key: str, default: Any) -> Any:
        getter = getattr(self.config, "get", None)
        if getter is None:
            return default
        value = getter(key, default)
        return default if value is None else value

    def _is_enabled(self) -> bool:
        return bool(self._config_value("enabled", True))

    def _admin_only(self) -> bool:
        return bool(self._config_value("admin_only", False))

    def _allow_switch(self, key: str) -> bool:
        return bool(self._config_value(key, True))

    def _include_cash_and_middle(self) -> bool:
        return bool(self._config_value("include_cash_and_middle", False))

    def _fallback_to_cash(self) -> bool:
        return bool(self._config_value("fallback_to_cash_when_no_spot", True))

    def _cache_ttl(self) -> int:
        raw = self._config_value("cache_ttl_seconds", 60)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 60
        return max(0, value)

    def _request_timeout(self) -> int:
        raw = self._config_value("request_timeout_seconds", 10)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 10
        return min(120, max(1, value))

    def _plugin_admin_ids(self) -> set[str]:
        raw = self._config_value("plugin_admin_ids", [])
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
        raw = self._config_value("default_currencies", list(DEFAULT_CURRENCIES))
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
        scope = str(self._config_value("currency_scope", DEFAULT_SCOPE)).strip()
        if scope != RESTRICTED_SCOPE:
            return None
        return self._default_currency_codes()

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
        if key != "allow_cmd_help" and self._allow_switch("allow_cmd_help"):
            message += "\n发送 /fx help 查看当前可用的用法。"
        return message

    def _help_available(self, event: AstrMessageEvent | None) -> bool:
        if event is None:
            return True
        return self._is_plugin_admin(event) or self._allow_switch("allow_cmd_help")

    def _list_available(self, event: AstrMessageEvent | None) -> bool:
        if event is None:
            return True
        return self._is_plugin_admin(event) or self._allow_switch("allow_cmd_list")

    def _llm_tool_allowed(self, event: AstrMessageEvent | None) -> bool:
        if not self._is_enabled():
            return False
        if self._is_plugin_admin(event):
            return True
        if self._admin_only():
            return False
        return self._allow_switch("allow_llm_tool")

    def _llm_gate(self, event: AstrMessageEvent | None) -> str | None:
        if not self._is_enabled():
            return "中国银行外汇牌价插件未启用，暂时无法查询牌价。"
        if self._is_plugin_admin(event):
            return None
        if self._admin_only():
            return "权限不足：当前仅限插件管理员使用外汇牌价查询工具。"
        if not self._allow_switch("allow_llm_tool"):
            return "权限不足：当前未向普通用户开放外汇牌价查询工具，仅插件管理员可用。"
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
                or self._allow_switch("allow_cmd_single")
            )
            can_convert = (
                event is None
                or self._is_plugin_admin(event)
                or self._allow_switch("allow_cmd_convert")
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

    def _normal_user_help_text(self) -> str:
        overview = self._allow_switch("allow_cmd_overview")
        single = self._allow_switch("allow_cmd_single")
        multi = self._allow_switch("allow_cmd_multi")
        convert = self._allow_switch("allow_cmd_convert")
        list_cmd = self._allow_switch("allow_cmd_list")
        if not any((overview, single, multi, convert, list_cmd)):
            return (
                "中国银行外汇牌价查询 · 使用说明\n\n"
                "当前暂无可用的查询指令：普通用户可用的指令开关均已被关闭，仅插件管理员可用。\n"
                "如需使用，请联系插件管理员调整「插件配置 → 普通用户可用」中的开关。"
            )
        lines = ["中国银行外汇牌价查询 · 使用说明（普通用户）", ""]
        query_lines: list[str] = []
        if overview:
            query_lines.append("/fx                查看常用币种速览")
        if single:
            query_lines.append("/fx 日汇            查看单个币种牌价")
        if multi:
            query_lines.append("/fx 日汇 美汇       同时查看多个币种")
        if list_cmd:
            query_lines.append("/fx list           查看当前可查询的币种")
        if query_lines:
            lines.extend(["【查询牌价】", *query_lines, ""])
        if convert:
            lines.extend(
                [
                    "【金额换算】",
                    "/fx 10000 日汇          日元兑人民币：同时给出结汇可得与购汇需要",
                    "/fx 500 人民币 日汇      人民币购汇：按现汇卖出价计算可购得的外币",
                    "/fx 100 美元 日元        外币交叉换算：先按美元现汇买入价折人民币，再按日元现汇卖出价折日元",
                    "/fx 500 cny to jpy      支持 to / -> 连接，例如 /fx 100 usd -> jpy",
                    "",
                ]
            )
        if single or multi or convert:
            lines.extend(
                [
                    "【常用简称】",
                    "日汇=日元  美汇=美元  欧汇=欧元  港汇=港币  英汇=英镑  澳汇=澳大利亚元",
                    "加汇=加拿大元  新汇/坡汇=新加坡元  纽汇=新西兰元  泰汇=泰国铢  韩汇=韩国元",
                    "瑞汇=瑞士法郎  台汇=新台币  马汇=林吉特  越汇=越南盾  印汇=印度卢比",
                    "俄汇=卢布  菲汇=菲律宾比索",
                    "也可以直接使用中文名（日元、美元、欧元等）或 ISO 代码（JPY、USD、EUR 等）。",
                    "",
                ]
            )
        lines.append("【说明】")
        lines.append(
            "· 牌价单位为 100 外币兑人民币，数据来自中国银行官网，仅供参考，实际以银行成交为准。"
        )
        if list_cmd:
            lines.append("· 发送 /fx list 可查看当前配置下支持的全部币种。")
        lines.append("· 历史牌价与走势分析将在后续版本提供。")
        return "\n".join(lines)

    def _help_text_for(self, event: AstrMessageEvent | None) -> str:
        if self._is_plugin_admin(event):
            return HELP_TEXT
        return self._normal_user_help_text()

    async def _reply_default_overview(self) -> str:
        snapshot = await self._fetch_snapshot_or_message()
        if isinstance(snapshot, str):
            return snapshot
        text = format_rates_overview(
            snapshot.rates,
            self._default_currency_codes(),
            title="中国银行外汇牌价 · 常用币种速览",
            include_cash_and_middle=self._include_cash_and_middle(),
            fallback_to_cash_when_no_spot=self._fallback_to_cash(),
        )
        return self._append_stale_notice(text, snapshot)

    async def _reply_query_tokens(
        self,
        tokens: list[str],
        *,
        title: str,
        event: AstrMessageEvent | None = None,
    ) -> str:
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
                or self._allow_switch("allow_cmd_convert")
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
        return self._append_stale_notice(text, snapshot)

    async def _reply_conversion(
        self,
        amount: Decimal,
        source_token: str,
        target_token: str | None,
        *,
        event: AstrMessageEvent | None = None,
    ) -> str:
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
        return self._append_stale_notice(text, snapshot)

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
        return [part for part in TOKEN_SPLIT_RE.split(normalized) if part]

    def _help_hint_clause(self, event: AstrMessageEvent) -> str:
        if self._help_available(event):
            return "发送 /fx help 查看当前可用的用法。"
        return ""

    async def _handle_fx_command(self, event: AstrMessageEvent) -> str:
        gate = self._command_gate(event)
        if gate is not None:
            return gate
        args_text = self._extract_command_args(event.get_message_str())
        raw_tokens = self._split_tokens(args_text) if args_text else []
        if not raw_tokens:
            denied = self._fx_switch_denial(event, "allow_cmd_overview")
            if denied is not None:
                return denied
            return await self._reply_default_overview()

        first = raw_tokens[0].lower()
        if first in HELP_COMMANDS:
            denied = self._fx_switch_denial(event, "allow_cmd_help")
            if denied is not None:
                return denied
            return self._help_text_for(event)
        if first in LIST_COMMANDS:
            denied = self._fx_switch_denial(event, "allow_cmd_list")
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

        numeric: list[tuple[int, Decimal]] = []
        for index, token in enumerate(tokens):
            value = parse_amount_token(token)
            if value is not None:
                numeric.append((index, value))
        if numeric:
            denied = self._fx_switch_denial(event, "allow_cmd_convert")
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
                    amount, rest[0], None, event=event
                )
            return await self._reply_conversion(
                amount, rest[0], rest[1], event=event
            )

        denied = self._fx_switch_denial(
            event, "allow_cmd_single" if len(tokens) == 1 else "allow_cmd_multi"
        )
        if denied is not None:
            return denied
        return await self._reply_query_tokens(
            tokens, title="中国银行外汇牌价 · 多币种速览", event=event
        )

    @filter.command("fx")
    async def fx(self, event: AstrMessageEvent):
        """中国银行外汇牌价查询与换算（/fx）。"""
        reply = await self._handle_fx_command(event)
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

    @filter.llm_tool(name="query_boc_fx")
    async def query_boc_fx(
        self,
        event: AstrMessageEvent,
        currencies: str = "",
        amount: float = 0,
        from_currency: str = "",
        to_currency: str = "",
    ) -> str:
        """查询中国银行官方实时外汇牌价，或按现汇买入价/卖出价换算人民币与外币金额。仅在用户询问外汇牌价、汇率或换汇金额时调用。

        Args:
            currencies(string): 要查询或换算的币种，可用中文名、ISO 代码或简称，多个用空格、逗号或顿号分隔，例如 "日元,美元"、"日汇 美汇"；查询牌价时留空表示查看默认常用币种
            amount(number): 换算金额；0 表示只查牌价不换算；大于 0 时进行换算
            from_currency(string): 换算的源币种，例如 "日元"、"USD"、"人民币"；留空时从 currencies 推断（单个币种时默认折算为人民币）
            to_currency(string): 换算的目标币种；留空表示折算为人民币（外币金额会同时给出结汇可得与购汇需要）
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
            return await self._reply_conversion(amount_value, source_token, target_token)

        if tokens:
            return await self._reply_query_tokens(
                tokens, title="中国银行外汇牌价 · 多币种速览"
            )
        return await self._reply_default_overview()
