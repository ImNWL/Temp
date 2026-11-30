"""
TSLL / CASH 左侧波段策略（纯后端实时计算模块）

策略规则（全部基于 TSLL 日线收盘计算，次一交易日起生效，纯现货不融资）：
1. 初始状态：在当前所选观察窗口首个交易日满仓持有 100% CASH。
2. 分批低吸：当 TSLL 日线收盘 <= 13 且当日收跌时，买入当前总资产的 5%
   （距上次加仓至少间隔 2 个交易日，现金买完为止）。
3. 深跌满仓：当 TSLL 日线收盘 <= 8 且仍有现金时，无视涨跌与冷却期，
   将剩余现金一次性全额买入 TSLL（拉满至 100%）。
4. 分批止盈：当 TSLL 日线收盘 >= 14 且当日收涨且持有 TSLL 时，卖出当前总资产的 5%
   （距上次减仓至少间隔 2 个交易日，卖完为止）。
5. 高位清仓：当 TSLL 日线收盘 >= 18 且持有 TSLL 时，无视涨跌与冷却期，
   全部清仓回 100% CASH。
6. 其余情况：持有不动（13 ~ 14 为观望区间，不设止损）。
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

STRATEGY_KEY = "strategy:tsll_cash_left_swing"
STRATEGY_LABEL = "TSLL/CASH 左侧波段"
STRATEGY_DESC = "窗口首日满仓CASH；TSLL<=13收跌+5%(隔2日)，<=8满仓；>=14收涨-5%(隔2日)，>=18清仓"
REQUIRED_SYMBOLS = ("TSLL",)

BUY_MAX_PRICE = 13.0
ALL_IN_PRICE = 8.0
SELL_MIN_PRICE = 14.0
EXIT_ALL_PRICE = 18.0
STEP_WEIGHT = 0.05
COOLDOWN_DAYS = 2
DUST_WEIGHT = 0.005

_PREPARED_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def _get_prepared_context(market_series: dict[str, pd.Series]) -> dict[str, Any] | None:
    if not all(sym in market_series for sym in REQUIRED_SYMBOLS):
        return None

    tsll_full = market_series["TSLL"].sort_index().dropna()
    tsll_full = tsll_full[tsll_full > 0]
    if len(tsll_full) < 2:
        return None

    cache_key = (
        len(tsll_full),
        tsll_full.index[-1],
        float(tsll_full.iloc[-1]),
    )
    cached = _PREPARED_CACHE.get(cache_key)
    if cached is not None:
        return cached

    ret_tsll = tsll_full.pct_change().fillna(0.0)
    ctx = {
        "dates": tsll_full.index.strftime("%Y-%m-%d").tolist(),
        "tsll_close": tsll_full.to_numpy(dtype=float),
        "ret_tsll": ret_tsll.to_numpy(dtype=float),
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


def _holding_label(weight_tsll: float) -> str:
    if weight_tsll >= 0.995:
        return "TSLL"
    if weight_tsll <= 0.005:
        return "CASH"
    pct = max(1, min(99, int(round(weight_tsll * 100.0))))
    return f"{pct}%TSLL"


def evaluate_strategy(
    market_series: dict[str, pd.Series],
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any] | None:
    """
    由后端按当前所选观察窗口 [start_date, end_date] 实时调用：
    完整计算并返回该区间内的每日净值、每日持仓及全部调仓点标记，前端只负责纯画图。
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

    tsll_close = ctx["tsll_close"]
    ret_tsll = ctx["ret_tsll"]

    cash = 1.0
    shares = 0.0
    last_buy_idx = -10**9
    last_sell_idx = -10**9

    out_dates: list[str] = []
    out_values: list[float] = []
    out_holdings: list[str] = []
    out_markers: list[dict[str, Any]] = []

    for i in range(i0, i1):
        p = float(tsll_close[i])
        r = float(ret_tsll[i])
        pos_val = shares * p
        nav = max(0.0, cash + pos_val)
        cur_w = (pos_val / nav) if nav > 0.0 else 0.0

        d_str = dates[i]
        out_dates.append(d_str)
        out_values.append(round(nav, 6))
        out_holdings.append(_holding_label(cur_w))

        # 当日收盘后判定调仓（于下一交易日起生效）
        if i + 1 >= i1 or nav <= 0.0:
            continue

        eff_date = dates[i + 1]
        action: str | None = None

        if p >= EXIT_ALL_PRICE and shares > 1e-12:
            cash += shares * p
            shares = 0.0
            last_sell_idx = i
            action = "exit_all"
        elif p <= ALL_IN_PRICE and cash > 1e-12:
            shares += cash / p
            cash = 0.0
            last_buy_idx = i
            action = "all_in"
        elif p >= SELL_MIN_PRICE and r > 0.0 and shares > 1e-12 and (i - last_sell_idx) >= COOLDOWN_DAYS:
            sell_amt = min(pos_val, nav * STEP_WEIGHT)
            if pos_val - sell_amt <= nav * DUST_WEIGHT:
                cash += shares * p
                shares = 0.0
            else:
                shares -= sell_amt / p
                cash += sell_amt
            last_sell_idx = i
            action = "step_sell"
        elif p <= BUY_MAX_PRICE and r < 0.0 and cash > 1e-12 and (i - last_buy_idx) >= COOLDOWN_DAYS:
            buy_amt = min(cash, nav * STEP_WEIGHT)
            if cash - buy_amt <= nav * DUST_WEIGHT:
                shares += cash / p
                cash = 0.0
            else:
                shares += buy_amt / p
                cash -= buy_amt
            last_buy_idx = i
            action = "step_buy"

        if action is not None:
            new_w = (shares * p) / nav if nav > 0.0 else 0.0
            new_label = _holding_label(new_w)
            if action == "all_in":
                out_markers.append(
                    {
                        "date": d_str,
                        "effectiveDate": eff_date,
                        "tsllPrice": round(p, 2),
                        "direction": "up",
                        "color": "#065F46",
                        "hollow": False,
                        "tag": "All-in",
                        "hud": f"≤8满仓→{new_label} (${p:.2f})",
                    }
                )
            elif action == "step_buy":
                out_markers.append(
                    {
                        "date": d_str,
                        "effectiveDate": eff_date,
                        "tsllPrice": round(p, 2),
                        "direction": "up",
                        "color": "#22C55E",
                        "hollow": True,
                        "tag": "+5%",
                        "hud": f"低吸→{new_label} (${p:.2f})",
                    }
                )
            elif action == "exit_all":
                out_markers.append(
                    {
                        "date": d_str,
                        "effectiveDate": eff_date,
                        "tsllPrice": round(p, 2),
                        "direction": "down",
                        "color": "#E11D48",
                        "hollow": False,
                        "tag": "清仓",
                        "hud": f"≥18清仓→CASH (${p:.2f})",
                    }
                )
            elif action == "step_sell":
                out_markers.append(
                    {
                        "date": d_str,
                        "effectiveDate": eff_date,
                        "tsllPrice": round(p, 2),
                        "direction": "down",
                        "color": "#D97706",
                        "hollow": True,
                        "tag": "-5%",
                        "hud": f"止盈→{new_label} (${p:.2f})",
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
    parser = argparse.ArgumentParser(description="运行 TSLL/CASH 左侧波段策略回测")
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
        raise SystemExit("缺少 TSLL 行情数据或所选日期区间无有效交易日")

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
