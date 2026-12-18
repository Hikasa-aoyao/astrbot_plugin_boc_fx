"""纯 Pillow 本地绘图引擎：实时牌价卡、多币种看板与历史走势图。

全部图形均在本地使用 Pillow 绘制，采用 2× 超采样后 LANCZOS 下采样抗锯齿。
不依赖 matplotlib、numpy 或任何外部生图 API。
"""

from __future__ import annotations

import math
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from typing import Any

from astrbot.api import logger

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception as exc:  # pragma: no cover - 依赖缺失时在调用阶段抛出
    Image = ImageDraw = ImageFont = None  # type: ignore[assignment]
    _PIL_IMPORT_ERROR: Exception | None = exc
else:
    _PIL_IMPORT_ERROR = None

try:
    from .boc_client import (
        CNY_CODE,
        FXRate,
        _pick_quote,
        currency_label,
        format_amount,
        format_decimal,
        latest_publish_time,
    )
    from .history_client import HistoryRecord, default_history_cache_path
except ImportError:  # pragma: no cover - 兼容直接导入方式
    from boc_client import (  # type: ignore[no-redef]
        CNY_CODE,
        FXRate,
        _pick_quote,
        currency_label,
        format_amount,
        format_decimal,
        latest_publish_time,
    )
    from history_client import (  # type: ignore[no-redef]
        HistoryRecord,
        default_history_cache_path,
    )

try:
    from astrbot.api.star import StarTools
except Exception:  # pragma: no cover - 兼容测试或轻量环境
    StarTools = None  # type: ignore[assignment]


class ChartRenderError(Exception):
    """本地图片渲染失败。"""


SCALE = 2
BG = "#0D1117"
CARD = "#141A24"
CARD_ALT = "#1A2230"
CARD_DARK = "#101620"
TEXT = "#E6EDF3"
MUTED = "#8B98A9"
GOLD = "#E6C15A"
SELL = "#F57272"
BUY = "#42D3A4"
GRID = "#242C3A"
BORDER = "#2A3444"

SELL_RGB = (245, 114, 114)
BUY_RGB = (66, 211, 164)


@dataclass(frozen=True)
class Theme:
    key: str
    bg: str
    card: str
    card_alt: str
    card_dark: str
    text: str
    muted: str
    gold: str
    sell: str
    buy: str
    grid: str
    border: str
    badge_fill: str
    warn_bg: str
    notice_bg: str
    notice_border: str
    x_grid: str
    mean_sell: str
    mean_buy: str
    spread_alpha: int = 24
    sell_fill_alpha: int = 16
    buy_fill_alpha: int = 12


DARK_THEME = Theme(
    key="dark",
    bg=BG,
    card=CARD,
    card_alt=CARD_ALT,
    card_dark=CARD_DARK,
    text=TEXT,
    muted=MUTED,
    gold=GOLD,
    sell=SELL,
    buy=BUY,
    grid=GRID,
    border=BORDER,
    badge_fill="#223044",
    warn_bg="#2B2416",
    notice_bg="#2A2218",
    notice_border="#5C4A24",
    x_grid="#1C2432",
    mean_sell="#B79A55",
    mean_buy="#5B9E8B",
    spread_alpha=24,
    sell_fill_alpha=16,
    buy_fill_alpha=12,
)

LIGHT_THEME = Theme(
    key="light",
    bg="#EEF2F7",
    card="#FFFFFF",
    card_alt="#F2F5FA",
    card_dark="#F8FAFD",
    text="#16202C",
    muted="#5B6878",
    gold="#9A6700",
    sell="#C23636",
    buy="#0E7C5A",
    grid="#DFE5EE",
    border="#D5DCE7",
    badge_fill="#E7EEF8",
    warn_bg="#FFF4D6",
    notice_bg="#FFF6DC",
    notice_border="#E3C57A",
    x_grid="#E5EBF3",
    mean_sell="#9A7B2A",
    mean_buy="#3F8F7C",
    spread_alpha=22,
    sell_fill_alpha=14,
    buy_fill_alpha=10,
)


def get_theme(theme: str | Theme | None = None) -> Theme:
    if isinstance(theme, Theme):
        return theme
    text = str(theme or "dark").strip().lower()
    if text in {"light", "浅色", "浅色简约"}:
        return LIGHT_THEME
    return DARK_THEME


def _ensure_pillow() -> None:
    if Image is None or ImageDraw is None or ImageFont is None:
        raise ChartRenderError("Pillow 不可用，无法生成图片。")


def _px(value: float) -> int:
    return int(round(float(value) * SCALE))


def _box(x0: float, y0: float, x1: float, y1: float) -> tuple[int, int, int, int]:
    return (_px(x0), _px(y0), _px(x1), _px(y1))


def _point(x: float, y: float) -> tuple[int, int]:
    return (_px(x), _px(y))


def font_candidate_paths(bold: bool = False) -> list[Path]:
    windows = (
        [
            Path("C:/Windows/Fonts/msyhbd.ttc"),
            Path("C:/Windows/Fonts/msyh.ttc"),
            Path("C:/Windows/Fonts/simhei.ttf"),
        ]
        if bold
        else [
            Path("C:/Windows/Fonts/msyh.ttc"),
            Path("C:/Windows/Fonts/msyhbd.ttc"),
            Path("C:/Windows/Fonts/simhei.ttf"),
        ]
    )
    linux = [
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
        Path("/usr/share/fonts/wenquanyi/wqy-microhei/wqy-microhei.ttc"),
    ]
    macos = [
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/Library/Fonts/PingFang.ttc"),
    ]
    return windows + linux + macos


_FONT_BYTES_CACHE: dict[str, bytes] = {}
_FONT_CACHE: dict[tuple[str, int], Any] = {}


def clear_font_cache() -> None:
    _FONT_BYTES_CACHE.clear()
    _FONT_CACHE.clear()


def _load_font(size: int, bold: bool = False) -> Any:
    _ensure_pillow()
    px_size = max(1, _px(size))
    for path in font_candidate_paths(bold):
        key = str(path)
        try:
            if key not in _FONT_BYTES_CACHE:
                if not path.is_file():
                    continue
                _FONT_BYTES_CACHE[key] = path.read_bytes()
            cache_key = (key, px_size)
            font = _FONT_CACHE.get(cache_key)
            if font is None:
                font = ImageFont.truetype(
                    BytesIO(_FONT_BYTES_CACHE[key]), px_size
                )
                _FONT_CACHE[cache_key] = font
            return font
        except Exception:
            continue
    raise ChartRenderError("未找到可用的中文字体，无法生成图片。")


def _measure_text(
    draw: Any, text: str, size: int, bold: bool = False
) -> tuple[float, float]:
    font = _load_font(size, bold)
    box = draw.textbbox((0, 0), str(text), font=font)
    return ((box[2] - box[0]) / SCALE, (box[3] - box[1]) / SCALE)


def _draw_text(
    draw: Any,
    xy: tuple[float, float],
    text: str,
    size: int,
    fill: str,
    *,
    bold: bool = False,
    anchor: str = "la",
) -> None:
    font = _load_font(size, bold)
    draw.text(_point(xy[0], xy[1]), str(text), font=font, fill=fill, anchor=anchor)


def _round_rect(
    draw: Any,
    box: tuple[float, float, float, float],
    radius: float,
    *,
    fill: str | None = None,
    outline: str | None = None,
    width: float = 1.0,
) -> None:
    draw.rounded_rectangle(
        _box(*box),
        radius=_px(radius),
        fill=fill,
        outline=outline,
        width=max(1, _px(width)),
    )


def _line(
    draw: Any,
    points: Sequence[tuple[float, float]],
    fill: str,
    width: float = 1.5,
) -> None:
    if len(points) < 2:
        return
    draw.line(
        [_point(x, y) for x, y in points],
        fill=fill,
        width=max(1, _px(width)),
        joint="curve",
    )


def _dashed_line(
    draw: Any,
    start: tuple[float, float],
    end: tuple[float, float],
    fill: str,
    width: float = 1.2,
    dash: float = 6.0,
    gap: float = 4.0,
) -> None:
    x1, y1 = start
    x2, y2 = end
    total = math.hypot(x2 - x1, y2 - y1)
    if total <= 0:
        return
    ux = (x2 - x1) / total
    uy = (y2 - y1) / total
    position = 0.0
    while position < total:
        seg_end = min(total, position + dash)
        a = (x1 + ux * position, y1 + uy * position)
        b = (x1 + ux * seg_end, y1 + uy * seg_end)
        draw.line(
            [_point(*a), _point(*b)],
            fill=fill,
            width=max(1, _px(width)),
        )
        position = seg_end + gap


def _ellipse(
    draw: Any,
    center: tuple[float, float],
    radius: float,
    *,
    fill: str | None = None,
    outline: str | None = None,
    width: float = 1.5,
) -> None:
    cx, cy = center
    draw.ellipse(
        _box(cx - radius, cy - radius, cx + radius, cy + radius),
        fill=fill,
        outline=outline,
        width=max(1, _px(width)),
    )


def _finalize(image: Any, width: int, height: int) -> Any:
    return image.resize((width, height), Image.Resampling.LANCZOS).convert("RGB")


def _hex_rgb(color: str) -> tuple[int, int, int]:
    value = color.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


def _rgba(color: str, alpha: int) -> tuple[int, int, int, int]:
    red, green, blue = _hex_rgb(color)
    return (red, green, blue, alpha)


