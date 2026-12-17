"""
Lightweight chart facade used by the bot process.

The actual Matplotlib rendering lives in chart_render.py and only ever
runs inside chart_worker.py, a short-lived subprocess. When the worker
exits, matplotlib + numpy + font memory is fully released instead of
staying resident in the bot process (previously ~390 MB RSS).

This module must never import matplotlib, numpy, or aqi_api.
Rendered PNGs are cached here, capped by total bytes (LRU eviction).
"""

import io
import os
import pickle
import subprocess
import sys
import threading
from collections import OrderedDict

# Rendered chart bytes, keyed by chart type + inputs + data publish time.
# The shared charts (overview, ranking, compare) are identical for every
# user until the data changes, so re-rendering them per user is wasted work.
_CHART_CACHE: "OrderedDict[tuple, bytes]" = OrderedDict()
_CHART_CACHE_LOCK = threading.Lock()
_CHART_CACHE_MAX_ENTRIES = 32
_CHART_CACHE_MAX_BYTES = 16 * 1024 * 1024
_CHART_CACHE_BYTES = 0
_CHART_CACHE_STATS = {"hits": 0, "misses": 0}

# Serialize renders: one worker at a time caps peak container memory
# (bot process + a single matplotlib worker).
_RENDER_LOCK = threading.Lock()
_RENDER_TIMEOUT_SECONDS = 60


def clear_chart_cache() -> None:
    global _CHART_CACHE_BYTES
    with _CHART_CACHE_LOCK:
        _CHART_CACHE.clear()
        _CHART_CACHE_BYTES = 0
        _CHART_CACHE_STATS["hits"] = 0
        _CHART_CACHE_STATS["misses"] = 0


def get_chart_cache_info() -> dict:
    with _CHART_CACHE_LOCK:
        return {
            "entries": len(_CHART_CACHE),
            "bytes": _CHART_CACHE_BYTES,
            "max_bytes": _CHART_CACHE_MAX_BYTES,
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


def _render_in_subprocess(fn_name: str, args: tuple, kwargs: dict) -> bytes:
    """Run one render in a fresh worker process; return PNG bytes.

    Arguments are pickled to the worker's stdin. This is our own child
    process fed only with data this process built, never external input.
    """
    payload = pickle.dumps((fn_name, args, kwargs), protocol=4)
    env = dict(os.environ)
    env.setdefault("MALLOC_ARENA_MAX", "2")
    proc = subprocess.run(
        [sys.executable, "-m", "chart_worker"],
        input=payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=_RENDER_TIMEOUT_SECONDS,
        env=env,
        cwd=os.path.dirname(os.path.abspath(__file__)),
    )
    if proc.returncode != 0 or not proc.stdout:
        tail = proc.stderr.decode("utf-8", "replace")[-2000:]
        raise RuntimeError(f"chart worker failed for {fn_name}: {tail}")
    return proc.stdout


def _cached_chart(key: tuple, fn_name: str, args: tuple, kwargs: dict) -> io.BytesIO:
    """Return a fresh BytesIO for a cached render, or render and store it."""
    global _CHART_CACHE_BYTES
    with _CHART_CACHE_LOCK:
        cached = _CHART_CACHE.get(key)
        if cached is not None:
            _CHART_CACHE.move_to_end(key)
            _CHART_CACHE_STATS["hits"] += 1
            return io.BytesIO(cached)
        _CHART_CACHE_STATS["misses"] += 1

    with _RENDER_LOCK:
        # Another thread may have rendered the same chart while we waited.
        with _CHART_CACHE_LOCK:
            cached = _CHART_CACHE.get(key)
            if cached is not None:
                _CHART_CACHE.move_to_end(key)
                return io.BytesIO(cached)
        data = _render_in_subprocess(fn_name, args, kwargs)

    with _CHART_CACHE_LOCK:
        old = _CHART_CACHE.pop(key, None)
        if old is not None:
            _CHART_CACHE_BYTES -= len(old)
        if len(data) <= _CHART_CACHE_MAX_BYTES:
            _CHART_CACHE[key] = data
            _CHART_CACHE_BYTES += len(data)
            while (
                len(_CHART_CACHE) > _CHART_CACHE_MAX_ENTRIES
                or _CHART_CACHE_BYTES > _CHART_CACHE_MAX_BYTES
            ):
                _, evicted = _CHART_CACHE.popitem(last=False)
                _CHART_CACHE_BYTES -= len(evicted)
    return io.BytesIO(data)


def warm_shared_charts(all_sites: list[dict]) -> None:
    """Pre-render the two charts shared by all users for this data snapshot.
    Safe to call on every refresh: cache hits make it a no-op."""
    if not all_sites:
        return
    make_overview_chart(all_sites)
    make_ranking_chart(all_sites)


def make_comparison_chart(sites: list[dict], all_sites: list[dict], custom_title: str = None) -> io.BytesIO:
    key = ("comparison", _sites_fingerprint(sites), _sites_fingerprint(all_sites), custom_title or "")
    return _cached_chart(key, "make_comparison_chart", (sites, all_sites, custom_title), {})


def make_ranking_chart(all_sites: list[dict]) -> io.BytesIO:
    key = ("ranking", _sites_fingerprint(all_sites))
    return _cached_chart(key, "make_ranking_chart", (all_sites,), {})


def make_compare_chart(sites_a: list[dict], sites_b: list[dict]) -> io.BytesIO:
    key = ("compare", _sites_fingerprint(sites_a), _sites_fingerprint(sites_b))
    return _cached_chart(key, "make_compare_chart", (sites_a, sites_b), {})


def make_overview_chart(all_sites: list[dict]) -> io.BytesIO:
    key = ("overview", _sites_fingerprint(all_sites))
    return _cached_chart(key, "make_overview_chart", (all_sites,), {})


def make_stats_chart(summary: dict) -> io.BytesIO:
    key = (
        "stats",
        summary.get("date_tw", ""),
        summary.get("total_users"),
        summary.get("today_users"),
        summary.get("total_queries"),
        summary.get("today_queries"),
        tuple(tuple(c) for c in (summary.get("top_counties") or [])),
    )
    return _cached_chart(key, "make_stats_chart", (summary,), {})


def make_trend_chart(trend: list[dict], summary: dict) -> io.BytesIO:
    key = (
        "trend",
        tuple((r.get("date"), r.get("queries"), r.get("users")) for r in trend),
        summary.get("total_users"),
    )
    return _cached_chart(key, "make_trend_chart", (trend, summary), {})


def make_pollutant_chart(pol_key, all_sites, county_sites=None, station=None) -> io.BytesIO:
    key = (
        "pollutant",
        pol_key,
        _sites_fingerprint(all_sites),
        _sites_fingerprint(county_sites),
        _sites_fingerprint([station]) if station else (),
    )
    return _cached_chart(key, "make_pollutant_chart", (pol_key, all_sites, county_sites, station), {})
