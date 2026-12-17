"""
Matplotlib chart rendering. Imported ONLY by chart_worker.py, which runs
as a short-lived subprocess, so matplotlib/numpy/font memory is released
when the worker exits instead of staying resident in the bot process.
Do not import this module from bot.py/admin.py/aqi_api.py; use chart.py.
"""
import functools
import io
import threading

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib import font_manager

from aqi_api import POLLUTANTS, get_county_summary, pollutant_color

for _f in ["Noto Sans CJK TC", "Microsoft JhengHei", "PingFang TC", "Heiti TC", "Arial Unicode MS"]:
    if any(_f in x.name for x in font_manager.fontManager.ttflist):
        plt.rcParams["font.family"] = _f
        break
plt.rcParams["axes.unicode_minus"] = False

BG = "#0f172a"
CARD = "#1e293b"
TEXT = "#f8fafc"
MUTED = "#94a3b8"
GRID = "#334155"

_PLOT_LOCK = threading.Lock()

# Rendered chart bytes, keyed by chart type + inputs + data publish time.
# The shared charts (overview, ranking, compare) are identical for every
# user until the data changes, so re-rendering them per user is wasted work.
_CHART_CACHE: dict[tuple, bytes] = {}
_CHART_CACHE_LOCK = threading.Lock()
_CHART_CACHE_MAX_ENTRIES = 32
_CHART_CACHE_STATS = {"hits": 0, "misses": 0}


def clear_chart_cache() -> None:
    with _CHART_CACHE_LOCK:
        _CHART_CACHE.clear()
        _CHART_CACHE_STATS["hits"] = 0
        _CHART_CACHE_STATS["misses"] = 0


def get_chart_cache_info() -> dict:
    with _CHART_CACHE_LOCK:
        return {
            "entries": len(_CHART_CACHE),
            "hits": _CHART_CACHE_STATS["hits"],
            "misses": _CHART_CACHE_STATS["misses"],
        }


def _sites_fingerprint(sites: list[dict] | None) -> tuple:
    if not sites:
        return ()
    return tuple(
        (
            s.get("county", ""),
            s.get("sitename", ""),
            s.get("aqi"),
            s.get("pm25"),
            s.get("pm10"),
            s.get("o3"),
            s.get("no2"),
            s.get("so2"),
            s.get("co"),
            s.get("publishtime", ""),
        )
        for s in sites
    )


def _cached_chart(key: tuple, render_fn):
    """Return a fresh BytesIO for a cached render, or render and store it."""
    with _CHART_CACHE_LOCK:
        cached = _CHART_CACHE.get(key)
        if cached is not None:
            _CHART_CACHE_STATS["hits"] += 1
            return io.BytesIO(cached)
        _CHART_CACHE_STATS["misses"] += 1
    buf = render_fn()
    data = buf.getvalue()
    with _CHART_CACHE_LOCK:
        _CHART_CACHE[key] = data
        while len(_CHART_CACHE) > _CHART_CACHE_MAX_ENTRIES:
            _CHART_CACHE.pop(next(iter(_CHART_CACHE)))
    return io.BytesIO(data)


def warm_shared_charts(all_sites: list[dict]) -> None:
    """Pre-render the two charts shared by all users for this data snapshot.
    Safe to call on every refresh: cache hits make it a no-op."""
    if not all_sites:
        return
    make_overview_chart(all_sites)
    make_ranking_chart(all_sites)


def _cached_plot(key_fn):
    """Cache a chart render by a key derived from its arguments. A cache
    hit skips Matplotlib entirely; a miss renders under the plot lock."""

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            key = key_fn(*args, **kwargs)
            return _cached_chart(key, lambda: fn(*args, **kwargs))

        return wrapper

    return decorator


