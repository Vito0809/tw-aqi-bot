"""
Short-lived chart rendering worker.

chart.py spawns this as `python -m chart_worker`, sends
(fn_name, args, kwargs) pickled on stdin, and reads PNG bytes from
stdout. The process exits after one render so matplotlib/numpy memory
is released back to the container instead of staying in the bot.

Only ever fed by chart.py in this same codebase; never expose its
stdin to external input.
"""

import pickle
import sys

_ALLOWED = {
    "make_comparison_chart",
    "make_ranking_chart",
    "make_compare_chart",
    "make_overview_chart",
    "make_stats_chart",
    "make_trend_chart",
    "make_pollutant_chart",
}


def main() -> int:
    fn_name, args, kwargs = pickle.loads(sys.stdin.buffer.read())
    if fn_name not in _ALLOWED:
        print(f"unknown chart function: {fn_name!r}", file=sys.stderr)
        return 2
    import chart_render

    buf = getattr(chart_render, fn_name)(*args, **kwargs)
    sys.stdout.buffer.write(buf.getvalue())
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