# ---------------------------------------------------------------------------
# 极值标签空白区自动避让
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExtremeAnchor:
    key: str
    text: str
    anchor: tuple[float, float]
    color: str


@dataclass(frozen=True)
class LabelPlacement:
    key: str
    text: str
    rect: tuple[float, float, float, float]
    anchor: tuple[float, float]
    color: str


def _rects_overlap(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
    margin: float = 0.0,
) -> bool:
    return not (
        first[2] + margin <= second[0]
        or second[2] + margin <= first[0]
        or first[3] + margin <= second[1]
        or second[3] + margin <= first[1]
    )


def _orientation(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]
) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]
) -> bool:
    return (
        min(a[0], b[0]) - 1e-9 <= c[0] <= max(a[0], b[0]) + 1e-9
        and min(a[1], b[1]) - 1e-9 <= c[1] <= max(a[1], b[1]) + 1e-9
    )


def _segments_intersect(
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
    d: tuple[float, float],
) -> bool:
    o1 = _orientation(a, b, c)
    o2 = _orientation(a, b, d)
    o3 = _orientation(c, d, a)
    o4 = _orientation(c, d, b)
    if (o1 > 0 and o2 < 0 or o1 < 0 and o2 > 0) and (
        o3 > 0 and o4 < 0 or o3 < 0 and o4 > 0
    ):
        return True
    if abs(o1) <= 1e-9 and _on_segment(a, b, c):
        return True
    if abs(o2) <= 1e-9 and _on_segment(a, b, d):
        return True
    if abs(o3) <= 1e-9 and _on_segment(c, d, a):
        return True
    if abs(o4) <= 1e-9 and _on_segment(c, d, b):
        return True
    return False


def _segment_hits_rect(
    start: tuple[float, float],
    end: tuple[float, float],
    rect: tuple[float, float, float, float],
    pad: float = 0.0,
) -> bool:
    x0, y0, x1, y1 = (
        rect[0] - pad,
        rect[1] - pad,
        rect[2] + pad,
        rect[3] + pad,
    )
    if x0 <= start[0] <= x1 and y0 <= start[1] <= y1:
        return True
    if x0 <= end[0] <= x1 and y0 <= end[1] <= y1:
        return True
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    for index in range(4):
        if _segments_intersect(start, end, corners[index], corners[(index + 1) % 4]):
            return True
    return False


def _clamp_rect_to_bounds(
    rect: tuple[float, float, float, float],
    bounds: tuple[float, float, float, float],
) -> tuple[float, float, float, float] | None:
    x0, y0, x1, y1 = rect
    bx0, by0, bx1, by1 = bounds
    width = x1 - x0
    height = y1 - y0
    if width > bx1 - bx0 or height > by1 - by0:
        return None
    nx0 = min(max(x0, bx0), bx1 - width)
    ny0 = min(max(y0, by0), by1 - height)
    return (nx0, ny0, nx0 + width, ny0 + height)


def plan_extreme_labels(
    anchors: Sequence[ExtremeAnchor],
    *,
    segments: Sequence[tuple[tuple[float, float], tuple[float, float]]],
    mean_lines: Sequence[float],
    fixed_rects: Sequence[tuple[float, float, float, float]],
    bounds: tuple[float, float, float, float],
    measure: Callable[[str], tuple[float, float]],
    line_x_range: tuple[float, float] | None = None,
    anchor_points: Sequence[tuple[float, float]] | None = None,
    label_height: float = 24.0,
    padding: float = 4.0,
) -> list[LabelPlacement]:
    """在候选偏移网格中为极值标签选择零压线、零重叠的空白区。"""
    if line_x_range is None:
        line_x_range = (bounds[0], bounds[2])
    points: list[tuple[float, float]] = []
    if anchor_points is None:
        points = [anchor.anchor for anchor in anchors]
    else:
        points = list(anchor_points)
    point_boxes = [
        (point[0] - 5.0, point[1] - 5.0, point[0] + 5.0, point[1] + 5.0)
        for point in points
    ]
    placed: list[LabelPlacement] = []
    offsets: list[tuple[float, float]] = []
    step_x, step_y = 18.0, 14.0
    for dx in range(-228, 229, int(step_x)):
        for dy in range(-154, 155, int(step_y)):
            if abs(dx) < 12 and abs(dy) < 10:
                continue
            offsets.append((float(dx), float(dy)))
    offsets.sort(key=lambda item: (item[0] * item[0] + item[1] * item[1], abs(item[0]), abs(item[1])))

    for anchor in anchors:
        text_width, text_height = measure(anchor.text)
        width = text_width + 18.0
        height = max(label_height, text_height + 10.0)
        candidates: list[tuple[float, float, float, float]] = []
        for dx, dy in offsets:
            cx = anchor.anchor[0] + dx
            cy = anchor.anchor[1] + dy
            rect = (cx - width / 2.0, cy - height / 2.0, cx + width / 2.0, cy + height / 2.0)
            clamped = _clamp_rect_to_bounds(rect, bounds)
            if clamped is None:
                continue
            candidates.append(clamped)

        best: tuple[float, tuple[float, float, float, float]] | None = None
        prefer_above = anchor.key.startswith("sell_")
        prefer_below = anchor.key.startswith("buy_")
        for rect in candidates:
            conflicts = 0.0
            if any(
                _rects_overlap(rect, other, padding)
                for other in placed_rects(placed)
            ):
                conflicts += 1.0
            if any(_rects_overlap(rect, other, padding) for other in fixed_rects):
                conflicts += 1.0
            if any(_rects_overlap(rect, point_box, 0.0) for point_box in point_boxes):
                conflicts += 1.0
            for y_line in mean_lines:
                if (
                    rect[1] - 2.0 <= y_line <= rect[3] + 2.0
                    and rect[2] >= line_x_range[0]
                    and rect[0] <= line_x_range[1]
                ):
                    conflicts += 1.0
            for seg_start, seg_end in segments:
                if _segment_hits_rect(seg_start, seg_end, rect, padding):
                    conflicts += 1.0
                    break
            center_x = (rect[0] + rect[2]) / 2.0
            center_y = (rect[1] + rect[3]) / 2.0
            distance = (center_x - anchor.anchor[0]) ** 2 + (
                center_y - anchor.anchor[1]
            ) ** 2
            side_penalty = 0.0
            if prefer_above and center_y > anchor.anchor[1]:
                side_penalty = 30_000.0
            elif prefer_below and center_y < anchor.anchor[1]:
                side_penalty = 30_000.0
            score = distance + side_penalty + conflicts * 1_000_000.0
            if best is None or score < best[0]:
                best = (score, rect)
        if best is None:
            continue
        _, chosen = best
        placement = LabelPlacement(
            key=anchor.key,
            text=anchor.text,
            rect=chosen,
            anchor=anchor.anchor,
            color=anchor.color,
        )
        placed.append(placement)
    return placed


def placed_rects(placements: Sequence[LabelPlacement]) -> list[tuple[float, float, float, float]]:
    return [placement.rect for placement in placements]


# ---------------------------------------------------------------------------
# 实时单币种竖版牌价卡
# ---------------------------------------------------------------------------


