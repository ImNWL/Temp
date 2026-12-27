"""
TQQQ / QQQ 周线均线 + RSI 牛熊周期择时策略 2（纯后端实时计算模块）

策略规则（按所选观察窗口 [start_date, end_date] 实时计算）：
1. 初始状态：在当前所选观察窗口首个交易日满仓持有 QQQ（未进入熊市前一直持有 QQQ，不在牛市中途直接切 TQQQ）。
2. 熊市判断：当 QQQ 周线收盘跌破周线 MA40 且周线 RSI(14) < 50 时，判断进入熊市，记录对应前高。
3. 反转操作：在已进入熊市后，当 QQQ 周线 EMA8 上穿周线 EMA21 时，判断迎来反转，
   于下一交易日起将 QQQ 全部转换为 TQQQ。
4. 获利了结：持有 TQQQ 期间，当 QQQ 日收盘上涨到「前高 × 1.15」时，于下一交易日起将 TQQQ 全部转换回 QQQ，
   继续等待下一个熊市周期（若在反转操作之后、获利了结之前又触发了新的熊市判断，则保持持有 TQQQ，
   并将获利了结所用的「前高」更新为新触发熊市判断对应的前高）。
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

STRATEGY_KEY = "strategy:tqqq_qqq_weekly_ma_rsi_2"
STRATEGY_LABEL = "TQQQ/QQQ 周线择时2"
STRATEGY_DESC = "窗口首日满仓QQQ；入熊后周线EMA8上穿EMA21转TQQQ；QQQ涨至前高×1.15止盈回QQQ"
REQUIRED_SYMBOLS = ("QQQ", "TQQQ")
TAKE_PROFIT_MULT = 1.15

# 缓存全历史预计算指标，拖动时间轴连续请求时无需重复计算均线与 RSI
_PREPARED_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def compute_wilder_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """标准 Wilder 平滑 RSI。"""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    both_zero = (avg_loss == 0.0) & (avg_gain == 0.0)
    only_loss_zero = (avg_loss == 0.0) & (avg_gain > 0.0)
    rsi = rsi.mask(only_loss_zero, 100.0).mask(both_zero, 50.0)
    return rsi


def compute_weekly_signals(qqq_close: pd.Series) -> pd.DataFrame:
    """基于 QQQ 全历史日线收盘价提取每周最后交易日收盘，计算周线 MA40、EMA8/21 与 RSI(14)。"""
    s = qqq_close.sort_index().dropna()
    if s.empty:
        return pd.DataFrame()

    df_daily = pd.DataFrame({"close": s})
    df_daily["week_period"] = df_daily.index.to_period("W-FRI")

    weekly_rows = df_daily.groupby("week_period", sort=True).tail(1).copy()
    w_close = weekly_rows["close"]

    ma40 = w_close.rolling(40, min_periods=40).mean()
    ema8 = w_close.ewm(span=8, adjust=False, min_periods=8).mean()
    ema21 = w_close.ewm(span=21, adjust=False, min_periods=21).mean()
    rsi14 = compute_wilder_rsi(w_close, period=14)

    bear_sig = (w_close < ma40) & (rsi14 < 50.0)
    rev_sig = (ema8 > ema21) & (ema8.shift(1) <= ema21.shift(1))

    # 若最后一周尚未结束（非周五且距今不足 3 天），不提前触发未完结周线信号
    if len(weekly_rows) > 0:
        last_dt = weekly_rows.index[-1]
        if last_dt.weekday() < 4 and (pd.Timestamp.now().normalize() - last_dt).days < 3:
            bear_sig.iloc[-1] = False
            rev_sig.iloc[-1] = False

    return pd.DataFrame(
        {
            "w_close": w_close,
            "ma40": ma40,
            "ema8": ema8,
            "ema21": ema21,
            "rsi14": rsi14,
            "bear_sig": bear_sig.fillna(False).astype(bool),
            "rev_sig": rev_sig.fillna(False).astype(bool),
        },
        index=weekly_rows.index,
    )


def _get_prepared_context(market_series: dict[str, pd.Series]) -> dict[str, Any] | None:
    if not all(sym in market_series for sym in REQUIRED_SYMBOLS):
        return None

    qqq_full = market_series["QQQ"].sort_index().dropna()
    tqqq_full = market_series["TQQQ"].sort_index().dropna()
    if qqq_full.empty or tqqq_full.empty:
        return None

    cache_key = (
        len(qqq_full),
        qqq_full.index[-1],
        float(qqq_full.iloc[-1]),
        len(tqqq_full),
        tqqq_full.index[-1],
        float(tqqq_full.iloc[-1]),
    )
    cached = _PREPARED_CACHE.get(cache_key)
    if cached is not None:
        return cached

    weekly_df = compute_weekly_signals(qqq_full)
    qqq_running_peak = qqq_full.cummax()

    aligned = pd.DataFrame(
        {
            "QQQ": qqq_full,
            "TQQQ": tqqq_full,
            "QQQ_PEAK": qqq_running_peak,
        }
    ).dropna()
    aligned = aligned[(aligned["QQQ"] > 0) & (aligned["TQQQ"] > 0)]
    if len(aligned) < 2:
        return None

    week_end_dates = set(weekly_df.index)
    bear_dates = set(weekly_df.index[weekly_df["bear_sig"]])
    rev_dates = set(weekly_df.index[weekly_df["rev_sig"]])

    ctx = {
        "dates": aligned.index.strftime("%Y-%m-%d").tolist(),
        "qqq_close": aligned["QQQ"].to_numpy(dtype=float),
        "qqq_peak": aligned["QQQ_PEAK"].to_numpy(dtype=float),
        "ret_qqq": aligned["QQQ"].pct_change().fillna(0.0).to_numpy(dtype=float),
        "ret_tqqq": aligned["TQQQ"].pct_change().fillna(0.0).to_numpy(dtype=float),
        "is_week_end": np.array([ts in week_end_dates for ts in aligned.index], dtype=bool),
        "is_bear_sig": np.array([ts in bear_dates for ts in aligned.index], dtype=bool),
        "is_rev_sig": np.array([ts in rev_dates for ts in aligned.index], dtype=bool),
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

    qqq_close = ctx["qqq_close"]
    qqq_peak = ctx["qqq_peak"]
    ret_qqq = ctx["ret_qqq"]
    ret_tqqq = ctx["ret_tqqq"]
    is_week_end = ctx["is_week_end"]
    is_bear_sig = ctx["is_bear_sig"]
    is_rev_sig = ctx["is_rev_sig"]

    # State 0: 初始/止盈后持有 QQQ（等待进入下一个熊市周期）
    # State 1: 已入熊市持有 QQQ（等待周线 EMA8 上穿 EMA21 反转信号）
    # State 2: 反转后持有 TQQQ（一直持有至 QQQ 涨到前高*1.15 获利了结；中途若再触发熊市判断则更新前高）
    state_holdings = ("QQQ", "QQQ", "TQQQ")
    cur_state = 0
    cur_nav = 1.0
    bear_peak: float | None = None
    tp_target: float | None = None
    in_state2_bear_wave = False

    out_dates: list[str] = []
    out_values: list[float] = []
    out_holdings: list[str] = []
    out_markers: list[dict[str, Any]] = []

    for i in range(i0, i1):
        if i > i0:
            daily_r = ret_tqqq[i] if cur_state == 2 else ret_qqq[i]
            cur_nav *= 1.0 + float(daily_r)
            if cur_nav < 0.0:
                cur_nav = 0.0

        d_str = dates[i]
        out_dates.append(d_str)
        out_values.append(round(cur_nav, 6))
        out_holdings.append(state_holdings[cur_state])

        # 计算当日收盘后的状态转移（换仓于下一交易日起生效）
        next_state = cur_state
        marker_info: dict[str, Any] | None = None
        is_position_switch = False

        if cur_state == 0:
            if is_bear_sig[i]:
                next_state = 1
                bear_peak = float(qqq_peak[i])
                q_px = float(qqq_close[i])
                marker_info = {
                    "date": d_str,
                    "effectiveDate": d_str,
                    "qqqPrice": round(q_px, 2),
                    "shape": "circle",
                    "hollow": True,
                    "color": "#E11D48",
                    "tag": "熊市",
                    "hud": f"熊市判断 · 前高 {bear_peak:.2f}",
                }
        elif cur_state == 1:
            if is_bear_sig[i]:
                bear_peak = float(qqq_peak[i])
            elif is_rev_sig[i]:
                next_state = 2
                in_state2_bear_wave = False
                ref_peak = bear_peak if bear_peak is not None else float(qqq_peak[i])
                tp_target = ref_peak * TAKE_PROFIT_MULT
                q_px = float(qqq_close[i])
                is_position_switch = True
                marker_info = {
                    "date": d_str,
                    "effectiveDate": dates[i + 1] if i + 1 < i1 else d_str,
                    "qqqPrice": round(q_px, 2),
                    "shape": "triangle",
                    "direction": "up",
                    "color": "#109868",
                    "tag": "→TQQQ",
                    "hud": "EMA8上穿21→TQQQ",
                }
        elif cur_state == 2:
            if tp_target is not None and qqq_close[i] >= tp_target:
                next_state = 0
                in_state2_bear_wave = False
                q_px = float(qqq_close[i])
                is_position_switch = True
                marker_info = {
                    "date": d_str,
                    "effectiveDate": dates[i + 1] if i + 1 < i1 else d_str,
                    "qqqPrice": round(q_px, 2),
                    "shape": "triangle",
                    "direction": "down",
                    "color": "#D97706",
                    "tag": "止盈→QQQ",
                    "hud": "止盈→QQQ",
                }
                bear_peak = None
                tp_target = None
            elif is_bear_sig[i]:
                bear_peak = float(qqq_peak[i])
                tp_target = bear_peak * TAKE_PROFIT_MULT
                if not in_state2_bear_wave:
                    in_state2_bear_wave = True
                    q_px = float(qqq_close[i])
                    marker_info = {
                        "date": d_str,
                        "effectiveDate": d_str,
                        "qqqPrice": round(q_px, 2),
                        "shape": "circle",
                        "hollow": True,
                        "color": "#E11D48",
                        "tag": "再入熊市",
                        "hud": f"再入熊市 · 前高 {bear_peak:.2f}",
                    }
            elif is_week_end[i]:
                in_state2_bear_wave = False

        if marker_info is not None and (not is_position_switch or i + 1 < i1):
            out_markers.append(marker_info)

        cur_state = next_state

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
    parser = argparse.ArgumentParser(description="运行 TQQQ/QQQ 周线择时2 策略回测")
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
        raise SystemExit("缺少行情数据或所选日期区间无有效交易日")

    vals = np.array(res["values"], dtype=float)
    final_mult = vals[-1] / vals[0]
    max_dd = float((vals / np.maximum.accumulate(vals) - 1.0).min())
    print(f"策略: {STRATEGY_LABEL}")
    print(f"区间: {res['dates'][0]} ~ {res['dates'][-1]} ({len(vals)} 交易日)")
    print(f"最终倍数: {final_mult:.2f}x | 累计收益: {(final_mult - 1) * 100:+.2f}% | 最大回撤: {max_dd * 100:.2f}%")
    print(f"事件数: {len(res['markers'])}")
    for m in res["markers"]:
        print(f"  信号日 {m['date']} -> 生效日 {m['effectiveDate']}: {m['hud']}")


if __name__ == "__main__":
    main()
