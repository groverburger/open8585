"""Static weekly chart rendering for the published site.

IBD-style weekly charts: high-low-close price bars (~2 years) with 10-
and 40-week moving averages spanning the full window (the price download
carries ~3 years so the 40-week line has runway), a TTM EPS step line, a
relative-strength line vs the S&P 500 indexed to 100 at the window start,
and up/down-colored volume. One scale per panel. Rendered to PNG.
"""

from __future__ import annotations

import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.font_manager as fm  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import yfinance as yf  # noqa: E402

_ASSET_FONTS = Path(__file__).parent.parent / "assets" / "fonts"
_FONT_FAMILY = "sans-serif"
for _ttf in _ASSET_FONTS.glob("*.ttf") if _ASSET_FONTS.exists() else []:
    fm.fontManager.addfont(str(_ttf))
    _FONT_FAMILY = "Berkeley Mono"

# Validated reference palette (dataviz skill); light mode.
C = {
    "surface": "#fcfcfb",
    "ink": "#0b0b0b",
    "ink2": "#52514e",
    "muted": "#898781",
    "grid": "#e1e0d9",
    "baseline": "#c3c2b7",
    "up": "#2a78d6",  # diverging cool pole
    "down": "#e34948",  # diverging warm pole
    "ma10": "#eda100",  # categorical slot 3 (direct-labeled: relief rule)
    "ma40": "#4a3aa7",  # categorical slot 5
    "rs": "#1baf7a",  # categorical slot 2 (own labeled panel)
    "eps": "#eb6834",  # categorical slot 8 (own labeled panel)
}

WEEKS = 104
BENCH_CACHE_HOURS = 20

plt.rcParams.update(
    {
        "font.family": _FONT_FAMILY,
        "font.size": 8.5,
        "axes.edgecolor": C["baseline"],
        "axes.linewidth": 0.8,
        "xtick.color": C["muted"],
        "ytick.color": C["muted"],
        "text.color": C["ink"],
    }
)


def get_benchmark(cache_path: Path, lookback_days: int = 900, through: pd.Timestamp | None = None) -> pd.Series:
    """S&P 500 daily closes for the RS line, parquet-cached. A cache that does
    not reach `through` is refreshed whatever its age."""
    cache_path = Path(cache_path)
    if cache_path.exists() and (time.time() - cache_path.stat().st_mtime) / 3600 < BENCH_CACHE_HOURS:
        cached = pd.read_parquet(cache_path)["close"]
        if through is None or cached.index.max() >= through:
            return cached
    start = (pd.Timestamp.today() - pd.Timedelta(days=lookback_days)).date()
    for attempt in range(3):
        raw = yf.download("^GSPC", start=str(start), auto_adjust=True, progress=False)
        close = raw["Close"]
        if isinstance(close, pd.DataFrame):  # multi-index single ticker
            close = close.iloc[:, 0]
        if close.notna().any():
            break
        time.sleep(15 * (attempt + 1))
    else:
        # an empty frame (e.g. rate-limited) would blank every RS line
        raise RuntimeError("S&P 500 benchmark download returned no data")
    close.index = pd.to_datetime(close.index).tz_localize(None)
    out = close.rename("close").to_frame()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    out.to_parquet(cache_path)
    return out["close"]


def weekly_bars(daily: pd.DataFrame) -> pd.DataFrame:
    """Resample tidy daily OHLCV (date-indexed) to weekly bars."""
    return (
        daily.resample("W-FRI")
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
             close=("close", "last"), volume=("volume", "sum"))
        .dropna(subset=["close"])
    )


def _style_axis(ax):
    ax.set_facecolor(C["surface"])
    ax.grid(True, axis="y", color=C["grid"], linewidth=0.6)
    ax.tick_params(length=0)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)