def _locked_plot(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _PLOT_LOCK:
            try:
                return fn(*args, **kwargs)
            finally:
                plt.close("all")
    return wrapper


def _aqi_color(aqi):
    if aqi is None:
        return "#64748b"
    if aqi <= 50:
        return "#22c55e"
    if aqi <= 100:
        return "#eab308"
    if aqi <= 150:
        return "#f97316"
    if aqi <= 200:
        return "#ef4444"
    if aqi <= 300:
        return "#a855f7"
    return "#991b1b"


def _avg(vals):
    clean = [v for v in vals if v is not None]
    return round(sum(clean) / len(clean), 1) if clean else 0


def _style_ax(ax):
    ax.set_facecolor(CARD)
    ax.tick_params(colors=TEXT, labelsize=9.2)
    ax.xaxis.label.set_color(MUTED)
    ax.yaxis.label.set_color(MUTED)
    for spine in ["top", "right"]:
        ax.spines[spine].set_visible(False)
    for spine in ["bottom", "left"]:
        ax.spines[spine].set_color(GRID)
    ax.grid(axis="y", linestyle="--", alpha=0.35, color=GRID)
    ax.set_axisbelow(True)


def _short_site_label(s: dict) -> str:
    c2 = s["county"][:2]
    name = s["sitename"]
    return name if name.startswith(c2) else f"{c2}·{name}"


@_cached_plot(lambda sites, all_sites, custom_title=None: ("comparison", _sites_fingerprint(sites), _sites_fingerprint(all_sites), custom_title or ""))
@_locked_plot
def make_comparison_chart(sites: list[dict], all_sites: list[dict], custom_title: str = None) -> io.BytesIO:
    avg_aqi = _avg([s["aqi"] for s in all_sites])
    avg_pm = _avg([s["pm25"] for s in all_sites])
    county = sites[0]["county"]
    pubtime = sites[0].get("publishtime") or ""

    if len(sites) == 1:
        s = sites[0]
        valid = [x for x in all_sites if x["aqi"] is not None]
        max_s = max(valid, key=lambda x: x["aqi"])
        min_s = min(valid, key=lambda x: x["aqi"])
        labels = [
            f"{s['sitename']}\n(本測站)",
            "全臺平均",
            f"{max_s['sitename']}\n(全臺最高)",
            f"{min_s['sitename']}\n(全臺最低)",
        ]
        aqi_vals = [s["aqi"] or 0, avg_aqi, max_s["aqi"] or 0, min_s["aqi"] or 0]
        pm_vals = [s["pm25"] or 0, avg_pm, max_s["pm25"] or 0, min_s["pm25"] or 0]
        title = custom_title or f"{county}（官方 1 站）與全臺基準對比"
    else:
        ordered = sorted(sites, key=lambda x: (x["aqi"] is not None, x["aqi"] or 0), reverse=True)
        labels = [
            f"{s['sitename']}\n({s['distance_km']}km)" if "distance_km" in s else s["sitename"]
            for s in ordered
        ]
        aqi_vals = [s["aqi"] or 0 for s in ordered]
        pm_vals = [s["pm25"] or 0 for s in ordered]
        title = custom_title or f"{county}各官方測站空品儀表板（共 {len(sites)} 站）"

    fig = plt.figure(figsize=(8.6, 7.8), dpi=160, facecolor=BG)
    gs = fig.add_gridspec(2, 2, height_ratios=[1.15, 1.0], width_ratios=[1.5, 1.0], hspace=0.45, wspace=0.25)

    ax_aqi = fig.add_subplot(gs[0, :])
    ax_pm = fig.add_subplot(gs[1, 0])
    ax_pol = fig.add_subplot(gs[1, 1])

    fig.suptitle(title, fontsize=14, fontweight="bold", color=TEXT, y=0.965)
    fig.text(0.5, 0.922, f"更新時間：{pubtime}　｜　全臺即時均值 AQI {avg_aqi} / PM2.5 {avg_pm} μg/m³",
             ha="center", fontsize=9.5, color=MUTED)

    _style_ax(ax_aqi)
    bars1 = ax_aqi.bar(labels, aqi_vals, color=[_aqi_color(v if v > 0 else None) for v in aqi_vals], width=0.58)
    ax_aqi.set_title("空氣品質指標 AQI（依環境部官方分級著色）", fontsize=11, pad=8, loc="left", color=TEXT)
    ax_aqi.set_ylabel("AQI")
    ymax1 = max(max(aqi_vals, default=50), avg_aqi) * 1.24 + 8
    ax_aqi.set_ylim(0, ymax1)
    ax_aqi.axhline(avg_aqi, color="#38bdf8", linestyle="--", linewidth=1.4, label=f"全臺平均 ({avg_aqi})")
    leg = ax_aqi.legend(loc="upper right", facecolor=BG, edgecolor=GRID, fontsize=9)
    for t in leg.get_texts():
        t.set_color(TEXT)
    for bar, v in zip(bars1, aqi_vals):
        ax_aqi.text(bar.get_x() + bar.get_width() / 2, v + ymax1 * 0.02, f"{v:g}",
                    ha="center", va="bottom", fontsize=9 if len(labels) <= 8 else 8, fontweight="bold", color=TEXT)
    if len(labels) > 7:
        ax_aqi.tick_params(axis="x", rotation=28, labelsize=8.2)

    _style_ax(ax_pm)
    bars2 = ax_pm.bar(labels, pm_vals, color="#6366f1", width=0.58)
    ax_pm.set_title("細懸浮微粒 PM2.5 (μg/m³)", fontsize=10.5, pad=8, loc="left", color=TEXT)
    ymax2 = max(max(pm_vals, default=15), avg_pm) * 1.25 + 3
    ax_pm.set_ylim(0, ymax2)
    ax_pm.axhline(avg_pm, color="#f43f5e", linestyle="--", linewidth=1.3, label=f"全臺均值 ({avg_pm})")
    leg2 = ax_pm.legend(loc="upper right", facecolor=BG, edgecolor=GRID, fontsize=8.5)
    for t in leg2.get_texts():
        t.set_color(TEXT)
    for bar, v in zip(bars2, pm_vals):
        ax_pm.text(bar.get_x() + bar.get_width() / 2, v + ymax2 * 0.025, f"{v:g}",
                   ha="center", va="bottom", fontsize=8 if len(labels) <= 8 else 7.2, color=TEXT)
    if len(labels) > 5:
        ax_pm.tick_params(axis="x", rotation=35 if len(labels) > 8 else 25, labelsize=7.5 if len(labels) > 8 else 8)

    _style_ax(ax_pol)
    pol_specs = [("PM2.5", "pm25", "#818cf8"), ("PM10", "pm10", "#38bdf8"),
                 ("O3", "o3", "#34d399"), ("NO2", "no2", "#fbbf24")]
    p_names = [p[0] for p in pol_specs][::-1]
    p_vals = [_avg([s[p[1]] for s in sites]) for p in pol_specs][::-1]
    p_cols = [p[2] for p in pol_specs][::-1]
    bars3 = ax_pol.barh(p_names, p_vals, color=p_cols, height=0.55)
    ax_pol.set_title("區域平均污染物濃度", fontsize=10.5, pad=8, loc="left", color=TEXT)
    ax_pol.grid(axis="x", linestyle="--", alpha=0.35, color=GRID)
    ax_pol.grid(axis="y", visible=False)
    xmax3 = max(p_vals, default=20) * 1.28 + 5
    ax_pol.set_xlim(0, xmax3)
    for bar, v in zip(bars3, p_vals):
        ax_pol.text(v + xmax3 * 0.03, bar.get_y() + bar.get_height() / 2, f"{v:g}",
                    va="center", ha="left", fontsize=9, fontweight="bold", color=TEXT)

    fig.text(0.98, 0.015, "資料來源：環境部環境資料開放平臺 (aqx_p_432)｜@tw_aqi_helper_bot",
             ha="right", fontsize=8, color=MUTED)
    fig.subplots_adjust(left=0.09, right=0.96, top=0.86, bottom=0.11)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    buf.seek(0)
    return buf


@_cached_plot(lambda all_sites: ("ranking", _sites_fingerprint(all_sites)))
@_locked_plot
def make_ranking_chart(all_sites: list[dict]) -> io.BytesIO:
    valid = sorted([s for s in all_sites if s["aqi"] is not None], key=lambda x: x["aqi"])
    best5 = valid[:5]
    worst5 = valid[-5:][::-1]
    avg_aqi = _avg([s["aqi"] for s in valid])
    pubtime = valid[0]["publishtime"] if valid else ""

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(8.8, 4.8), dpi=160, facecolor=BG)
    fig.suptitle("全臺即時空氣品質紅黑榜（AQI）", fontsize=14, fontweight="bold", color=TEXT, y=0.955)
    fig.text(0.5, 0.89, f"更新時間：{pubtime}　｜　全臺 {len(valid)} 站平均 AQI：{avg_aqi}",
             ha="center", fontsize=9.5, color=MUTED)

    for ax, group, subtitle in [(ax1, best5, "空氣最佳 Top 5"), (ax2, worst5, "空氣最差 Top 5")]:
        _style_ax(ax)
        ax.grid(axis="x", linestyle="--", alpha=0.35, color=GRID)
        ax.grid(axis="y", visible=False)
        names = [_short_site_label(s) for s in group][::-1]
        vals = [s["aqi"] for s in group][::-1]
        bars = ax.barh(names, vals, color=[_aqi_color(v) for v in vals], height=0.58)
        ax.set_title(subtitle, fontsize=11, pad=8, loc="left", color=TEXT)
        xmax = max(max(vals, default=50), avg_aqi) * 1.25 + 10
        ax.set_xlim(0, xmax)
        ax.axvline(avg_aqi, color="#38bdf8", linestyle="--", linewidth=1.2)
        for bar, v in zip(bars, vals):
            ax.text(v + xmax * 0.025, bar.get_y() + bar.get_height() / 2, f"{int(v)}",
                    va="center", ha="left", fontsize=9.5, fontweight="bold", color=TEXT)

    fig.text(0.98, 0.02, "虛線＝全臺平均 AQI｜資料來源：環境部 (aqx_p_432)｜@tw_aqi_helper_bot",
             ha="right", fontsize=8, color=MUTED)
    fig.subplots_adjust(left=0.17, right=0.96, top=0.79, bottom=0.12, wspace=0.40)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    buf.seek(0)
    return buf


