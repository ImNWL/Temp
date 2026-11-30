"""
SOXL / CASH 区间波段策略（纯后端实时计算模块）

策略规则（全部基于 SOXL 日线收盘计算，次一交易日起生效，纯现货不融资）：
1. 初始状态：在当前所选观察窗口首个交易日满仓持有 100% CASH。
2. 买入：空仓时，当 SOXL 日线收盘 <= 10，于下一交易日起全仓买入 100% SOXL。
3. 卖出：持仓时，当 SOXL 日线收盘 >= 55，于下一交易日起全仓清仓回 100% CASH。
4. 其余情况：持有不动（10 ~ 55 区间不操作，不设止损）。
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

STRATEGY_KEY = "strategy:soxl_cash_range_swing"
STRATEGY_LABEL = "SOXL/CASH 区间波段"
STRATEGY_DESC = "窗口首日满仓CASH；SOXL<=10全仓买入，>=55全仓清仓回CASH"
REQUIRED_SYMBOLS = ("SOXL",)

BUY_PRICE = 10.0
SELL_PRICE = 55.0

_PREPARED_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def _get_prepared_context(market_series: dict[str, pd.Series]) -> dict[str, Any] | None:
    if not all(sym in market_series for sym in REQUIRED_SYMBOLS):
        return None

    soxl_full = market_series["SOXL"].sort_index().dropna()
    soxl_full = soxl_full[soxl_full > 0]
    if len(soxl_full) < 2:
        return None

    cache_key = (
        len(soxl_full),
        soxl_full.index[-1],
        float(soxl_full.iloc[-1]),
    )
    cached = _PREPARED_CACHE.get(cache_key)
    if cached is not None:
        return cached

    ret_soxl = soxl_full.pct_change().fillna(0.0)
    ctx = {
        "dates": soxl_full.index.strftime("%Y-%m-%d").tolist(),
        "soxl_close": soxl_full.to_numpy(dtype=float),
        "ret_soxl": ret_soxl.to_numpy(dtype=float),
    }
    _PREPARED_CACHE.clear()
    _PREPARED_CACHE[cache_key] = ctx
    return ctx


def _bisect_left(arr: list[str], target: str) -> int:
    lo, hi = 0, len(arr)
    while lo < hi:
        mid = (lo + hi) >> 1
        if arr[mid] < target:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _bisect_right(arr: list[str], target: str) -> int:
    lo, hi = 0, len(arr)
    while lo < hi:
        mid = (lo + hi) >> 1
        if arr[mid] <= target:
            lo = mid + 1
        else:
            hi = mid
    return lo


def evaluate_strategy(
    market_series: dict[str, pd.Series],
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any] | None:
    """
    由后端按当前所选观察窗口 [start_date, end_date] 实时调用：
    完整计算并返回该区间内的每日净值、每日持仓及全部换仓点标记，前端只负责纯画图。
    """
    ctx = _get_prepared_context(market_series)
    if ctx is None:
        return None

    dates: list[str] = ctx["dates"]
    n_total = len(dates)
    i0 = _bisect_left(dates, start_date) if start_date else 0
    i1 = _bisect_right(dates, end_date) if end_date else n_total
    if i1 <= i0:
        return {
            "key": STRATEGY_KEY,
            "dates": [],
            "values": [],
            "holdings": [],
            "markers": [],
        }

    soxl_close = ctx["soxl_close"]
    ret_soxl = ctx["ret_soxl"]

    in_soxl = False
    cur_nav = 1.0

    out_dates: list[str] = []
    out_values: list[float] = []
    out_holdings: list[str] = []
    out_markers: list[dict[str, Any]] = []

    for i in range(i0, i1):
        if i > i0 and in_soxl:
            cur_nav *= 1.0 + float(ret_soxl[i])
            if cur_nav < 0.0:
                cur_nav = 0.0

        d_str = dates[i]
        out_dates.append(d_str)
        out_values.append(round(cur_nav, 6))
        out_holdings.append("SOXL" if in_soxl else "CASH")

        if i + 1 >= i1:
            continue

        p = float(soxl_close[i])
        eff_date = dates[i + 1]

        if not in_soxl and p <= BUY_PRICE:
            in_soxl = True
            out_markers.append(
                {
                    "date": d_str,
                    "effectiveDate": eff_date,
                    "soxlPrice": round(p, 2),
                    "direction": "up",
                    "color": "#109868",
                    "hollow": False,
                    "tag": "→SOXL",
                    "hud": f"≤10买入→SOXL (${p:.2f})",
                }
            )
        elif in_soxl and p >= SELL_PRICE:
            in_soxl = False
            out_markers.append(
                {
                    "date": d_str,
                    "effectiveDate": eff_date,
                    "soxlPrice": round(p, 2),
                    "direction": "down",
                    "color": "#E11D48",
                    "hollow": False,
                    "tag": "→CASH",
                    "hud": f"≥55卖出→CASH (${p:.2f})",
                }
            )

    return {
        "key": STRATEGY_KEY,
        "dates": out_dates,
        "values": out_values,
        "holdings": out_holdings,
        "markers": out_markers,
    }


def describe_strategy(market_series: dict[str, pd.Series]) -> dict[str, Any] | None:
    """返回策略元信息及全区间兜底预览，供目录展示与时间轴范围对齐。"""
    full_eval = evaluate_strategy(market_series, None, None)
    if full_eval is None or not full_eval["dates"]:
        return None

    dates = full_eval["dates"]
    return {
        "key": STRATEGY_KEY,
        "label": STRATEGY_LABEL,
        "kind": "strategy",
        "mode": "remote_strategy",
        "description": STRATEGY_DESC,
        "startDate": dates[0],
        "endDate": dates[-1],
        "count": len(dates),
        "dates": dates,
        "values": full_eval["values"],
    }


def _load_local_close(csv_path: Path) -> pd.Series:
    df = pd.read_csv(csv_path)
    lower = {c.strip().lower(): c for c in df.columns}
    d_col = lower.get("date") or lower.get("日期")
    c_col = lower.get("close") or lower.get("adj_close") or lower.get("收盘")
    if not d_col or not c_col:
        raise ValueError(f"{csv_path} 缺少 date 或 close 列")
    s = pd.Series(
        pd.to_numeric(df[c_col], errors="coerce").values,
        index=pd.to_datetime(df[d_col], errors="coerce").dt.tz_localize(None),
    ).dropna()
    return s[s > 0].sort_index()


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 SOXL/CASH 区间波段策略回测")
    parser.add_argument("--start", default=None, help="观察窗口开始日期 YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="观察窗口结束日期 YYYY-MM-DD")
    args = parser.parse_args()

    stock_dir = Path(__file__).resolve().parent.parent / "stockData"
    market = {
        sym: _load_local_close(stock_dir / f"{sym}.csv")
        for sym in REQUIRED_SYMBOLS
        if (stock_dir / f"{sym}.csv").exists()
    }
    res = evaluate_strategy(market, start_date=args.start, end_date=args.end)
    if res is None or not res["dates"]:
        raise SystemExit("缺少 SOXL 行情数据或所选日期区间无有效交易日")

    vals = np.array(res["values"], dtype=float)
    final_mult = vals[-1] / vals[0]
    max_dd = float((vals / np.maximum.accumulate(vals) - 1.0).min())
    print(f"策略: {STRATEGY_LABEL}")
    print(f"区间: {res['dates'][0]} ~ {res['dates'][-1]} ({len(vals)} 交易日)")
    print(f"最终倍数: {final_mult:.2f}x | 累计收益: {(final_mult - 1) * 100:+.2f}% | 最大回撤: {max_dd * 100:.2f}%")
    print(f"调仓次数: {len(res['markers'])} | 期末持仓: {res['holdings'][-1]}")
    for m in res["markers"]:
        print(f"  信号日 {m['date']} -> 生效日 {m['effectiveDate']}: {m['hud']}")


if __name__ == "__main__":
    main()