def build_spot_single_image(
    rate: FXRate,
    *,
    include_cash_and_middle: bool = False,
    fallback_to_cash_when_no_spot: bool = True,
    from_stale_cache: bool = False,
    stale_notice: str = "",
    theme: str = "dark",
) -> Any:
    _ensure_pillow()
    palette = get_theme(theme)
    BG = palette.bg
    CARD = palette.card
    CARD_ALT = palette.card_alt
    TEXT = palette.text
    MUTED = palette.muted
    GOLD = palette.gold
    SELL = palette.sell
    BUY = palette.buy
    BORDER = palette.border
    WARN_BG = palette.warn_bg
    NOTICE_BG = palette.notice_bg
    NOTICE_BORDER = palette.notice_border
    width = 560
    show_cash_mode = (
        not rate.has_spot
        and fallback_to_cash_when_no_spot
        and rate.has_cash
    )
    can_show_quotes = rate.has_spot or show_cash_mode
    extra_cash = include_cash_and_middle and (rate.has_spot or rate.has_cash)
    has_stale = bool(from_stale_cache)
    show_status = show_cash_mode

    margin = 16
    card_left = margin
    card_right = width - margin
    content_left = 36
    content_right = width - 36

    title_top = 78
    quote_top = 146 + (34 if show_status else 0)
    quote_height = 112
    quote_gap = 14
    if can_show_quotes:
        quotes_height = quote_height * 2 + quote_gap
    else:
        quotes_height = 122
    cursor = quote_top + quotes_height
    cash_top: float | None = None
    cash_height = 108
    if extra_cash:
        cursor += 16
        cash_top = cursor
        cursor += cash_height
    info_top = cursor + 16
    info_height = 68
    cursor = info_top + info_height
    stale_top: float | None = None
    stale_height = 40
    if has_stale:
        cursor += 14
        stale_top = cursor
        cursor += stale_height
    height = int(math.ceil(cursor + 26))

    image = Image.new(
        "RGBA", (_px(width), _px(height)), _rgba(BG, 255)
    )
    draw = ImageDraw.Draw(image)

    _round_rect(
        draw,
        (card_left, 14, card_right, height - 14),
        22,
        fill=CARD,
        outline=BORDER,
        width=1.0,
    )

    _draw_text(
        draw, (content_left, 34), "BOC · 实时外汇牌价", 14, GOLD, bold=True
    )
    _draw_text(
        draw,
        (content_right, 36),
        "100 外币兑人民币",
        12,
        MUTED,
        anchor="ra",
    )

    name_text = rate.name or rate.code or "未知币种"
    _draw_text(draw, (content_left, title_top), name_text, 40, TEXT, bold=True)
    code_text = rate.code or rate.name
    if code_text and code_text != name_text:
        code_width = _measure_text(draw, code_text, 13, True)[0] + 22
        code_x0 = content_right - code_width
        _round_rect(
            draw,
            (code_x0, title_top + 8, content_right, title_top + 38),
            10,
            fill=CARD_ALT,
            outline=BORDER,
            width=1.0,
        )
        _draw_text(
            draw,
            ((code_x0 + content_right) / 2, title_top + 23),
            code_text,
            13,
            GOLD,
            bold=True,
            anchor="mm",
        )
    if show_status:
        status_text = "无现汇牌价 · 现钞参考"
        status_width = _measure_text(draw, status_text, 12, True)[0] + 20
        _round_rect(
            draw,
            (content_left, title_top + 50, content_left + status_width, title_top + 74),
            9,
            fill=WARN_BG,
            outline=GOLD,
            width=1.0,
        )
        _draw_text(
            draw,
            (content_left + 10, title_top + 62),
            status_text,
            12,
            GOLD,
            bold=True,
            anchor="lm",
        )

    def draw_quote_card(
        top: float,
        accent: str,
        label: str,
        sub_label: str,
        value: Any,
    ) -> None:
        _round_rect(
            draw,
            (content_left, top, content_right, top + quote_height),
            16,
            fill=CARD_ALT,
            outline=BORDER,
            width=1.0,
        )
        _round_rect(
            draw,
            (content_left + 16, top + 18, content_left + 22, top + quote_height - 18),
            3,
            fill=accent,
        )
        _draw_text(
            draw,
            (content_left + 38, top + 15),
            label,
            18,
            accent,
            bold=True,
        )
        _draw_text(
            draw,
            (content_left + 38, top + 43),
            sub_label,
            12,
            MUTED,
        )
        value_text = format_decimal(value)
        _draw_text(
            draw,
            (content_left + 38, top + 58),
            value_text,
            44,
            TEXT,
            bold=True,
        )
        _draw_text(
            draw,
            (content_right - 22, top + quote_height - 18),
            "CNY",
            15,
            MUTED,
            bold=True,
            anchor="rm",
        )

    if can_show_quotes:
        sell_label = "现钞参考卖出价" if show_cash_mode else "现汇卖出价"
        buy_label = "现钞参考买入价" if show_cash_mode else "现汇买入价"
        sell_value = rate.cash_sell if show_cash_mode else rate.spot_sell
        buy_value = rate.cash_buy if show_cash_mode else rate.spot_buy
        draw_quote_card(
            quote_top,
            SELL,
            sell_label,
            "人民币买外币 · 购汇",
            sell_value,
        )
        draw_quote_card(
            quote_top + quote_height + quote_gap,
            BUY,
            buy_label,
            "外币换人民币 · 结汇",
            buy_value,
        )
    else:
        notice_top = quote_top
        _round_rect(
            draw,
            (content_left, notice_top, content_right, notice_top + quotes_height),
            16,
            fill=CARD_ALT,
            outline=BORDER,
            width=1.0,
        )
        _draw_text(
            draw,
            (content_left + 22, notice_top + 26),
            "暂无现汇牌价",
            24,
            MUTED,
            bold=True,
        )
        detail_text = (
            "中行暂无该币种现汇牌价"
            if rate.has_cash
            else "中行暂未提供该币种牌价"
        )
        _draw_text(
            draw,
            (content_left + 22, notice_top + 68),
            detail_text,
            14,
            MUTED,
        )

    if extra_cash and cash_top is not None:
        _round_rect(
            draw,
            (content_left, cash_top, content_right, cash_top + cash_height),
            14,
            fill=CARD_ALT,
            outline=BORDER,
            width=1.0,
        )
        rows = [
            ("现钞买入", format_decimal(rate.cash_buy)),
            ("现钞卖出", format_decimal(rate.cash_sell)),
            ("中行折算价", format_decimal(rate.middle)),
        ]
        row_y = cash_top + 18
        for label, value in rows:
            _draw_text(draw, (content_left + 20, row_y), label, 14, MUTED)
            _draw_text(
                draw,
                (content_right - 20, row_y),
                value,
                14,
                TEXT,
                bold=True,
                anchor="ra",
            )
            row_y += 28

    _round_rect(
        draw,
        (content_left, info_top, content_right, info_top + info_height),
        14,
        fill=CARD_ALT,
        outline=BORDER,
        width=1.0,
    )
    if rate.has_spot:
        spread_sell, spread_buy = rate.spot_sell, rate.spot_buy
    elif show_cash_mode:
        spread_sell, spread_buy = rate.cash_sell, rate.cash_buy
    else:
        spread_sell, spread_buy = None, None
    spread_text = "暂无"
    if spread_sell is not None and spread_buy is not None:
        spread_text = format_decimal(abs(spread_sell - spread_buy))
    mid_x = (content_left + content_right) / 2
    draw.line(
        [_point(mid_x, info_top + 14), _point(mid_x, info_top + info_height - 14)],
        fill=BORDER,
        width=_px(1.0),
    )
    _draw_text(draw, (content_left + 20, info_top + 13), "买卖点差", 11, MUTED)
    _draw_text(
        draw,
        (content_left + 20, info_top + 34),
        spread_text,
        20,
        TEXT,
        bold=True,
    )
    _draw_text(draw, (mid_x + 20, info_top + 13), "中行发布时间", 11, MUTED)
    _draw_text(
        draw,
        (mid_x + 20, info_top + 38),
        rate.published_at or "暂无",
        13,
        TEXT,
        bold=True,
    )

    if has_stale and stale_top is not None:
        notice_text = (
            stale_notice.strip()
            if stale_notice and len(stale_notice.strip()) <= 34
            else "提示：实时抓取失败，以上为最近一次成功获取的缓存数据"
        )
        _round_rect(
            draw,
            (content_left, stale_top, content_right, stale_top + stale_height),
            10,
            fill=NOTICE_BG,
            outline=NOTICE_BORDER,
            width=1.0,
        )
        _draw_text(
            draw,
            ((content_left + content_right) / 2, stale_top + stale_height / 2),
            notice_text,
            12,
            GOLD,
            anchor="mm",
        )

    return _finalize(image, width, height)


# ---------------------------------------------------------------------------
# 多币种 / 常用速览竖版看板卡
# ---------------------------------------------------------------------------