@_cached_plot(lambda sites_a, sites_b: ("compare", _sites_fingerprint(sites_a), _sites_fingerprint(sites_b)))
@_locked_plot
def make_compare_chart(sites_a: list[dict], sites_b: list[dict]) -> io.BytesIO:
    ca, cb = sites_a[0]["county"], sites_b[0]["county"]
    pubtime = sites_a[0].get("publishtime") or ""

    metrics = [("AQI", "aqi"), ("PM2.5", "pm25"), ("PM10", "pm10"), ("O3", "o3"), ("NO2", "no2")]
    labels = [m[0] for m in metrics]
    vals_a = [_avg([s[m[1]] for s in sites_a]) for m in metrics]
    vals_b = [_avg([s[m[1]] for s in sites_b]) for m in metrics]

    winner = f"較佳：{ca}" if vals_a[0] < vals_b[0] else (f"較佳：{cb}" if vals_b[0] < vals_a[0] else "兩地平手")

    fig, ax = plt.subplots(figsize=(8.4, 5.2), dpi=160, facecolor=BG)
    _style_ax(ax)
    x = np.arange(len(labels))
    w = 0.36
    b1 = ax.bar(x - w / 2, vals_a, width=w, color="#38bdf8", label=f"{ca}（{len(sites_a)} 站均值）")
    b2 = ax.bar(x + w / 2, vals_b, width=w, color="#fb7185", label=f"{cb}（{len(sites_b)} 站均值）")

    fig.suptitle(f"雙城空品 PK：{ca} vs {cb}（{winner}）", fontsize=14, fontweight="bold", color=TEXT, y=0.955)
    fig.text(0.5, 0.895, f"更新時間：{pubtime}　｜　數值越低代表空氣品質越佳",
             ha="center", fontsize=9.5, color=MUTED)

    ymax = max(max(vals_a + vals_b, default=50), 20) * 1.25 + 6
    ax.set_ylim(0, ymax)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=10.5, fontweight="bold")
    leg = ax.legend(loc="upper right", facecolor=BG, edgecolor=GRID, fontsize=9.5)
    for t in leg.get_texts():
        t.set_color(TEXT)

    for bars in (b1, b2):
        for bar in bars:
            v = bar.get_height()
            ax.text(bar.get_x() + bar.get_width() / 2, v + ymax * 0.02, f"{v:g}",
                    ha="center", va="bottom", fontsize=9, fontweight="bold", color=TEXT)

    fig.text(0.98, 0.02, "資料來源：環境部 (aqx_p_432)｜@tw_aqi_helper_bot", ha="right", fontsize=8, color=MUTED)
    fig.subplots_adjust(left=0.09, right=0.96, top=0.82, bottom=0.12)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    buf.seek(0)
    return buf


