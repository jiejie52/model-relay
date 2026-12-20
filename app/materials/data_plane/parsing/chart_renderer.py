from __future__ import annotations

import hashlib
import io
import math
from typing import Any

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties, fontManager


from pathlib import Path

_CJK_FONT_CANDIDATES = (
    "WenQuanYi Micro Hei",
    "WenQuanYi Zen Hei",
    "Noto Sans CJK SC",
    "Noto Sans SC",
    "Source Han Sans SC",
    "Microsoft YaHei",
    "SimHei",
    "PingFang SC",
    "STHeiti",
    "DejaVu Sans",
)
_CJK_FONT_FILES = (
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansSC-Regular.otf",
)

_CACHED_FONT_PROP: FontProperties | None = None
_CACHED_IS_CJK: bool | None = None
_COLOR_PALETTE = ("#2563EB", "#0D9488", "#D97706", "#DC2626", "#7C3AED", "#059669", "#DB2777", "#4F46E5")
MAX_CHART_POINTS = 200
MAX_CHART_SERIES = 12


def resolve_chart_font_properties() -> tuple[FontProperties, bool]:
    """Resolve the best available CJK-capable font without relying on global pyplot state."""
    global _CACHED_FONT_PROP, _CACHED_IS_CJK
    if _CACHED_FONT_PROP is not None and _CACHED_IS_CJK is not None:
        return _CACHED_FONT_PROP, _CACHED_IS_CJK

    installed = {f.name for f in fontManager.ttflist if getattr(f, "name", None)}
    chosen: str | None = None
    is_cjk = False
    for candidate in _CJK_FONT_CANDIDATES:
        if candidate in installed:
            chosen = candidate
            is_cjk = candidate != "DejaVu Sans"
            break
    if chosen is None:
        for name in sorted(installed):
            low = name.lower()
            if any(token in low for token in ("wqy", "cjk", "yahei", "simhei", "pingfang", "noto sans")):
                chosen = name
                is_cjk = True
                break
    prop: FontProperties | None = None
    if not is_cjk:
        for font_path in _CJK_FONT_FILES:
            if Path(font_path).is_file():
                prop = FontProperties(fname=font_path)
                is_cjk = True
                break
    if prop is None:
        prop = FontProperties(family=chosen or "DejaVu Sans")
    _CACHED_FONT_PROP = prop
    _CACHED_IS_CJK = is_cjk
    return prop, is_cjk


def _ascii_minus_formatter(val: float, _pos: Any = None) -> str:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(f):
        return ""
    if abs(f) < 1e-12:
        return "0"
    if f.is_integer():
        return str(int(f)).replace("\u2212", "-")
    return f"{f:g}".replace("\u2212", "-")