def build_spot_overview_image(
    rates: Mapping[str, FXRate],
    codes: Sequence[str],
    title: str,
    *,
    include_cash_and_middle: bool = False,
    fallback_to_cash_when_no_spot: bool = True,
    from_stale_cache: bool = False,
    stale_notice: str = "",
    theme: str = "dark",
) -> Any:
    _ensure_pillow()
    palette = get_theme(theme)
    BG = palette.bg
    CARD = palette.card
    CARD_ALT = palette.card_alt
    TEXT = palette.text
    MUTED = palette.muted
    GOLD = palette.gold
    SELL = palette.sell
    BUY = palette.buy
    BORDER = palette.border
    BADGE_FILL = palette.badge_fill
    NOTICE_BG = palette.notice_bg
    NOTICE_BORDER = palette.notice_border
    width = 680
    code_list = list(codes)
    margin = 16
    card_left = margin
    card_right = width - margin
    content_left = 36
    content_right = width - 36

    def uses_cash(row_code: str) -> bool:
        rate = rates.get(row_code)
        return bool(
            rate is not None
            and not rate.has_spot
            and fallback_to_cash_when_no_spot
            and rate.has_cash
        )

    row_height = 56
    if include_cash_and_middle or any(uses_cash(code) for code in code_list):
        row_height = 72
    table_header_top = 82
    table_header_height = 38
    rows_top = table_header_top + table_header_height + 12
    rows_count = len(code_list) if code_list else 1
    rows_height = rows_count * row_height
    footer_top = rows_top + rows_height + 14
    footer_height = 58
    has_stale = bool(from_stale_cache)
    stale_top = footer_top + footer_height + 12
    stale_height = 38 if has_stale else 0
    height = int(
        math.ceil((stale_top + stale_height + 22) if has_stale else (footer_top + footer_height + 26))
    )

    image = Image.new("RGBA", (_px(width), _px(height)), _rgba(BG, 255))
    draw = ImageDraw.Draw(image)
    _round_rect(
        draw,
        (card_left, 14, card_right, height - 14),
        22,
        fill=CARD,
        outline=BORDER,
        width=1.0,
    )

    _draw_text(draw, (content_left, 34), title, 23, TEXT, bold=True)
    _draw_text(
        draw,
        (content_right, 38),
        "100 外币兑人民币",
        12,
        MUTED,
        anchor="ra",
    )

    sell_right = 516
    buy_right = 628
    _round_rect(
        draw,
        (content_left, table_header_top, content_right, table_header_top + table_header_height),
        10,
        fill=CARD_ALT,
        outline=BORDER,
        width=1.0,
    )
    header_y = table_header_top + table_header_height / 2
    _draw_text(
        draw, (content_left + 16, header_y), "币种", 12, MUTED, bold=True, anchor="lm"
    )
    _draw_text(
        draw,
        (sell_right, header_y),
        "现汇卖出（购汇）",
        12,
        MUTED,
        bold=True,
        anchor="rm",
    )
    _draw_text(
        draw,
        (buy_right, header_y),
        "现汇买入（结汇）",
        12,
        MUTED,
        bold=True,
        anchor="rm",
    )

    if not code_list:
        _draw_text(
            draw,
            (content_left + 16, rows_top + 26),
            "暂无牌价数据",
            15,
            MUTED,
        )
    for index, code in enumerate(code_list):
        row_top = rows_top + index * row_height
        row_center = row_top + row_height / 2
        if index % 2 == 1:
            _round_rect(
                draw,
                (content_left, row_top + 2, content_right, row_top + row_height - 2),
                10,
                fill=CARD_ALT,
            )
        rate = rates.get(code)
        display_name = rate.name if rate is not None else currency_label(code)
        badge_text = rate.code if rate is not None else code
        badge_width = max(46.0, _measure_text(draw, badge_text, 11, True)[0] + 20)
        _round_rect(
            draw,
            (
                content_left + 12,
                row_center - 13,
                content_left + 12 + badge_width,
                row_center + 13,
            ),
            8,
            fill=BADGE_FILL,
            outline=BORDER,
            width=1.0,
        )
        _draw_text(
            draw,
            (content_left + 12 + badge_width / 2, row_center),
            badge_text,
            11,
            GOLD,
            bold=True,
            anchor="mm",
        )
        name_x = content_left + 12 + badge_width + 12
        _draw_text(
            draw,
            (name_x, row_center),
            display_name,
            15,
            TEXT,
            bold=True,
            anchor="lm",
        )

        cash_row = uses_cash(code)
        if cash_row and rate is not None:
            sell_value = rate.cash_sell
            buy_value = rate.cash_buy
            _draw_text(
                draw,
                (name_x, row_center + 16),
                "无现汇牌价 · 现钞参考",
                10,
                GOLD,
                anchor="lm",
            )
        elif rate is not None and rate.has_spot:
            sell_value = rate.spot_sell
            buy_value = rate.spot_buy
        else:
            sell_value = None
            buy_value = None

        if include_cash_and_middle and rate is not None and (rate.has_spot or rate.has_cash):
            detail = (
                f"现钞买 {format_decimal(rate.cash_buy)} / "
                f"卖 {format_decimal(rate.cash_sell)} · "
                f"折算 {format_decimal(rate.middle)}"
            )
            _draw_text(
                draw,
                (name_x, row_center + 16),
                detail,
                10,
                MUTED,
                anchor="lm",
            )

        _draw_text(
            draw,
            (sell_right, row_center),
            format_decimal(sell_value),
            18,
            SELL if sell_value is not None else MUTED,
            bold=True,
            anchor="rm",
        )
        _draw_text(
            draw,
            (buy_right, row_center),
            format_decimal(buy_value),
            18,
            BUY if buy_value is not None else MUTED,
            bold=True,
            anchor="rm",
        )

    _round_rect(
        draw,
        (content_left, footer_top, content_right, footer_top + footer_height),
        14,
        fill=CARD_ALT,
        outline=BORDER,
        width=1.0,
    )
    shown_rates = [rates[code] for code in code_list if code in rates]
    published = latest_publish_time(shown_rates) if shown_rates else ""
    _draw_text(
        draw,
        (content_left + 20, footer_top + 16),
        f"发布时间：{published or '暂无'}",
        12,
        TEXT,
        bold=True,
    )
    _draw_text(
        draw,
        (content_left + 20, footer_top + 37),
        "来源：中国银行官网外汇牌价 · 仅供参考",
        11,
        MUTED,
    )

    if has_stale:
        notice_text = (
            stale_notice.strip()
            if stale_notice and len(stale_notice.strip()) <= 40
            else "提示：实时抓取失败，以上为最近一次成功获取的缓存数据"
        )
        _round_rect(
            draw,
            (content_left, stale_top, content_right, stale_top + stale_height),
            10,
            fill=NOTICE_BG,
            outline=NOTICE_BORDER,
            width=1.0,
        )
        _draw_text(
            draw,
            ((content_left + content_right) / 2, stale_top + stale_height / 2),
            notice_text,
            12,
            GOLD,
            anchor="mm",
        )

    return _finalize(image, width, height)


# ---------------------------------------------------------------------------
# 历史走势图
# ---------------------------------------------------------------------------


def nice_step(span: float, target_ticks: int = 5) -> float:
    if span <= 0 or not math.isfinite(span):
        return 1.0
    raw = span / max(1, target_ticks)
    magnitude = 10.0 ** math.floor(math.log10(raw))
    residual = raw / magnitude
    if residual <= 1.0:
        nice = 1.0
    elif residual <= 2.0:
        nice = 2.0
    elif residual <= 2.5:
        nice = 2.5
    elif residual <= 5.0:
        nice = 5.0
    else:
        nice = 10.0
    return nice * magnitude


def compute_nice_axis(
    values: Sequence[float], target_ticks: int = 5
) -> tuple[float, float, float, list[float]]:
    if not values:
        raise ChartRenderError("历史数据为空，无法计算坐标轴。")
    min_value = min(values)
    max_value = max(values)
    if max_value == min_value:
        pad = abs(max_value) * 0.01 or 0.01
        min_value -= pad
        max_value += pad
    span = max_value - min_value
    best_ticks: list[float] = []
    best_axis: tuple[float, float, float] | None = None
    for target in (target_ticks, target_ticks + 1, max(3, target_ticks - 1)):
        step = nice_step(span, target)
        axis_min = math.floor(min_value / step) * step
        axis_max = math.ceil(max_value / step) * step
        if axis_max <= axis_min:
            axis_max = axis_min + step
        count = int(round((axis_max - axis_min) / step))
        if count < 1:
            count = 1
        ticks = [axis_min + index * step for index in range(count + 1)]
        if best_axis is None:
            best_axis = (axis_min, axis_max, step)
            best_ticks = ticks
        if 5 <= len(ticks) <= 7:
            return axis_min, axis_max, step, ticks
    assert best_axis is not None
    return best_axis[0], best_axis[1], best_axis[2], best_ticks


def _price_decimals(step: float) -> int:
    if step >= 1:
        return 2
    if step >= 0.1:
        return 3
    if step >= 0.01:
        return 4
    if step >= 0.001:
        return 5
    return 6


def _x_tick_indices(count: int, target: int = 6) -> list[int]:
    if count <= 0:
        return []
    if count <= target:
        return list(range(count))
    indices = {0, count - 1}
    for index in range(1, target - 1):
        indices.add(round(index * (count - 1) / (target - 1)))
    return sorted(indices)


def _x_tick_label(date_text: str, span_days: float) -> str:
    if span_days <= 400:
        return date_text[5:]
    return date_text[:7]


def _format_price(value: float, decimals: int = 4) -> str:
    return f"{value:.{decimals}f}"


def _format_axis_value(value: float, decimals: int) -> str:
    fixed = max(2, min(4, decimals))
    return f"{value:.{fixed}f}"


def _place_mean_labels(
    draw: Any,
    mean_entries: Sequence[tuple[str, float, float, str, bool]],
    plot_left: float,
    plot_right: float,
    plot_top: float,
    plot_bottom: float,
) -> list[tuple[str, tuple[float, float, float, float], str]]:
    placements: list[tuple[str, tuple[float, float, float, float], str]] = []
    for label, price_value, y_pos, color, align_right in mean_entries:
        text = f"{label} {_format_price(price_value, 4)}"
        text_w, text_h = _measure_text(draw, text, 11, False)
        width = text_w + 8.0
        height = max(16.0, text_h + 4.0)
        x0 = (plot_right - width - 6.0) if align_right else (plot_left + 8.0)
        y0 = (y_pos - height - 3.0) if align_right else (y_pos + 3.0)
        y0 = min(max(y0, plot_top + 4.0), plot_bottom - height - 4.0)
        rect = (x0, y0, x0 + width, y0 + height)
        for _, other, _ in placements:
            if _rects_overlap(rect, other, 4.0):
                shifted_y = other[3] + 4.0
                if shifted_y + height > plot_bottom - 4.0:
                    shifted_y = other[1] - height - 4.0
                rect = (rect[0], shifted_y, rect[2], shifted_y + height)
        placements.append((text, rect, color))
    return placements


def _end_capsule_layout(
    draw: Any,
    entries: Sequence[tuple[str, float, str]],
    plot_bottom: float,
    plot_top: float,
    capsule_left: float,
    canvas_right: float,
) -> list[tuple[str, tuple[float, float, float, float], str, float]]:
    entries_list = list(entries)
    widths = [
        _measure_text(draw, text, 12, True)[0] + 18 for text, _, _ in entries_list
    ]
    height = 26.0
    max_width = max(widths) if widths else 80.0
    capped_width = min(max_width, max(60.0, canvas_right - capsule_left))
    centers = [y for _, y, _ in entries_list]
    if len(centers) >= 2 and abs(centers[0] - centers[1]) < height + 6:
        middle = (centers[0] + centers[1]) / 2
        centers[0] = middle - (height / 2 + 4)
        centers[1] = middle + (height / 2 + 4)
    result: list[tuple[str, tuple[float, float, float, float], str, float]] = []
    for (text, _, color), center_y, width in zip(entries_list, centers, widths):
        box_width = min(width, capped_width)
        y0 = min(max(center_y - height / 2, plot_top + 2), plot_bottom - height - 2)
        rect = (capsule_left, y0, capsule_left + box_width, y0 + height)
        result.append((text, rect, color, y0 + height / 2))
    return result