@_cached_plot(lambda all_sites: ("overview", _sites_fingerprint(all_sites)))
@_locked_plot
def make_overview_chart(all_sites: list[dict]) -> io.BytesIO:
    rows = get_county_summary(all_sites)
    avg_tw = _avg([r["aqi"] for r in rows])
    pubtime = all_sites[0]["publishtime"] if all_sites else ""

    names = [r["county"] for r in rows][::-1]
    vals = [r["aqi"] for r in rows][::-1]
    cols = [_aqi_color(v) for v in vals]

    fig, ax = plt.subplots(figsize=(8.2, 8.8), dpi=155, facecolor=BG)
    _style_ax(ax)
    ax.grid(axis="x", linestyle="--", alpha=0.35, color=GRID)
    ax.grid(axis="y", visible=False)

    bars = ax.barh(names, vals, color=cols, height=0.66)
    xmax = max(max(vals, default=50), avg_tw) * 1.18 + 8
    ax.set_xlim(0, xmax)
    ax.axvline(avg_tw, color="#38bdf8", linestyle="--", linewidth=1.4, label=f"全臺平均 ({avg_tw})")
    leg = ax.legend(loc="lower right", facecolor=BG, edgecolor=GRID, fontsize=9.5)
    for t in leg.get_texts():
        t.set_color(TEXT)

    for bar, v in zip(bars, vals):
        ax.text(v + xmax * 0.015, bar.get_y() + bar.get_height() / 2, f"{v:g}",
                va="center", ha="left", fontsize=8.8, fontweight="bold", color=TEXT)

    fig.suptitle("全臺 22 縣市即時平均 AQI 總覽", fontsize=14, fontweight="bold", color=TEXT, y=0.965)
    fig.text(0.5, 0.932, f"更新時間：{pubtime}　｜　依環境部官方 AQI 分級著色",
             ha="center", fontsize=9.5, color=MUTED)
    fig.text(0.98, 0.012, "資料來源：環境部 (aqx_p_432)｜@tw_aqi_helper_bot", ha="right", fontsize=8, color=MUTED)
    fig.subplots_adjust(left=0.14, right=0.95, top=0.90, bottom=0.055)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    buf.seek(0)
    return buf