def _finite_or_default(value: Any, *, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _format_categories(cats: list[str], count: int) -> list[str]:
    out: list[str] = []
    seen: dict[str, int] = {}
    for i in range(count):
        raw = str(cats[i]).strip() if i < len(cats) else str(i + 1)
        if len(raw) > 20:
            raw = raw[:19] + "…"
        label = raw or str(i + 1)
        prev = seen.get(label, 0)
        seen[label] = prev + 1
        if prev > 0:
            label = f"{label} ({prev + 1})"
        out.append(label)
    return out


def render_chart_png(info: dict[str, Any], *, dpi: int = 150) -> tuple[bytes, int, int, list[str]]:
    """Render parsed OOXML chart data into PNG bytes via stateless Figure/FigureCanvasAgg.

    Returns (png_bytes, width_px, height_px, warnings).
    Never imports or calls matplotlib.pyplot so multi-thread/process workers remain isolated.
    """
    warnings: list[str] = []
    font_prop, has_cjk = resolve_chart_font_properties()
    if not has_cjk:
        warnings.append("CJK_FONT_MISSING")

    ctype = str(info.get("chart_type") or "unknown").lower()
    raw_series = list(info.get("series") or [])
    if len(raw_series) > MAX_CHART_SERIES:
        raw_series = raw_series[:MAX_CHART_SERIES]
        warnings.append("CHART_DATA_CAPPED")
    series = raw_series
    title = str(info.get("title") or "").strip()

    fig = Figure(figsize=(8.2, 4.6), dpi=max(72, min(int(dpi or 150), 300)))
    try:
        canvas = FigureCanvasAgg(fig)
        if ctype == "radar":
            ax = fig.add_subplot(111, projection="polar")
        else:
            ax = fig.add_subplot(111)
            ax.yaxis.set_major_formatter(_ascii_minus_formatter)
            ax.xaxis.set_major_formatter(_ascii_minus_formatter)

        if not series:
            ax.axis("off")
            msg = title or "Chart (no numeric series extracted)"
            ax.text(0.5, 0.5, msg, ha="center", va="center", fontsize=12, fontproperties=font_prop)
            warnings.append("CHART_EMPTY_SERIES_FALLBACK")
        elif ctype in {"bar", "column"}:
            n_series = len(series)
            raw_max_len = max((len(s.get("values") or []) for s in series), default=0)
            if raw_max_len > MAX_CHART_POINTS:
                warnings.append("CHART_DATA_CAPPED")
            max_len = min(raw_max_len, MAX_CHART_POINTS)
            if max_len == 0:
                ax.axis("off")
                ax.text(0.5, 0.5, title or "Bar Chart (empty values)", ha="center", va="center", fontproperties=font_prop)
                warnings.append("CHART_EMPTY_VALUES_FALLBACK")
            else:
                cats = _format_categories(list(series[0].get("categories") or []), max_len)
                x_positions = list(range(max_len))
                total_width = 0.78
                bar_width = total_width / max(1, n_series)
                for s_idx, ser in enumerate(series):
                    vals = [_finite_or_default(v, default=0.0) for v in (ser.get("values") or [])[:max_len]]
                    if len(vals) < max_len:
                        vals.extend([0.0] * (max_len - len(vals)))
                    offset = (s_idx - (n_series - 1) / 2.0) * bar_width
                    xs = [x + offset for x in x_positions]
                    color = _COLOR_PALETTE[s_idx % len(_COLOR_PALETTE)]
                    ax.bar(xs, vals, width=bar_width * 0.92, label=str(ser.get("name") or f"Series {s_idx + 1}"), color=color)
                ax.axhline(0, color="#94A3B8", linewidth=0.8)
                ax.set_xticks(x_positions)
                ax.set_xticklabels(cats, rotation=25 if max_len > 4 else 0, ha="right" if max_len > 4 else "center", fontproperties=font_prop)
                for lbl in ax.get_yticklabels():
                    lbl.set_fontproperties(font_prop)
                if n_series > 1:
                    ax.legend(prop=font_prop, frameon=False)
                ax.grid(axis="y", linestyle="--", alpha=0.35)
        elif ctype in {"pie", "doughnut"}:
            ser = series[0]
            raw_list = list(ser.get("values") or [])
            if len(raw_list) > MAX_CHART_POINTS:
                warnings.append("CHART_DATA_CAPPED")
            raw_vals = [_finite_or_default(v, default=0.0) for v in raw_list[:MAX_CHART_POINTS]]
            cats = _format_categories(list(ser.get("categories") or []), len(raw_vals))
            has_negative = any(v < 0 for v in raw_vals)
            positive_sum = sum(v for v in raw_vals if v > 0)
            if not raw_vals or positive_sum <= 0 or has_negative:
                warnings.append("PIE_NON_POSITIVE_FALLBACK_TO_BAR")
                xs = list(range(len(raw_vals)))
                ax.barh(xs, raw_vals, color=_COLOR_PALETTE[0])
                ax.axvline(0, color="#94A3B8", linewidth=0.8)
                ax.set_yticks(xs)
                ax.set_yticklabels(cats, fontproperties=font_prop)
                for lbl in ax.get_xticklabels():
                    lbl.set_fontproperties(font_prop)
            else:
                wedge_props = {"width": 0.45} if ctype == "doughnut" else None
                _wedges, texts, autotexts = ax.pie(
                    raw_vals,
                    labels=cats,
                    autopct="%1.1f%%",
                    colors=[_COLOR_PALETTE[i % len(_COLOR_PALETTE)] for i in range(len(raw_vals))],
                    wedgeprops=wedge_props,
                )
                for t in list(texts) + list(autotexts):
                    t.set_fontproperties(font_prop)
        elif ctype == "scatter":
            plotted = False
            for s_idx, ser in enumerate(series):
                x_raw = list(ser.get("x_values") or [])
                y_raw = list(ser.get("y_values") or [])
                if len(x_raw) > MAX_CHART_POINTS or len(y_raw) > MAX_CHART_POINTS:
                    warnings.append("CHART_DATA_CAPPED")
                pairs: list[tuple[float, float]] = []
                for xv, yv in zip(x_raw[:MAX_CHART_POINTS], y_raw[:MAX_CHART_POINTS]):
                    if xv is None or yv is None:
                        continue
                    try:
                        fx, fy = float(xv), float(yv)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(fx) and math.isfinite(fy):
                        pairs.append((fx, fy))
                if pairs:
                    plotted = True
                    ax.scatter(
                        [p[0] for p in pairs],
                        [p[1] for p in pairs],
                        label=str(ser.get("name") or f"Series {s_idx + 1}"),
                        color=_COLOR_PALETTE[s_idx % len(_COLOR_PALETTE)],
                    )
            for lbl in list(ax.get_xticklabels()) + list(ax.get_yticklabels()):
                lbl.set_fontproperties(font_prop)
            if not plotted:
                warnings.append("CHART_EMPTY_SCATTER_FALLBACK")
            elif len(series) > 1:
                ax.legend(prop=font_prop, frameon=False)
            ax.grid(True, linestyle="--", alpha=0.35)
        elif ctype == "area":
            raw_max_len = max((len(s.get("values") or []) for s in series), default=0)
            if raw_max_len > MAX_CHART_POINTS:
                warnings.append("CHART_DATA_CAPPED")
            max_len = min(raw_max_len, MAX_CHART_POINTS)
            cats = _format_categories(list(series[0].get("categories") or []), max_len)
            xs = list(range(max_len))
            for s_idx, ser in enumerate(series):
                vals = [_finite_or_default(v, default=0.0) for v in (ser.get("values") or [])[:max_len]]
                if len(vals) < max_len:
                    vals.extend([0.0] * (max_len - len(vals)))
                color = _COLOR_PALETTE[s_idx % len(_COLOR_PALETTE)]
                ax.plot(xs, vals, marker="o", label=str(ser.get("name") or f"Series {s_idx + 1}"), color=color)
                ax.fill_between(xs, vals, alpha=0.18, color=color)
            ax.set_xticks(xs)
            ax.set_xticklabels(cats, rotation=25 if max_len > 4 else 0, ha="right" if max_len > 4 else "center", fontproperties=font_prop)
            for lbl in ax.get_yticklabels():
                lbl.set_fontproperties(font_prop)
            if len(series) > 1:
                ax.legend(prop=font_prop, frameon=False)
            ax.grid(axis="y", linestyle="--", alpha=0.35)
        elif ctype == "radar":
            raw_max_len = max((len(s.get("values") or []) for s in series), default=0)
            max_len = min(raw_max_len, MAX_CHART_POINTS)
            if max_len < 3:
                ax.set_axis_off()
                ax.text(0.5, 0.5, title or "Radar Chart (insufficient dimensions)", ha="center", va="center", fontproperties=font_prop)
                warnings.append("CHART_EMPTY_VALUES_FALLBACK")
            else:
                cats = _format_categories(list(series[0].get("categories") or []), max_len)
                angles = [n / float(max_len) * 2.0 * math.pi for n in range(max_len)]
                angles_closed = angles + angles[:1]
                for s_idx, ser in enumerate(series):
                    vals = [_finite_or_default(v, default=0.0) for v in (ser.get("values") or [])[:max_len]]
                    if len(vals) < max_len:
                        vals.extend([0.0] * (max_len - len(vals)))
                    vals_closed = vals + vals[:1]
                    color = _COLOR_PALETTE[s_idx % len(_COLOR_PALETTE)]
                    ax.plot(angles_closed, vals_closed, linewidth=1.6, label=str(ser.get("name") or f"Series {s_idx + 1}"), color=color)
                    ax.fill(angles_closed, vals_closed, alpha=0.12, color=color)
                ax.set_xticks(angles)
                ax.set_xticklabels(cats, fontproperties=font_prop)
                if len(series) > 1:
                    ax.legend(prop=font_prop, frameon=False)
        else:
            raw_max_len = max((len(s.get("values") or []) for s in series), default=0)
            if raw_max_len > MAX_CHART_POINTS:
                warnings.append("CHART_DATA_CAPPED")
            max_len = min(raw_max_len, MAX_CHART_POINTS)
            cats = _format_categories(list(series[0].get("categories") or []), max_len)
            xs = list(range(max_len))
            for s_idx, ser in enumerate(series):
                vals = [_finite_or_default(v, default=float("nan")) for v in (ser.get("values") or [])[:max_len]]
                if len(vals) < max_len:
                    vals.extend([float("nan")] * (max_len - len(vals)))
                ax.plot(
                    xs,
                    vals,
                    marker="o",
                    linewidth=1.8,
                    label=str(ser.get("name") or f"Series {s_idx + 1}"),
                    color=_COLOR_PALETTE[s_idx % len(_COLOR_PALETTE)],
                )
            ax.set_xticks(xs)
            ax.set_xticklabels(cats, rotation=25 if max_len > 4 else 0, ha="right" if max_len > 4 else "center", fontproperties=font_prop)
            for lbl in ax.get_yticklabels():
                lbl.set_fontproperties(font_prop)
            if len(series) > 1:
                ax.legend(prop=font_prop, frameon=False)
            ax.grid(axis="y", linestyle="--", alpha=0.35)

        if title:
            ax.set_title(title, fontproperties=font_prop, fontsize=12, pad=10)

        fig.tight_layout()
        canvas.draw()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        png_bytes = buf.getvalue()
        width_px, height_px = canvas.get_width_height()
        return png_bytes, int(width_px), int(height_px), warnings
    finally:
        fig.clear()


def image_dimensions_or_normalize(
    raw_bytes: bytes,
    *,
    mime_type: str,
    original_ext: str = "",
) -> tuple[bytes, str, str, int | None, int | None, bool]:
    """Inspect image bytes with Pillow; convert BMP/TIFF raster formats to PNG when possible.

    Returns (data, mime_type, extension, width, height, converted).
    When Pillow cannot decode vector formats (WMF/EMF/SVG), preserves original extension and returns None dims.
    """
    low_mime = str(mime_type or "").lower()
    passthrough_mimes = {"image/png", "image/jpeg", "image/webp", "image/gif"}
    ext_by_mime = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as img:
            width, height = img.size
            fmt = str(img.format or "").upper()
            resolved_mime = {
                "PNG": "image/png",
                "JPEG": "image/jpeg",
                "WEBP": "image/webp",
                "GIF": "image/gif",
            }.get(fmt)
            if resolved_mime in passthrough_mimes:
                return raw_bytes, resolved_mime, ext_by_mime[resolved_mime], width, height, False
            rgb = img.convert("RGBA" if "A" in img.getbands() else "RGB")
            out = io.BytesIO()
            rgb.save(out, format="PNG")
            return out.getvalue(), "image/png", ".png", width, height, True
    except Exception:
        fallback_ext = original_ext if original_ext else ext_by_mime.get(low_mime, ".bin")
        return raw_bytes, (low_mime or "application/octet-stream"), fallback_ext, None, None, False


def bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