def render_chart(symbol: str, name: str, daily: pd.DataFrame, spx: pd.Series,
                 out_path: Path, eps_ttm: pd.Series | None = None) -> None:
    """Render one weekly chart PNG. `daily` is date-indexed OHLCV;
    `eps_ttm` is trailing-twelve-month EPS indexed by report date."""
    wk_all = weekly_bars(daily)
    wk_all["ma10"] = wk_all["close"].rolling(10).mean()
    wk_all["ma40"] = wk_all["close"].rolling(40).mean()
    wk = wk_all.tail(WEEKS)
    if len(wk) < 8:
        return
    x = np.arange(len(wk))
    up = (wk["close"] >= wk["close"].shift(1).fillna(wk["open"])).to_numpy()
    bar_colors = np.where(up, C["up"], C["down"])

    spx_wk = spx.resample("W-FRI").last().reindex(wk.index).ffill()
    rs = (wk["close"] / spx_wk).to_numpy()
    rs = rs / rs[0] * 100  # indexed to 100 at the window start

    has_eps = eps_ttm is not None and len(eps_ttm) >= 2

    fig = plt.figure(figsize=(8.6, 6.0 if has_eps else 5.6), dpi=110)
    fig.patch.set_facecolor(C["surface"])
    heights = [5.2, 1.0, 1.0, 1.4] if has_eps else [5.2, 1.15, 1.5]
    gs = fig.add_gridspec(len(heights), 1, height_ratios=heights, hspace=0.07,
                          left=0.055, right=0.93, top=0.9, bottom=0.07)
    axp = fig.add_subplot(gs[0])
    axe = fig.add_subplot(gs[1], sharex=axp) if has_eps else None
    axr = fig.add_subplot(gs[2 if has_eps else 1], sharex=axp)
    axv = fig.add_subplot(gs[3 if has_eps else 2], sharex=axp)

    # price panel: high-low bars with a close tick, log scale
    axp.vlines(x, wk["low"], wk["high"], colors=bar_colors, linewidth=1.0)
    axp.hlines(wk["close"], x, x + 0.45, colors=bar_colors, linewidth=1.0)
    axp.plot(x, wk["ma10"], color=C["ma10"], linewidth=1.4)
    axp.plot(x, wk["ma40"], color=C["ma40"], linewidth=1.4)
    hi52 = wk["high"].tail(52).max()
    axp.axhline(hi52, color=C["muted"], linewidth=0.7, linestyle=(0, (4, 3)))
    axp.set_yscale("log")
    lo, hi = wk["low"].min() * 0.97, wk["high"].max() * 1.03
    ticks = [t for t in
             (0.5, 1, 2, 3, 5, 7, 10, 15, 20, 30, 40, 60, 80, 100, 150, 200,
              300, 400, 600, 800, 1000, 1500, 2000, 3000)
             if lo <= t <= hi]
    if len(ticks) >= 2:
        axp.yaxis.set_major_locator(plt.FixedLocator(ticks))
    axp.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"{v:g}"))
    axp.yaxis.set_minor_locator(plt.NullLocator())
    axp.yaxis.set_minor_formatter(plt.NullFormatter())
    axp.set_ylim(lo, hi)
    _style_axis(axp)
    plt.setp(axp.get_xticklabels(), visible=False)

    # direct labels (relief rule for the amber line)
    def edge_label(yval, text, color):
        axp.annotate(text, (len(wk) - 1, yval), xytext=(6, 0), textcoords="offset points",
                     color=color, fontsize=7.5, va="center", fontweight="bold",
                     annotation_clip=False)

    if np.isfinite(wk["ma10"].iloc[-1]):
        edge_label(wk["ma10"].iloc[-1], "10w", C["ma10"])
    if np.isfinite(wk["ma40"].iloc[-1]):
        edge_label(wk["ma40"].iloc[-1], "40w", C["ma40"])
    edge_label(hi52, "52w high", C["muted"])

    # EPS panel: trailing-twelve-month EPS as a step line, own $ scale
    if axe is not None:
        # reports before the window collapse to their latest value at x=0;
        # plotting each one there drew a vertical line through all history
        pre = eps_ttm[eps_ttm.index <= wk.index[0]]
        xs, vals = ([0], [pre.iloc[-1]]) if len(pre) else ([], [])
        inside = eps_ttm[eps_ttm.index > wk.index[0]]
        for p, v in zip(wk.index.searchsorted(inside.index), inside.to_numpy()):
            if p < len(wk):
                xs.append(p)
                vals.append(v)
        if xs:
            xs.append(len(wk) - 1)
            vals.append(vals[-1])
            axe.plot(xs, vals, color=C["eps"], linewidth=1.3, drawstyle="steps-post")
            lo_e, hi_e = min(vals), max(vals)
            pad = (hi_e - lo_e) * 0.25 or abs(hi_e) * 0.2 or 1
            axe.set_ylim(lo_e - pad, hi_e + pad)
        axe.text(0.005, 0.8, "EPS (ttm)", transform=axe.transAxes,
                 color=C["ink2"], fontsize=7)
        axe.yaxis.set_major_locator(plt.MaxNLocator(3, prune="both"))
        axe.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"{v:.2f}"))
        axe.tick_params(labelsize=6.5)
        _style_axis(axe)
        plt.setp(axe.get_xticklabels(), visible=False)

    # RS panel (own scale, indexed to 100 at window start)
    axr.plot(x, rs, color=C["rs"], linewidth=1.3)
    axr.text(0.005, 0.8, "RS line (vs S&P 500, start=100)", transform=axr.transAxes,
             color=C["ink2"], fontsize=7)
    axr.yaxis.set_major_locator(plt.MaxNLocator(3, prune="both"))
    axr.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"{v:.0f}"))
    axr.tick_params(labelsize=6.5)
    _style_axis(axr)
    plt.setp(axr.get_xticklabels(), visible=False)

    # volume panel
    axv.bar(x, wk["volume"], color=bar_colors, alpha=0.55, width=0.75)
    axv.plot(x, wk["volume"].rolling(10).mean(), color=C["muted"], linewidth=1.0)
    axv.set_yticks([])
    axv.text(0.005, 0.78, "weekly volume · 10w avg", transform=axv.transAxes,
             color=C["ink2"], fontsize=7)
    _style_axis(axv)

    # quarterly x labels
    months = wk.index.to_period("Q").astype(str)
    ticks = [i for i in range(1, len(wk)) if months[i] != months[i - 1]]
    axv.set_xticks(ticks)
    axv.set_xticklabels([wk.index[i].strftime("%b %y") for i in ticks], fontsize=7)
    axp.set_xlim(-1, len(wk) + 4)

    last, prev = wk["close"].iloc[-1], wk["close"].iloc[-2]
    chg = (last / prev - 1) * 100
    fig.text(0.055, 0.945, f"{symbol}", fontsize=13, fontweight="bold", color=C["ink"])
    fig.text(0.055, 0.912, name[:60], fontsize=8, color=C["ink2"])
    fig.text(0.93, 0.945, f"{last:,.2f}  {chg:+.1f}% wk", fontsize=10, ha="right",
             color=C["ink"])
    fig.text(0.93, 0.912, "weekly · 2y · log scale", fontsize=7.5, ha="right", color=C["muted"])

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, facecolor=C["surface"])
    plt.close(fig)