@_cached_plot(lambda summary: ("stats", summary.get("date_tw", ""), summary.get("total_users"), summary.get("today_users"), summary.get("total_queries"), summary.get("today_queries"), tuple(tuple(c) for c in (summary.get("top_counties") or []))))
@_locked_plot
def make_stats_chart(summary: dict) -> io.BytesIO:
    top_counties = summary.get("top_counties") or []
    date_tw = summary.get("date_tw", "")

    fig = plt.figure(figsize=(8.4, 5.8), dpi=160, facecolor=BG)
    gs = fig.add_gridspec(2, 1, height_ratios=[0.34, 1.0], hspace=0.35)

    ax_kpi = fig.add_subplot(gs[0])
    ax_kpi.set_facecolor(BG)
    ax_kpi.axis("off")

    kpis = [
        ("累積不重複人數", f"{summary.get('total_users', 0):,}", "#38bdf8"),
        ("今日活躍人數", f"{summary.get('today_users', 0):,}", "#22c55e"),
        ("累積總查詢次數", f"{summary.get('total_queries', 0):,}", "#a855f7"),
        ("今日查詢次數", f"{summary.get('today_queries', 0):,}", "#f59e0b"),
    ]
    for i, (label, value, accent) in enumerate(kpis):
        x0 = i * 0.255
        rect = plt.Rectangle(
            (x0, 0.05), 0.235, 0.88,
            facecolor=CARD, edgecolor=GRID, linewidth=1.2,
            transform=ax_kpi.transAxes,
        )
        ax_kpi.add_patch(rect)
        ax_kpi.text(
            x0 + 0.1175, 0.64, value,
            ha="center", va="center", fontsize=17, fontweight="bold",
            color=accent, transform=ax_kpi.transAxes,
        )
        ax_kpi.text(
            x0 + 0.1175, 0.25, label,
            ha="center", va="center", fontsize=8.8,
            color=MUTED, transform=ax_kpi.transAxes,
        )

    ax = fig.add_subplot(gs[1])
    _style_ax(ax)
    ax.grid(axis="x", linestyle="--", alpha=0.35, color=GRID)
    ax.grid(axis="y", visible=False)
    ax.set_title("最常被查詢縣市 Top 5", fontsize=11.5, pad=10, loc="left", color=TEXT, fontweight="bold")

    if top_counties:
        names = [c for c, _ in top_counties][::-1]
        vals = [cnt for _, cnt in top_counties][::-1]
        palette = ["#38bdf8", "#0ea5e9", "#6366f1", "#8b5cf6", "#ec4899"]
        bar_colors = palette[:len(names)][::-1]

        bars = ax.barh(names, vals, color=bar_colors, height=0.58)
        xmax = max(vals, default=1) * 1.22 + 1
        ax.set_xlim(0, xmax)
        ax.set_xlabel("查詢次數")
        for bar, v in zip(bars, vals):
            ax.text(
                v + xmax * 0.02,
                bar.get_y() + bar.get_height() / 2,
                f"{v:,} 次",
                va="center", ha="left", fontsize=9.5, fontweight="bold", color=TEXT,
            )
    else:
        ax.set_xticks([])
        ax.set_yticks([])
        ax.text(
            0.5, 0.5, "尚無縣市查詢紀錄",
            ha="center", va="center", fontsize=12, color=MUTED,
            transform=ax.transAxes,
        )

    fig.suptitle("管理員使用統計儀表板", fontsize=14.5, fontweight="bold", color=TEXT, y=0.96)
    fig.text(
        0.5, 0.905,
        f"統計基準日：{date_tw}（臺灣時間 UTC+8）　｜　匿名統計（不存個資與對話）",
        ha="center", fontsize=9.2, color=MUTED,
    )
    fig.text(0.97, 0.018, "管理員專用｜@tw_aqi_helper_bot", ha="right", fontsize=8, color=MUTED)
    fig.subplots_adjust(left=0.14, right=0.95, top=0.86, bottom=0.10)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    buf.seek(0)
    return buf