def build_history_chart_image(
    records: Sequence[HistoryRecord],
    currency_label_text: str,
    period_label: str,
    *,
    theme: str = "dark",
) -> Any:
    _ensure_pillow()
    palette = get_theme(theme)
    BG = palette.bg
    CARD = palette.card
    CARD_ALT = palette.card_alt
    CARD_DARK = palette.card_dark
    TEXT = palette.text
    MUTED = palette.muted
    GOLD = palette.gold
    SELL = palette.sell
    BUY = palette.buy
    GRID = palette.grid
    BORDER = palette.border
    MEAN_SELL = palette.mean_sell
    MEAN_BUY = palette.mean_buy
    X_GRID = palette.x_grid
    SPREAD_ALPHA = palette.spread_alpha
    SELL_FILL_ALPHA = palette.sell_fill_alpha
    BUY_FILL_ALPHA = palette.buy_fill_alpha
    valid = sorted(
        (
            record
            for record in records
            if record.spot_buy is not None and record.spot_sell is not None
        ),
        key=lambda item: item.date,
    )
    if len(valid) < 2:
        raise ChartRenderError("历史数据不足，无法绘制走势图。")

    width, height = 1140, 600
    image = Image.new("RGBA", (_px(width), _px(height)), _rgba(BG, 255))
    draw = ImageDraw.Draw(image)
    _round_rect(
        draw,
        (20, 16, width - 20, height - 16),
        22,
        fill=CARD,
        outline=BORDER,
        width=1.0,
    )

    dates = [record.date for record in valid]
    sell_values = [float(record.spot_sell) for record in valid]  # type: ignore[arg-type]
    buy_values = [float(record.spot_buy) for record in valid]  # type: ignore[arg-type]
    count = len(valid)
    average_sell = sum(sell_values) / count
    average_buy = sum(buy_values) / count
    average_spread = sum(
        sell - buy for sell, buy in zip(sell_values, buy_values)
    ) / count

    axis_min, axis_max, axis_step, ticks = compute_nice_axis(
        sell_values + buy_values, target_ticks=5
    )
    tick_decimals = _price_decimals(axis_step)

    plot_left, plot_right = 88.0, 1004.0
    plot_top, plot_bottom = 136.0, 500.0

    def map_x(index: int) -> float:
        if count == 1:
            return plot_left
        return plot_left + (plot_right - plot_left) * (index / (count - 1))

    def map_y(value: float) -> float:
        if axis_max <= axis_min:
            return (plot_top + plot_bottom) / 2
        return plot_bottom - (value - axis_min) / (axis_max - axis_min) * (
            plot_bottom - plot_top
        )

    sell_points = [(map_x(index), map_y(value)) for index, value in enumerate(sell_values)]
    buy_points = [(map_x(index), map_y(value)) for index, value in enumerate(buy_values)]

    _draw_text(
        draw,
        (48, 36),
        f"中国银行历史外汇牌价 · {currency_label_text}",
        26,
        TEXT,
        bold=True,
    )
    start_date, end_date = dates[0], dates[-1]
    subtitle = (
        f"{period_label}（{start_date}–{end_date}，共 {count} 个发布日）"
        f"｜ 单位：100 外币兑人民币 ｜ 平均点差 {_format_price(average_spread, 4)}"
    )
    _draw_text(draw, (48, 78), subtitle, 13, MUTED)

    legend_items = [
        ("现汇卖出", SELL, "solid"),
        ("现汇买入", BUY, "solid"),
        ("区间均值", GOLD, "dashed"),
    ]
    legend_widths = [
        _measure_text(draw, text, 12)[0] + 32 for text, _, _ in legend_items
    ]
    legend_x = width - 44 - sum(legend_widths)
    legend_y = 48.0
    for (text, color, style), item_width in zip(legend_items, legend_widths):
        if style == "dashed":
            _dashed_line(draw, (legend_x, legend_y), (legend_x + 20, legend_y), color, 1.4, 4, 3)
        else:
            _line(draw, [(legend_x, legend_y), (legend_x + 20, legend_y)], color, 2.2)
        _draw_text(
            draw,
            (legend_x + 27, legend_y),
            text,
            12,
            MUTED,
            anchor="lm",
        )
        legend_x += item_width

    _round_rect(
        draw,
        (plot_left - 16, plot_top - 12, plot_right + 16, plot_bottom + 10),
        14,
        fill=CARD_DARK,
        outline=BORDER,
        width=1.0,
    )

    for tick in ticks:
        y = map_y(tick)
        draw.line(
            [_point(plot_left, y), _point(plot_right, y)],
            fill=GRID,
            width=_px(1.0),
        )
        _draw_text(
            draw,
            (plot_left - 12, y),
            _format_axis_value(tick, tick_decimals),
            11,
            MUTED,
            anchor="rm",
        )

    try:
        first_day = date.fromisoformat(start_date)
        last_day = date.fromisoformat(end_date)
        span_days = max(0.0, (last_day - first_day).days)
    except ValueError:
        span_days = float(count)
    for index in _x_tick_indices(count, target=6):
        x = map_x(index)
        draw.line(
            [_point(x, plot_top), _point(x, plot_bottom)],
            fill=X_GRID,
            width=_px(1.0),
        )
        _draw_text(
            draw,
            (x, plot_bottom + 12),
            _x_tick_label(dates[index], span_days),
            11,
            MUTED,
            anchor="ma",
        )

    mean_y_sell = map_y(average_sell)
    mean_y_buy = map_y(average_buy)
    _dashed_line(
        draw,
        (plot_left, mean_y_sell),
        (plot_right, mean_y_sell),
        MEAN_SELL,
        1.2,
        6,
        4,
    )
    _dashed_line(
        draw,
        (plot_left, mean_y_buy),
        (plot_right, mean_y_buy),
        MEAN_BUY,
        1.2,
        6,
        4,
    )

    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    overlay_draw = ImageDraw.Draw(overlay)
    if count >= 2:
        spread_polygon = sell_points + list(reversed(buy_points))
        overlay_draw.polygon(
            [_point(x, y) for x, y in spread_polygon],
            fill=_rgba(SELL, SPREAD_ALPHA),
        )
        sell_fill = sell_points + [
            (plot_right, plot_bottom),
            (plot_left, plot_bottom),
        ]
        overlay_draw.polygon(
            [_point(x, y) for x, y in sell_fill],
            fill=_rgba(SELL, SELL_FILL_ALPHA),
        )
        buy_fill = buy_points + [
            (plot_right, plot_bottom),
            (plot_left, plot_bottom),
        ]
        overlay_draw.polygon(
            [_point(x, y) for x, y in buy_fill],
            fill=_rgba(BUY, BUY_FILL_ALPHA),
        )
    image = Image.alpha_composite(image, overlay)
    draw = ImageDraw.Draw(image)

    _line(draw, sell_points, SELL, 2.4)
    _line(draw, buy_points, BUY, 2.4)

    if count <= 35:
        for point in sell_points:
            _ellipse(draw, point, 4.0, fill=CARD_DARK, outline=SELL, width=1.8)
        for point in buy_points:
            _ellipse(draw, point, 4.0, fill=CARD_DARK, outline=BUY, width=1.8)

    mean_label_entries = [
        ("卖均", average_sell, mean_y_sell, MEAN_SELL, True),
        ("买均", average_buy, mean_y_buy, MEAN_BUY, False),
    ]
    mean_layout = _place_mean_labels(
        draw, mean_label_entries, plot_left, plot_right, plot_top, plot_bottom
    )
    mean_rects = [rect for _, rect, _ in mean_layout]

    capsule_entries = [
        (f"卖出 {_format_price(sell_values[-1], 4)}", map_y(sell_values[-1]), SELL),
        (f"买入 {_format_price(buy_values[-1], 4)}", map_y(buy_values[-1]), BUY),
    ]
    capsule_layout = _end_capsule_layout(
        draw,
        capsule_entries,
        plot_bottom,
        plot_top,
        plot_right + 14,
        width - 16,
    )
    capsule_rects = [rect for _, rect, _, _ in capsule_layout]

    for capsule_text, rect, color, center_y in capsule_layout:
        last_index = count - 1
        anchor_point = sell_points[last_index] if color == SELL else buy_points[last_index]
        draw.line(
            [_point(*anchor_point), _point(rect[0], center_y)],
            fill=color,
            width=_px(1.2),
        )
        _round_rect(
            draw,
            rect,
            9,
            fill=CARD_ALT,
            outline=color,
            width=1.2,
        )
        _draw_text(
            draw,
            ((rect[0] + rect[2]) / 2, center_y),
            capsule_text,
            12,
            color,
            bold=True,
            anchor="mm",
        )

    for text, rect, color in mean_layout:
        _draw_text(
            draw,
            ((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2),
            text,
            11,
            color,
            bold=False,
            anchor="mm",
        )

    sell_high_index = max(range(count), key=lambda index: sell_values[index])
    sell_low_index = min(range(count), key=lambda index: sell_values[index])
    buy_high_index = max(range(count), key=lambda index: buy_values[index])
    buy_low_index = min(range(count), key=lambda index: buy_values[index])
    extreme_anchors = [
        ExtremeAnchor(
            "sell_high",
            f"卖高 {_format_price(sell_values[sell_high_index], 4)} ({dates[sell_high_index][5:]})",
            sell_points[sell_high_index],
            SELL,
        ),
        ExtremeAnchor(
            "sell_low",
            f"卖低 {_format_price(sell_values[sell_low_index], 4)} ({dates[sell_low_index][5:]})",
            sell_points[sell_low_index],
            SELL,
        ),
        ExtremeAnchor(
            "buy_high",
            f"买高 {_format_price(buy_values[buy_high_index], 4)} ({dates[buy_high_index][5:]})",
            buy_points[buy_high_index],
            BUY,
        ),
        ExtremeAnchor(
            "buy_low",
            f"买低 {_format_price(buy_values[buy_low_index], 4)} ({dates[buy_low_index][5:]})",
            buy_points[buy_low_index],
            BUY,
        ),
    ]
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for line_points in (sell_points, buy_points):
        for index in range(len(line_points) - 1):
            segments.append((line_points[index], line_points[index + 1]))

    placements = plan_extreme_labels(
        extreme_anchors,
        segments=segments,
        mean_lines=[mean_y_sell, mean_y_buy],
        fixed_rects=mean_rects + capsule_rects,
        bounds=(plot_left + 2, plot_top + 2, plot_right - 2, plot_bottom - 2),
        measure=lambda text: _measure_text(draw, text, 12, True),
        line_x_range=(plot_left, plot_right),
        anchor_points=[anchor.anchor for anchor in extreme_anchors],
        label_height=24.0,
        padding=4.0,
    )
    for placement in placements:
        x0, y0, x1, y1 = placement.rect
        anchor_x, anchor_y = placement.anchor
        nearest_x = min(max(anchor_x, x0), x1)
        nearest_y = min(max(anchor_y, y0), y1)
        _dashed_line(
            draw,
            (nearest_x, nearest_y),
            (anchor_x, anchor_y),
            placement.color,
            1.1,
            4,
            3,
        )
        _round_rect(
            draw,
            placement.rect,
            8,
            fill=CARD_ALT,
            outline=placement.color,
            width=1.1,
        )
        _draw_text(
            draw,
            ((x0 + x1) / 2, (y0 + y1) / 2),
            placement.text,
            12,
            placement.color,
            bold=True,
            anchor="mm",
        )

    _draw_text(
        draw,
        (48, 558),
        "数据来源：中国银行历史牌价（新浪财经归档），仅供参考；实际成交以中国银行各渠道为准",
        11,
        MUTED,
    )

    return _finalize(image, width, height)


# ---------------------------------------------------------------------------
# 帮助速查卡
# ---------------------------------------------------------------------------


def _normalize_help_sections(
    sections: Sequence[Any] | None,
) -> list[tuple[str, list[tuple[str, str]]]]:
    normalized: list[tuple[str, list[tuple[str, str]]]] = []
    for section in sections or ():
        if isinstance(section, Mapping):
            title = str(section.get("title", "")).strip()
            raw_items = section.get("items", [])
        else:
            title = str(getattr(section, "title", "")).strip()
            raw_items = getattr(section, "items", [])
        items: list[tuple[str, str]] = []
        for item in raw_items:
            if isinstance(item, Mapping):
                command = str(item.get("command", "")).strip()
                description = str(item.get("description", "")).strip()
            elif isinstance(item, (list, tuple)):
                command = str(item[0]).strip() if len(item) > 0 else ""
                description = str(item[1]).strip() if len(item) > 1 else ""
            else:
                continue
            if command:
                items.append((command, description))
        if items:
            normalized.append((title, items))
    return normalized


def build_help_image(
    sections: Sequence[Any],
    *,
    title: str = "中国银行外汇牌价查询 · 使用说明",
    subtitle: str = "",
    footer: str = "",
    theme: str = "dark",
) -> Any:
    _ensure_pillow()
    palette = get_theme(theme)
    BG = palette.bg
    CARD = palette.card
    CARD_ALT = palette.card_alt
    TEXT = palette.text
    MUTED = palette.muted
    GOLD = palette.gold
    BORDER = palette.border
    BADGE_FILL = palette.badge_fill

    width = 760
    content_left = 44
    content_right = width - 44
    normalized = _normalize_help_sections(sections)
    sections_top = 150.0 if subtitle else 124.0
    row_height = 42.0
    card_padding = 10.0
    section_header_height = 30.0
    section_gap = 18.0

    block_heights: list[float] = []
    for _, items in normalized:
        card_height = card_padding * 2 + row_height * len(items)
        block_heights.append(section_header_height + card_height + section_gap)
    if not normalized:
        block_heights = [104.0]
    cursor = sections_top + sum(block_heights)
    footer_y = cursor + 2.0
    footer_height = 18.0 if footer else 0.0
    height = int(math.ceil(footer_y + footer_height + 28.0))

    image = Image.new("RGBA", (_px(width), _px(height)), _rgba(BG, 255))
    draw = ImageDraw.Draw(image)
    _round_rect(
        draw,
        (16, 14, width - 16, height - 14),
        22,
        fill=CARD,
        outline=BORDER,
        width=1.0,
    )

    _draw_text(
        draw, (content_left, 32), "BOC FX · 指令速查", 14, GOLD, bold=True
    )
    _draw_text(
        draw,
        (content_right, 34),
        "v0.6.9 · 尾部加「文字」可临时输出纯文本",
        11,
        MUTED,
        anchor="ra",
    )
    _draw_text(draw, (content_left, 66), title, 24, TEXT, bold=True)
    if subtitle:
        _draw_text(draw, (content_left, 108), subtitle, 12, MUTED)

    cursor_y = sections_top
    if not normalized:
        _round_rect(
            draw,
            (content_left, cursor_y, content_right, cursor_y + 84),
            14,
            fill=CARD_ALT,
            outline=BORDER,
            width=1.0,
        )
        _draw_text(
            draw,
            ((content_left + content_right) / 2, cursor_y + 42),
            "当前暂无可用的指令",
            15,
            MUTED,
            anchor="mm",
        )
    for (section_title, items), block_height in zip(normalized, block_heights):
        if section_title:
            _round_rect(
                draw,
                (content_left, cursor_y + 5, content_left + 4, cursor_y + 21),
                2,
                fill=GOLD,
            )
            _draw_text(
                draw,
                (content_left + 12, cursor_y + 13),
                section_title,
                15,
                GOLD,
                bold=True,
                anchor="lm",
            )
        card_top = cursor_y + section_header_height
        card_height = card_padding * 2 + row_height * len(items)
        _round_rect(
            draw,
            (content_left, card_top, content_right, card_top + card_height),
            14,
            fill=CARD_ALT,
            outline=BORDER,
            width=1.0,
        )
        row_y = card_top + card_padding
        for command, description in items:
            row_center = row_y + row_height / 2
            pill_width = max(56.0, _measure_text(draw, command, 12, True)[0] + 24)
            _round_rect(
                draw,
                (
                    content_left + 16,
                    row_center - 13,
                    content_left + 16 + pill_width,
                    row_center + 13,
                ),
                8,
                fill=BADGE_FILL,
                outline=BORDER,
                width=1.0,
            )
            _draw_text(
                draw,
                (content_left + 16 + pill_width / 2, row_center),
                command,
                12,
                GOLD,
                bold=True,
                anchor="mm",
            )
            if description:
                _draw_text(
                    draw,
                    (content_left + 16 + pill_width + 14, row_center),
                    description,
                    13,
                    TEXT,
                    anchor="lm",
                )
            row_y += row_height
        cursor_y += block_height

    if footer:
        _draw_text(draw, (content_left, footer_y), footer, 11, MUTED)

    return _finalize(image, width, height)


def render_help_card_image(
    sections: Sequence[Any],
    *,
    title: str = "中国银行外汇牌价查询 · 使用说明",
    subtitle: str = "",
    footer: str = "",
    theme: str = "dark",
) -> Any:
    return build_help_image(
        sections,
        title=title,
        subtitle=subtitle,
        footer=footer,
        theme=theme,
    )


# ---------------------------------------------------------------------------
# 金额换算竖版卡片
# ---------------------------------------------------------------------------


def _parse_card_amount(amount: Any) -> Decimal:
    if isinstance(amount, Decimal):
        value = amount
    else:
        try:
            value = Decimal(str(amount).strip().replace(",", ""))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ChartRenderError("金额格式不正确，无法生成换算卡片。") from exc
    if not value.is_finite() or value <= 0:
        raise ChartRenderError("金额必须大于 0，无法生成换算卡片。")
    return value


def _format_card_amount(value: Decimal) -> str:
    if value == value.to_integral_value():
        return f"{int(value):,}"
    text = format(value.normalize(), "f")
    sign = "-" if text.startswith("-") else ""
    body = text.lstrip("+-")
    integer_part, _, fraction = body.partition(".")
    grouped = f"{int(integer_part):,}" if integer_part else "0"
    return f"{sign}{grouped}" + (f".{fraction}" if fraction else "")


def _short_currency_name(code: str, rates: Mapping[str, FXRate]) -> str:
    if code == CNY_CODE:
        return "人民币"
    label = currency_label(code, rates)
    return label.split(" (")[0] or code


def build_conversion_image(
    amount: Any,
    source_code: str,
    target_code: str | None,
    rates: Mapping[str, FXRate],
    *,
    fallback_to_cash_when_no_spot: bool = True,
    from_stale_cache: bool = False,
    stale_notice: str = "",
    theme: str = "dark",
) -> Any:
    _ensure_pillow()
    palette = get_theme(theme)
    BG = palette.bg
    CARD = palette.card
    CARD_ALT = palette.card_alt
    TEXT = palette.text
    MUTED = palette.muted
    GOLD = palette.gold
    SELL = palette.sell
    BUY = palette.buy
    BORDER = palette.border
    WARN_BG = palette.warn_bg
    NOTICE_BG = palette.notice_bg
    NOTICE_BORDER = palette.notice_border

    amount_value = _parse_card_amount(amount)
    source = str(source_code or "").strip().upper()
    target = str(target_code or CNY_CODE).strip().upper()
    if source == CNY_CODE and target == CNY_CODE:
        raise ChartRenderError("源币种和目标币种都是人民币，无需换算。")
    if source == target:
        raise ChartRenderError("同一币种，无需换算。")

    source_name = _short_currency_name(source, rates)
    target_name = _short_currency_name(target, rates)
    amount_text = _format_card_amount(amount_value)

    publish_rates: list[FXRate] = []
    status_cash = False
    show_status = False
    quotes: list[Any] = []
    structure = "foreign_to_cny"
    title = f"{amount_text} {source_name} → {target_name}"
    info_left_label = "买卖差价"
    info_left_value = "暂无"

    if source != CNY_CODE and target == CNY_CODE:
        structure = "foreign_to_cny"
        rate = rates.get(source)
        if rate is None:
            raise ChartRenderError(
                f"中行最新牌价中暂未找到 {currency_label(source, rates)}，无法生成换算卡片。"
            )
        publish_rates.append(rate)
        buy = _pick_quote(rate, "buy", fallback_to_cash_when_no_spot)
        sell = _pick_quote(rate, "sell", fallback_to_cash_when_no_spot)
        if buy is None or sell is None:
            raise ChartRenderError("缺少可用牌价，无法生成换算卡片。")
        status_cash = buy.is_cash or sell.is_cash
        show_status = status_cash
        cny_buy = amount_value * buy.value / Decimal(100)
        cny_sell = amount_value * sell.value / Decimal(100)
        quotes = [(sell, cny_sell), (buy, cny_buy)]
        info_left_label = "买卖差价"
        info_left_value = format_amount(abs(cny_sell - cny_buy))
        title = f"{amount_text} {source_name} → 人民币"
    elif source == CNY_CODE:
        structure = "cny_to_foreign"
        rate = rates.get(target)
        if rate is None:
            raise ChartRenderError(
                f"中行最新牌价中暂未找到 {currency_label(target, rates)}，无法生成换算卡片。"
            )
        publish_rates.append(rate)
        sell = _pick_quote(rate, "sell", fallback_to_cash_when_no_spot)
        if sell is None:
            raise ChartRenderError("缺少可用牌价，无法生成换算卡片。")
        status_cash = sell.is_cash
        show_status = status_cash
        result = amount_value * Decimal(100) / sell.value
        quotes = [(sell, result)]
        info_left_label = f"所用{sell.label}"
        info_left_value = format_decimal(sell.value)
        title = f"{amount_text} 人民币 → {target_name}"
    else:
        structure = "cross"
        source_rate = rates.get(source)
        target_rate = rates.get(target)
        if source_rate is None:
            raise ChartRenderError(
                f"中行最新牌价中暂未找到 {currency_label(source, rates)}，无法生成换算卡片。"
            )
        if target_rate is None:
            raise ChartRenderError(
                f"中行最新牌价中暂未找到 {currency_label(target, rates)}，无法生成换算卡片。"
            )
        publish_rates.extend([source_rate, target_rate])
        buy = _pick_quote(source_rate, "buy", fallback_to_cash_when_no_spot)
        sell = _pick_quote(target_rate, "sell", fallback_to_cash_when_no_spot)
        if buy is None or sell is None:
            raise ChartRenderError("缺少可用牌价，无法生成换算卡片。")
        status_cash = buy.is_cash or sell.is_cash
        show_status = status_cash
        cny = amount_value * buy.value / Decimal(100)
        result = cny * Decimal(100) / sell.value
        quotes = [(buy, cny), (sell, result)]
        target_buy = _pick_quote(
            target_rate, "buy", fallback_to_cash_when_no_spot
        )
        info_left_label = "买卖差价"
        if target_buy is not None:
            info_left_value = format_decimal(abs(sell.value - target_buy.value))
        else:
            info_left_value = "暂无"
        title = f"{amount_text} {source_name} → {target_name}"

    has_stale = bool(from_stale_cache)
    width = 560
    content_left = 36
    content_right = width - 36
    title_top = 76
    status_top = title_top + 68 if show_status else None
    cards_top = 186.0 if show_status else 138.0
    quote_height = 112.0
    quote_gap = 14.0
    if structure == "cny_to_foreign":
        cards_height = 124.0
    else:
        cards_height = quote_height * 2 + quote_gap
    info_top = cards_top + cards_height + 16.0
    info_height = 68.0
    cursor = info_top + info_height
    stale_top = cursor + 14.0 if has_stale else None
    stale_height = 40.0
    if has_stale and stale_top is not None:
        cursor = stale_top + stale_height
    footer_top = cursor + 18.0
    footer_height = 18.0
    height = int(math.ceil(footer_top + footer_height + 28.0))

    image = Image.new("RGBA", (_px(width), _px(height)), _rgba(BG, 255))
    draw = ImageDraw.Draw(image)
    _round_rect(
        draw,
        (16, 14, width - 16, height - 14),
        22,
        fill=CARD,
        outline=BORDER,
        width=1.0,
    )

    _draw_text(
        draw, (content_left, 32), "BOC · 现汇金额换算", 14, GOLD, bold=True
    )
    _draw_text(
        draw,
        (content_right, 34),
        "100 外币兑人民币",
        12,
        MUTED,
        anchor="ra",
    )
    _draw_text(draw, (content_left, title_top), title, 26, TEXT, bold=True)
    _draw_text(
        draw,
        (content_left, title_top + 42),
        "现汇口径 · 本地实时牌价计算",
        12,
        MUTED,
    )
    if show_status and status_top is not None:
        status_text = "无现汇牌价 · 现钞参考"
        status_width = _measure_text(draw, status_text, 12, True)[0] + 20
        _round_rect(
            draw,
            (
                content_left,
                status_top - 6,
                content_left + status_width,
                status_top + 18,
            ),
            9,
            fill=WARN_BG,
            outline=GOLD,
            width=1.0,
        )
        _draw_text(
            draw,
            (content_left + 10, status_top + 6),
            status_text,
            12,
            GOLD,
            bold=True,
            anchor="lm",
        )

    def draw_result_card(
        top: float,
        height_value: float,
        accent: str,
        label: str,
        sub_label: str,
        value_text: str,
        code_text: str,
    ) -> None:
        _round_rect(
            draw,
            (content_left, top, content_right, top + height_value),
            16,
            fill=CARD_ALT,
            outline=BORDER,
            width=1.0,
        )
        _round_rect(
            draw,
            (
                content_left + 16,
                top + 18,
                content_left + 22,
                top + height_value - 18,
            ),
            3,
            fill=accent,
        )
        _draw_text(
            draw,
            (content_left + 38, top + 14),
            label,
            17,
            accent,
            bold=True,
        )
        _draw_text(
            draw,
            (content_left + 38, top + 41),
            sub_label,
            12,
            MUTED,
        )
        _draw_text(
            draw,
            (content_left + 38, top + 56),
            value_text,
            40,
            TEXT,
            bold=True,
        )
        _draw_text(
            draw,
            (content_right - 20, top + height_value - 16),
            code_text,
            14,
            MUTED,
            bold=True,
            anchor="rm",
        )

    if structure == "foreign_to_cny":
        sell_quote, sell_result = quotes[0]
        buy_quote, buy_result = quotes[1]
        draw_result_card(
            cards_top,
            quote_height,
            SELL,
            "购汇需要",
            f"人民币买外币 · 按{sell_quote.label} {format_decimal(sell_quote.value)}",
            format_amount(sell_result),
            "CNY",
        )
        draw_result_card(
            cards_top + quote_height + quote_gap,
            quote_height,
            BUY,
            "结汇可得",
            f"外币换人民币 · 按{buy_quote.label} {format_decimal(buy_quote.value)}",
            format_amount(buy_result),
            "CNY",
        )
    elif structure == "cny_to_foreign":
        sell_quote, result_value = quotes[0]
        draw_result_card(
            cards_top,
            124.0,
            SELL,
            "购汇可得",
            f"人民币购汇 · 按{sell_quote.label} {format_decimal(sell_quote.value)}",
            format_amount(result_value),
            target,
        )
    else:
        buy_quote, cny_value = quotes[0]
        sell_quote, result_value = quotes[1]
        draw_result_card(
            cards_top,
            quote_height,
            BUY,
            "第一步 · 结汇可得人民币",
            f"按 {source_name} {buy_quote.label} {format_decimal(buy_quote.value)}",
            format_amount(cny_value),
            "CNY",
        )
        draw_result_card(
            cards_top + quote_height + quote_gap,
            quote_height,
            SELL,
            f"第二步 · 人民币购汇得{target_name}",
            f"按 {target_name} {sell_quote.label} {format_decimal(sell_quote.value)}",
            format_amount(result_value),
            target,
        )

    _round_rect(
        draw,
        (content_left, info_top, content_right, info_top + info_height),
        14,
        fill=CARD_ALT,
        outline=BORDER,
        width=1.0,
    )
    mid_x = (content_left + content_right) / 2
    draw.line(
        [_point(mid_x, info_top + 14), _point(mid_x, info_top + info_height - 14)],
        fill=BORDER,
        width=_px(1.0),
    )
    _draw_text(draw, (content_left + 20, info_top + 13), info_left_label, 11, MUTED)
    _draw_text(
        draw,
        (content_left + 20, info_top + 34),
        info_left_value,
        18,
        TEXT,
        bold=True,
    )
    _draw_text(draw, (mid_x + 20, info_top + 13), "中行发布时间", 11, MUTED)
    published = latest_publish_time(publish_rates) if publish_rates else ""
    _draw_text(
        draw,
        (mid_x + 20, info_top + 37),
        published or "暂无",
        13,
        TEXT,
        bold=True,
    )

    if has_stale and stale_top is not None:
        notice_text = (
            stale_notice.strip()
            if stale_notice and len(stale_notice.strip()) <= 34
            else "提示：实时抓取失败，以上为最近一次成功获取的缓存数据"
        )
        _round_rect(
            draw,
            (content_left, stale_top, content_right, stale_top + stale_height),
            10,
            fill=NOTICE_BG,
            outline=NOTICE_BORDER,
            width=1.0,
        )
        _draw_text(
            draw,
            ((content_left + content_right) / 2, stale_top + stale_height / 2),
            notice_text,
            12,
            GOLD,
            anchor="mm",
        )

    _draw_text(
        draw,
        (content_left, footer_top),
        "数据来源：中国银行官网外汇牌价 · 仅供参考，实际成交以中国银行各渠道为准",
        11,
        MUTED,
    )

    return _finalize(image, width, height)


# ---------------------------------------------------------------------------
# 临时 PNG 落盘与清理
# ---------------------------------------------------------------------------


def default_charts_dir() -> Path:
    if StarTools is not None:
        try:
            return Path(StarTools.get_data_dir("astrbot_plugin_boc_fx")) / "charts"
        except Exception:
            logger.debug("获取 AstrBot 插件数据目录失败，回退图表目录。")
    return default_history_cache_path().parent / "charts"


class ChartRenderer:
    """生成 PNG 到插件数据目录 charts/ 子目录，并清理超过 10 分钟的旧图。"""

    def __init__(
        self,
        charts_dir: Path | str | None = None,
        *,
        max_age_seconds: float = 600.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._charts_dir = Path(charts_dir) if charts_dir is not None else None
        self.max_age_seconds = float(max_age_seconds)
        self._clock = clock or time.time

    @property
    def charts_dir(self) -> Path:
        if self._charts_dir is None:
            self._charts_dir = default_charts_dir()
        return self._charts_dir

    def _cleanup(self, directory: Path) -> None:
        now = self._clock()
        try:
            for path in directory.glob("*.png"):
                try:
                    if now - path.stat().st_mtime > self.max_age_seconds:
                        path.unlink()
                except OSError:
                    continue
        except OSError:
            return

    def _save_image(self, image: Any, prefix: str) -> Path:
        directory = self.charts_dir
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            raise ChartRenderError(f"创建图表临时目录失败：{exc}") from exc
        self._cleanup(directory)
        filename = f"{prefix}_{uuid.uuid4().hex}.png"
        path = directory / filename
        try:
            image.save(path, format="PNG", optimize=True)
        except Exception as exc:
            raise ChartRenderError(f"保存本地图片失败：{exc}") from exc
        return path

    def render_spot_single_card(
        self,
        rate: FXRate,
        *,
        include_cash_and_middle: bool = False,
        fallback_to_cash_when_no_spot: bool = True,
        from_stale_cache: bool = False,
        stale_notice: str = "",
        theme: str = "dark",
    ) -> Path:
        image = build_spot_single_image(
            rate,
            include_cash_and_middle=include_cash_and_middle,
            fallback_to_cash_when_no_spot=fallback_to_cash_when_no_spot,
            from_stale_cache=from_stale_cache,
            stale_notice=stale_notice,
            theme=theme,
        )
        return self._save_image(image, "spot_single")

    def render_spot_overview_card(
        self,
        rates: Mapping[str, FXRate],
        codes: Sequence[str],
        title: str = "中国银行外汇牌价 · 多币种速览",
        *,
        include_cash_and_middle: bool = False,
        fallback_to_cash_when_no_spot: bool = True,
        from_stale_cache: bool = False,
        stale_notice: str = "",
        theme: str = "dark",
    ) -> Path:
        image = build_spot_overview_image(
            rates,
            codes,
            title,
            include_cash_and_middle=include_cash_and_middle,
            fallback_to_cash_when_no_spot=fallback_to_cash_when_no_spot,
            from_stale_cache=from_stale_cache,
            stale_notice=stale_notice,
            theme=theme,
        )
        return self._save_image(image, "spot_overview")

    def render_history_chart(
        self,
        records: Sequence[HistoryRecord],
        currency_label_text: str,
        period_label: str,
        *,
        theme: str = "dark",
    ) -> Path:
        image = build_history_chart_image(
            records, currency_label_text, period_label, theme=theme
        )
        return self._save_image(image, "history")

    def render_conversion_card(
        self,
        amount: Any,
        source_code: str,
        target_code: str | None,
        rates: Mapping[str, FXRate],
        *,
        fallback_to_cash_when_no_spot: bool = True,
        from_stale_cache: bool = False,
        stale_notice: str = "",
        theme: str = "dark",
    ) -> Path:
        image = build_conversion_image(
            amount,
            source_code,
            target_code,
            rates,
            fallback_to_cash_when_no_spot=fallback_to_cash_when_no_spot,
            from_stale_cache=from_stale_cache,
            stale_notice=stale_notice,
            theme=theme,
        )
        return self._save_image(image, "conversion")

    def render_help_card(
        self,
        sections: Sequence[Any],
        *,
        title: str = "中国银行外汇牌价查询 · 使用说明",
        subtitle: str = "",
        footer: str = "",
        theme: str = "dark",
    ) -> Path:
        image = build_help_image(
            sections,
            title=title,
            subtitle=subtitle,
            footer=footer,
            theme=theme,
        )
        return self._save_image(image, "help")


def render_spot_single_card(
    rate: FXRate,
    *,
    charts_dir: Path | str | None = None,
    include_cash_and_middle: bool = False,
    fallback_to_cash_when_no_spot: bool = True,
    from_stale_cache: bool = False,
    stale_notice: str = "",
    theme: str = "dark",
) -> Path:
    return ChartRenderer(charts_dir=charts_dir).render_spot_single_card(
        rate,
        include_cash_and_middle=include_cash_and_middle,
        fallback_to_cash_when_no_spot=fallback_to_cash_when_no_spot,
        from_stale_cache=from_stale_cache,
        stale_notice=stale_notice,
        theme=theme,
    )


def render_spot_overview_card(
    rates: Mapping[str, FXRate],
    codes: Sequence[str],
    title: str = "中国银行外汇牌价 · 多币种速览",
    *,
    charts_dir: Path | str | None = None,
    include_cash_and_middle: bool = False,
    fallback_to_cash_when_no_spot: bool = True,
    from_stale_cache: bool = False,
    stale_notice: str = "",
    theme: str = "dark",
) -> Path:
    return ChartRenderer(charts_dir=charts_dir).render_spot_overview_card(
        rates,
        codes,
        title,
        include_cash_and_middle=include_cash_and_middle,
        fallback_to_cash_when_no_spot=fallback_to_cash_when_no_spot,
        from_stale_cache=from_stale_cache,
        stale_notice=stale_notice,
        theme=theme,
    )


def render_history_chart(
    records: Sequence[HistoryRecord],
    currency_label_text: str,
    period_label: str,
    *,
    charts_dir: Path | str | None = None,
    theme: str = "dark",
) -> Path:
    return ChartRenderer(charts_dir=charts_dir).render_history_chart(
        records, currency_label_text, period_label, theme=theme
    )


def render_conversion_card(
    amount: Any,
    source_code: str,
    target_code: str | None,
    rates: Mapping[str, FXRate],
    *,
    fallback_to_cash_when_no_spot: bool = True,
    from_stale_cache: bool = False,
    stale_notice: str = "",
    theme: str = "dark",
    charts_dir: Path | str | None = None,
) -> Path:
    return ChartRenderer(charts_dir=charts_dir).render_conversion_card(
        amount,
        source_code,
        target_code,
        rates,
        fallback_to_cash_when_no_spot=fallback_to_cash_when_no_spot,
        from_stale_cache=from_stale_cache,
        stale_notice=stale_notice,
        theme=theme,
    )


def render_help_card(
    sections: Sequence[Any],
    *,
    title: str = "中国银行外汇牌价查询 · 使用说明",
    subtitle: str = "",
    footer: str = "",
    theme: str = "dark",
    charts_dir: Path | str | None = None,
) -> Path:
    return ChartRenderer(charts_dir=charts_dir).render_help_card(
        sections,
        title=title,
        subtitle=subtitle,
        footer=footer,
        theme=theme,
    )