TAGLINE = "The 85-85 growth screen, rebuilt in the open"


def render_og_card(out_path: Path, n_stocks: int, n_universe: int) -> None:
    """1200x630 OpenGraph card: wordmark left, brand-styled weekly chart right."""
    rng = np.random.default_rng(858585)
    fig = plt.figure(figsize=(12, 6.3), dpi=100)
    fig.patch.set_facecolor(C["surface"])
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_axis_off()
    ax.set_xlim(0, 12)
    ax.set_ylim(0, 6.3)

    # ---- right panel: a polished mini weekly chart in the house style ----
    n = 40
    x0, x1, y0, y1 = 7.1, 11.55, 1.5, 5.35
    xs = np.linspace(x0, x1, n)
    drift = np.linspace(0, 1, n) ** 1.35 * 2.1
    noise = np.cumsum(rng.normal(0, 0.11, n))
    noise -= np.linspace(noise[0], noise[-1], n)  # pin endpoints
    close = y0 + 0.55 + drift + noise * 0.55
    close = np.clip(close, y0 + 0.25, y1 - 0.15)
    rngs = rng.uniform(0.09, 0.30, n)
    hi = close + rngs * 0.6
    lo = close - rngs * 0.6
    up = np.r_[True, np.diff(close) >= 0]
    ma = pd.Series(close).rolling(8, min_periods=1).mean().to_numpy()
    bw = (x1 - x0) / n
    for xi, h, l, c, u in zip(xs, hi, lo, close, up):
        col = C["up"] if u else C["down"]
        ax.plot([xi, xi], [l, h], color=col, lw=3.0, solid_capstyle="round", zorder=3)
        ax.plot([xi, xi + bw * 0.42], [c, c], color=col, lw=3.0, zorder=3)
    ax.plot(xs, ma, color=C["ma10"], lw=3.2, zorder=4, solid_capstyle="round")
    ax.axhline(max(hi) + 0.06, xmin=x0 / 12, xmax=(x1 + 0.25) / 12,
               color=C["muted"], lw=1.4, linestyle=(0, (5, 4)), zorder=2)
    ax.text(x1, max(hi) + 0.17, "52w high", fontsize=11, color=C["muted"], ha="right")
    # volume band under the chart
    vol = rng.uniform(0.12, 0.5, n) * (1 + drift / 3)
    for xi, v, u in zip(xs, vol, up):
        col = C["up"] if u else C["down"]
        ax.plot([xi, xi], [0.55, 0.55 + v * 0.9], color=col, lw=3.0, alpha=0.45,
                solid_capstyle="round")

    # ---- left panel: wordmark and copy ----
    ax.text(0.62, 4.62, "open", fontsize=64, fontweight="bold", color=C["ink"])
    ax.text(3.03, 4.62, "8585", fontsize=64, fontweight="bold", color=C["up"])
    ax.plot([0.66, 6.3], [4.32, 4.32], color=C["grid"], lw=2)
    ax.text(0.64, 3.78, "The 85-85 growth screen,", fontsize=25, color=C["ink"])
    ax.text(0.64, 3.32, "rebuilt in the open", fontsize=25, color=C["ink"])
    ax.text(0.64, 2.42,
            "RS · EPS · A/D ratings for every US stock.\n"
            "Formulas public. Validated against the\n"
            "commercial originals. Recomputed weekly.",
            fontsize=15.5, color=C["ink2"], linespacing=1.65, va="top")
    # stat chip
    chip = f"{n_stocks} stocks this week · {n_universe:,} rated"
    ax.text(0.64, 0.62, chip, fontsize=13.5, color=C["ink2"],
            bbox=dict(boxstyle="round,pad=0.55", facecolor="#f4f3f0",
                      edgecolor=C["grid"], linewidth=1.2))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, facecolor=C["surface"])
    plt.close(fig)