@_cached_plot(lambda trend, summary: ("trend", tuple((r.get("date"), r.get("queries"), r.get("users")) for r in trend), summary.get("total_users")))
@_locked_plot
def make_trend_chart(trend: list[dict], summary: dict) -> io.BytesIO:
    dates = [r["date"] for r in trend]
    queries = [r["queries"] for r in trend]
    users = [r["users"] for r in trend]
    x = np.arange(len(dates))

    fig, ax1 = plt.subplots(figsize=(8.4, 5.2), dpi=160, facecolor=BG)
    _style_ax(ax1)

    bars = ax1.bar(x, queries, width=0.52, color="#6366f1", alpha=0.85, label="每日查詢次數")
    ax1.set_xticks(x)
    ax1.set_xticklabels(dates, color=TEXT, fontsize=9.5)
    ax1.set_ylabel("查詢次數", color="#a5b4fc")
    ymax1 = max(queries, default=1) * 1.28 + 2
    ax1.set_ylim(0, ymax1)
    for bar, v in zip(bars, queries):
        if v > 0:
            ax1.text(
                bar.get_x() + bar.get_width() / 2,
                v + ymax1 * 0.02,
                f"{v:,}",
                ha="center", va="bottom", fontsize=8.8, color="#c7d2fe", fontweight="bold",
            )

    ax2 = ax1.twinx()
    ax2.set_facecolor("none")
    ax2.tick_params(colors="#38bdf8", labelsize=9.2)
    ax2.yaxis.label.set_color("#38bdf8")
    for spine in ["top", "left", "bottom"]:
        ax2.spines[spine].set_visible(False)
    ax2.spines["right"].set_color(GRID)

    ax2.plot(x, users, color="#38bdf8", marker="o", linewidth=2.4, markersize=6.5, label="每日活躍人數")
    ymax2 = max(users, default=1) * 1.35 + 2
    ax2.set_ylim(0, ymax2)
    ax2.set_ylabel("活躍人數", color="#38bdf8")
    for xi, u in zip(x, users):
        if u > 0:
            ax2.text(
                xi, u + ymax2 * 0.035, f"{u:,}人",
                ha="center", va="bottom", fontsize=8.6, color="#38bdf8", fontweight="bold",
            )

    h1, l1 = ax1.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    leg = ax1.legend(h1 + h2, l1 + l2, loc="upper left", facecolor=BG, edgecolor=GRID, fontsize=9)
    for t in leg.get_texts():
        t.set_color(TEXT)

    total_7d_q = sum(queries)
    fig.suptitle(f"近 {len(trend)} 日使用趨勢（臺灣時間 UTC+8）", fontsize=14, fontweight="bold", color=TEXT, y=0.955)
    fig.text(
        0.5, 0.895,
        f"近 {len(trend)} 日總查詢：{total_7d_q:,} 次　｜　累積不重複用戶：{summary.get('total_users', 0):,} 人",
        ha="center", fontsize=9.3, color=MUTED,
    )
    fig.text(0.97, 0.018, "管理員專用｜@tw_aqi_helper_bot", ha="right", fontsize=8, color=MUTED)
    fig.subplots_adjust(left=0.10, right=0.89, top=0.84, bottom=0.12)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    buf.seek(0)
    return buf


@_cached_plot(lambda pol_key, all_sites, county_sites=None, station=None: ("pollutant", pol_key, _sites_fingerprint(all_sites), _sites_fingerprint(county_sites), _sites_fingerprint([station]) if station else ()))
@_locked_plot
def make_pollutant_chart(
    pol_key: str,
    all_sites: list[dict],
    county_sites: list[dict] | None = None,
    station: dict | None = None,
) -> io.BytesIO:
    meta = POLLUTANTS[pol_key]
    unit = meta["unit"]
    chart_name = meta["name"].replace("₂", "2").replace("₃", "3")
    chart_short = meta["short"].replace("₂", "2").replace("₃", "3")
    pubtime = all_sites[0]["publishtime"] if all_sites else ""
    tw_valid = [s for s in all_sites if s.get(pol_key) is not None]
    tw_avg = _avg([s[pol_key] for s in tw_valid])

    if station is not None:
        county = station["county"]
        c_avg = _avg([s[pol_key] for s in tw_valid if s["county"] == county])
        max_s = max(tw_valid, key=lambda x: x[pol_key]) if tw_valid else None
        items = [
            (f"{station['sitename']}\n(本測站)", station.get(pol_key) or 0),
            (f"{county[:2]}平均", c_avg),
            ("全臺平均", tw_avg),
        ]
        if max_s is not None:
            items.append((f"{_short_site_label(max_s)}\n(全臺最高)", max_s[pol_key]))
        names = [k for k, _ in items][::-1]
        vals = [v for _, v in items][::-1]
        title = f"{county}·{station['sitename']} {chart_name} 基準對比"
        subtitle = f"更新時間：{pubtime}　｜　單位：{unit}　｜　全臺平均：{tw_avg:g} {unit}"
    elif county_sites:
        county = county_sites[0]["county"]
        valid = sorted(
            [s for s in county_sites if s.get(pol_key) is not None],
            key=lambda s: s[pol_key],
            reverse=True,
        )
        names = [s["sitename"] for s in valid][::-1]
        vals = [s[pol_key] for s in valid][::-1]
        title = f"{county} 各測站 {chart_name} 比較"
        subtitle = f"更新時間：{pubtime}　｜　單位：{unit}　｜　全臺平均：{tw_avg:g} {unit}"
    else:
        valid = sorted(tw_valid, key=lambda s: s[pol_key], reverse=True)[:10]
        names = [_short_site_label(s) for s in valid][::-1]
        vals = [s[pol_key] for s in valid][::-1]
        title = f"全臺 {chart_name} 濃度最高 Top {len(valid)}"
        subtitle = f"更新時間：{pubtime}　｜　單位：{unit}　｜　全臺平均：{tw_avg:g} {unit}"

    fig_h = max(4.8, 0.52 * len(names) + 2.2)
    fig, ax = plt.subplots(figsize=(8.4, fig_h), dpi=160, facecolor=BG)
    _style_ax(ax)
    ax.grid(axis="x", linestyle="--", alpha=0.35, color=GRID)
    ax.grid(axis="y", visible=False)

    if names:
        cols = [pollutant_color(pol_key, v) for v in vals]
        bars = ax.barh(names, vals, color=cols, height=0.6)
        xmax = max(max(vals, default=1), tw_avg) * 1.24 + (0.5 if unit == "ppm" else 5)
        ax.set_xlim(0, xmax)
        ax.set_xlabel(f"{chart_short} ({unit})")
        ax.axvline(tw_avg, color="#38bdf8", linestyle="--", linewidth=1.4, label=f"全臺平均 ({tw_avg:g} {unit})")
        leg = ax.legend(loc="lower right", facecolor=BG, edgecolor=GRID, fontsize=9)
        for t in leg.get_texts():
            t.set_color(TEXT)
        for bar, v in zip(bars, vals):
            ax.text(
                v + xmax * 0.018,
                bar.get_y() + bar.get_height() / 2,
                f"{v:g}",
                va="center", ha="left", fontsize=9.2, fontweight="bold", color=TEXT,
            )
    else:
        ax.set_xticks([])
        ax.set_yticks([])
        ax.text(0.5, 0.5, "目前無該污染物有效測站資料", ha="center", va="center", fontsize=12, color=MUTED, transform=ax.transAxes)

    fig.suptitle(title, fontsize=14, fontweight="bold", color=TEXT, y=0.96)
    fig.text(0.5, 0.90, subtitle, ha="center", fontsize=9.3, color=MUTED)
    fig.text(0.98, 0.016, "資料來源：環境部 (aqx_p_432)｜@tw_aqi_helper_bot", ha="right", fontsize=8, color=MUTED)
    fig.subplots_adjust(left=0.20, right=0.95, top=0.84, bottom=0.11)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    buf.seek(0)
    return buf



