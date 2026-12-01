"""
TQQQ / QQQ 周线逃顶策略（纯后端实时计算模块）

策略规则（按所选观察窗口 [start_date, end_date] 实时计算）：
1. 初始状态：在当前所选观察窗口首个交易日满仓持有 QQQ（未进入熊市前一直持有 QQQ，不在牛市中途直接切 TQQQ）。
2. 熊市判断：当 QQQ 周线收盘跌破周线 MA40 且周线 RSI(14) < 50 时，判断进入熊市，记录对应前高。
3. 反转操作：在已进入熊市后，当 QQQ 周线收盘同时站上 MA10、MA20、MA40 上方时，判断迎来反转，
   于下一交易日起将 QQQ 全部转换为 100% TQQQ。
4. 获利了结（两层牛市逃顶清单，当 QQQ 涨至「前高 × 1.15」后启动判断，均基于周线收盘，次一交易日起生效）：
   - 第一层（高点预警区，前提已触及 前高 × 1.15）：
     满足以下任一条件时，于下一交易日起将 3/4 TQQQ 转换回 QQQ（持仓变为 25% TQQQ + 75% QQQ）：
       ① 过热型：周线 RSI(14) > 72 或 周线收盘相对周线 MA40 乖离 > +15%；
       ② 背离型：周线收盘创近 26 周新高、周线 RSI(14) 低于近 26 周最高周 RSI（且前高周 RSI >= 65）、
          周线 MACD 高位死叉（DIF > 0 且 MACD < 0），且周内日均量比 < 0.9x。
   - 第二层（顶部初确认）：
     持有剩余 25% TQQQ 期间（或触及 前高 × 1.15 后跳过第一层直接破位），当 QQQ 周线收盘 < 周线 MA20、
     周线 RSI(14) < 50 且周线 MACD < 0 时，于下一交易日起将剩余 TQQQ 全部转换回 QQQ，等待下一个熊市周期。
   - 若在反转操作之后、进入第一层获利了结之前又触发了新的熊市判断，则保持持有 TQQQ，
     并将前高更新为新触发熊市判断对应的前高。
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

STRATEGY_KEY = "strategy:tqqq_qqq_weekly_top_escape"
STRATEGY_LABEL = "TQQQ/QQQ 周线逃顶"
STRATEGY_DESC = (
    "窗口首日满仓QQQ；入熊后站上周线MA10/20/40转TQQQ；"
    "涨至前高×1.15后启动逃顶：一层预警减3/4回QQQ，二层破位(破周MA20+RSI<50+MACD死叉)全回QQQ"
)
REQUIRED_SYMBOLS = ("QQQ", "TQQQ")
ARM_TOP_MULT = 1.15
WEEKLY_RSI_OVERBOUGHT = 72.0
WEEKLY_BIAS40_OVERHEAT = 0.15
DIV_LOOKBACK_WEEKS = 26
DIV_MIN_PEAK_RSI = 65.0
DIV_MAX_VOL_RATIO = 0.90
REMAINING_TQQQ_WEIGHT = 0.25

# 缓存全历史预计算指标，拖动时间轴连续请求时无需重复计算
_PREPARED_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_VOL_CACHE: dict[Path, tuple[int, int, pd.Series | None]] = {}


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


def _load_qqq_volume() -> pd.Series | None:
    """尝试从 ../stockData/QQQ.csv 读取日线成交量（带 mtime 缓存），不存在时返回 None。"""
    csv_path = Path(__file__).resolve().parent.parent / "stockData" / "QQQ.csv"
    if not csv_path.exists():
        return None
    try:
        st = csv_path.stat()
        cached = _VOL_CACHE.get(csv_path)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]

        df = pd.read_csv(csv_path)
        lower = {c.strip().lower(): c for c in df.columns}
        d_col = lower.get("date") or lower.get("日期")
        v_col = lower.get("volume") or lower.get("成交量")
        if not d_col or not v_col:
            _VOL_CACHE[csv_path] = (st.st_mtime_ns, st.st_size, None)
            return None
        s = pd.Series(
            pd.to_numeric(df[v_col], errors="coerce").values,
            index=pd.to_datetime(df[d_col], errors="coerce").dt.tz_localize(None),
        ).dropna()
        s = s[s > 0].sort_index()
        _VOL_CACHE[csv_path] = (st.st_mtime_ns, st.st_size, s)
        return s
    except Exception:
        return None


def compute_weekly_signals(
    qqq_close: pd.Series,
    qqq_vol: pd.Series | None = None,
) -> pd.DataFrame:
    """基于 QQQ 全历史日线收盘价（及可选成交量）计算周线 MA10/20/40、RSI(14)、MACD、乖离率与三层逃顶信号。"""
    s = qqq_close.sort_index().dropna()
    if s.empty:
        return pd.DataFrame()

    df_daily = pd.DataFrame({"close": s})
    if qqq_vol is not None and not qqq_vol.empty:
        df_daily["volume"] = qqq_vol.reindex(df_daily.index)
    else:
        df_daily["volume"] = np.nan
    df_daily["week_period"] = df_daily.index.to_period("W-FRI")

    weekly_rows = df_daily.groupby("week_period", sort=True).agg(
        dt=("close", lambda x: x.index[-1]),
        w_close=("close", "last"),
        vol_avg=("volume", "mean"),
    ).set_index("dt")

    w_close = weekly_rows["w_close"]
    ma10 = w_close.rolling(10, min_periods=10).mean()
    ma20 = w_close.rolling(20, min_periods=20).mean()
    ma40 = w_close.rolling(40, min_periods=40).mean()
    rsi14 = compute_wilder_rsi(w_close, period=14)
    bias40 = w_close / ma40 - 1.0

    ema12 = w_close.ewm(span=12, adjust=False).mean()
    ema26 = w_close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    macd = 2.0 * (dif - dea)

    vol_avg = weekly_rows["vol_avg"]
    vol_ma20 = vol_avg.rolling(20, min_periods=20).mean()
    vol_ratio = vol_avg / vol_ma20

    max_c_26 = w_close.rolling(DIV_LOOKBACK_WEEKS, min_periods=DIV_LOOKBACK_WEEKS).max()
    max_rsi_26 = rsi14.rolling(DIV_LOOKBACK_WEEKS, min_periods=DIV_LOOKBACK_WEEKS).max()

    bear_sig = (w_close < ma40) & (rsi14 < 50.0)
    rev_sig = (w_close > ma10) & (w_close > ma20) & (w_close > ma40)

    # 第一层：高点预警（① 过热型 或 ② 缩量顶背离型）
    l1_rsi_sig = rsi14 > WEEKLY_RSI_OVERBOUGHT
    l1_bias_sig = bias40 > WEEKLY_BIAS40_OVERHEAT
    # 若成交量缺失，优雅降级为不阻断背离判断；有量时要求周内日均量比 < 0.90（避免节假日短周失真）
    vol_ok = vol_ratio.isna() | (vol_ratio < DIV_MAX_VOL_RATIO)
    l1_div_sig = (
        (w_close >= max_c_26 * 0.999)
        & (max_rsi_26 >= DIV_MIN_PEAK_RSI)
        & (rsi14 < max_rsi_26)
        & (dif > 0.0)
        & (macd < 0.0)
        & vol_ok
    )

    # 第二层：顶部初确认（周收盘 < MA20 且 周RSI < 50 且 周MACD < 0）
    l2_confirm_sig = (w_close < ma20) & (rsi14 < 50.0) & (macd < 0.0)

    # 若最后一周尚未结束（非周五且距今不足 3 天），不提前触发未完结周线信号
    if len(weekly_rows) > 0:
        last_dt = weekly_rows.index[-1]
        if last_dt.weekday() < 4 and (pd.Timestamp.now().normalize() - last_dt).days < 3:
            bear_sig.iloc[-1] = False
            rev_sig.iloc[-1] = False
            l1_rsi_sig.iloc[-1] = False
            l1_bias_sig.iloc[-1] = False
            l1_div_sig.iloc[-1] = False
            l2_confirm_sig.iloc[-1] = False

    return pd.DataFrame(
        {
            "w_close": w_close,
            "ma10": ma10,
            "ma20": ma20,
            "ma40": ma40,
            "rsi14": rsi14,
            "bias40": bias40,
            "vol_ratio": vol_ratio,
            "bear_sig": bear_sig.fillna(False).astype(bool),
            "rev_sig": rev_sig.fillna(False).astype(bool),
            "l1_rsi_sig": l1_rsi_sig.fillna(False).astype(bool),
            "l1_bias_sig": l1_bias_sig.fillna(False).astype(bool),
            "l1_div_sig": l1_div_sig.fillna(False).astype(bool),
            "l2_confirm_sig": l2_confirm_sig.fillna(False).astype(bool),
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

    qqq_vol = _load_qqq_volume()
    vol_key = (len(qqq_vol), qqq_vol.index[-1]) if qqq_vol is not None and not qqq_vol.empty else (0, None)

    cache_key = (
        len(qqq_full),
        qqq_full.index[-1],
        float(qqq_full.iloc[-1]),
        len(tqqq_full),
        tqqq_full.index[-1],
        float(tqqq_full.iloc[-1]),
        vol_key,
    )
    cached = _PREPARED_CACHE.get(cache_key)
    if cached is not None:
        return cached

    weekly_df = compute_weekly_signals(qqq_full, qqq_vol=qqq_vol)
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

    wmap = weekly_df.to_dict("index")
    idx_list = aligned.index

    ctx = {
        "dates": idx_list.strftime("%Y-%m-%d").tolist(),
        "qqq_close": aligned["QQQ"].to_numpy(dtype=float),
        "tqqq_close": aligned["TQQQ"].to_numpy(dtype=float),
        "qqq_peak": aligned["QQQ_PEAK"].to_numpy(dtype=float),
        "is_week_end": np.array([ts in wmap for ts in idx_list], dtype=bool),
        "is_bear_sig": np.array([bool(wmap[ts]["bear_sig"]) if ts in wmap else False for ts in idx_list], dtype=bool),
        "is_rev_sig": np.array([bool(wmap[ts]["rev_sig"]) if ts in wmap else False for ts in idx_list], dtype=bool),
        "is_l1_rsi": np.array([bool(wmap[ts]["l1_rsi_sig"]) if ts in wmap else False for ts in idx_list], dtype=bool),
        "is_l1_bias": np.array([bool(wmap[ts]["l1_bias_sig"]) if ts in wmap else False for ts in idx_list], dtype=bool),
        "is_l1_div": np.array([bool(wmap[ts]["l1_div_sig"]) if ts in wmap else False for ts in idx_list], dtype=bool),
        "is_l2_confirm": np.array(
            [bool(wmap[ts]["l2_confirm_sig"]) if ts in wmap else False for ts in idx_list], dtype=bool
        ),
        "w_rsi": np.array(
            [float(wmap[ts]["rsi14"]) if (ts in wmap and pd.notna(wmap[ts]["rsi14"])) else np.nan for ts in idx_list],
            dtype=float,
        ),
        "w_bias40": np.array(
            [float(wmap[ts]["bias40"]) if (ts in wmap and pd.notna(wmap[ts]["bias40"])) else np.nan for ts in idx_list],
            dtype=float,
        ),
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


def _holding_label(weight_tqqq: float) -> str:
    if weight_tqqq >= 0.995:
        return "TQQQ"
    if weight_tqqq <= 0.005:
        return "QQQ"
    pct = max(1, min(99, int(round(weight_tqqq * 100.0))))
    return f"{pct}%TQQQ"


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
    tqqq_close = ctx["tqqq_close"]
    qqq_peak = ctx["qqq_peak"]
    is_week_end = ctx["is_week_end"]
    is_bear_sig = ctx["is_bear_sig"]
    is_rev_sig = ctx["is_rev_sig"]
    is_l1_rsi = ctx["is_l1_rsi"]
    is_l1_bias = ctx["is_l1_bias"]
    is_l1_div = ctx["is_l1_div"]
    is_l2_confirm = ctx["is_l2_confirm"]
    w_rsi = ctx["w_rsi"]
    w_bias40 = ctx["w_bias40"]

    # State 0: 初始/清仓后持有 100% QQQ（等待进入下一个熊市周期）
    # State 1: 已入熊市持有 100% QQQ（等待反转信号）
    # State 2: 反转后持有 100% TQQQ（涨至前高*1.15后解锁逃顶判断；触发第一层减至 25% TQQQ；中途再入熊则更新前高）
    # State 3: 第一层预警减仓后持有 25% TQQQ + 75% QQQ（触发第二层时次日全回 QQQ）
    cur_state = 0
    shares_qqq = 1.0 / float(qqq_close[i0])
    shares_tqqq = 0.0
    bear_peak: float | None = None
    top_watch_armed = False
    in_state2_bear_wave = False

    out_dates: list[str] = []
    out_values: list[float] = []
    out_holdings: list[str] = []
    out_markers: list[dict[str, Any]] = []

    for i in range(i0, i1):
        q_px = float(qqq_close[i])
        t_px = float(tqqq_close[i])
        cur_nav = max(0.0, shares_qqq * q_px + shares_tqqq * t_px)
        tqqq_w = (shares_tqqq * t_px / cur_nav) if cur_nav > 0.0 else 0.0

        d_str = dates[i]
        out_dates.append(d_str)
        out_values.append(round(cur_nav, 6))
        out_holdings.append(_holding_label(tqqq_w))

        # 计算当日收盘后的状态转移（换仓于下一交易日起生效）
        next_state = cur_state
        marker_info: dict[str, Any] | None = None
        is_position_switch = False

        if cur_state == 0:
            if is_bear_sig[i]:
                next_state = 1
                bear_peak = float(qqq_peak[i])
                top_watch_armed = False
                marker_info = {
                    "date": d_str,
                    "effectiveDate": d_str,
                    "qqqPrice": round(q_px, 2),
                    "shape": "circle",
                    "hollow": True,
                    "color": "#E11D48",
                    "tag": f"熊市 ({q_px:.2f})",
                    "hud": f"熊市判断 · 前高 {bear_peak:.2f}",
                }
        elif cur_state == 1:
            if is_bear_sig[i]:
                bear_peak = float(qqq_peak[i])
            elif is_rev_sig[i]:
                next_state = 2
                in_state2_bear_wave = False
                bear_peak = bear_peak if bear_peak is not None else float(qqq_peak[i])
                top_watch_armed = False
                if i + 1 < i1 and cur_nav > 0.0:
                    shares_qqq = 0.0
                    shares_tqqq = cur_nav / t_px
                is_position_switch = True
                marker_info = {
                    "date": d_str,
                    "effectiveDate": dates[i + 1] if i + 1 < i1 else d_str,
                    "qqqPrice": round(q_px, 2),
                    "shape": "triangle",
                    "direction": "up",
                    "color": "#109868",
                    "tag": "→TQQQ",
                    "hud": "反转→TQQQ",
                }
        elif cur_state == 2:
            if bear_peak is not None and q_px >= bear_peak * ARM_TOP_MULT:
                top_watch_armed = True
            hit_l1 = top_watch_armed and (bool(is_l1_rsi[i]) or bool(is_l1_bias[i]) or bool(is_l1_div[i]))
            if hit_l1:
                next_state = 3
                in_state2_bear_wave = False
                if i + 1 < i1 and cur_nav > 0.0:
                    shares_tqqq = (REMAINING_TQQQ_WEIGHT * cur_nav) / t_px
                    shares_qqq = ((1.0 - REMAINING_TQQQ_WEIGHT) * cur_nav) / q_px
                reasons: list[str] = []
                if is_l1_rsi[i]:
                    reasons.append(f"周RSI {w_rsi[i]:.1f}")
                if is_l1_bias[i]:
                    reasons.append(f"乖离+{w_bias40[i] * 100:.1f}%")
                if is_l1_div[i]:
                    reasons.append("顶背离缩量")
                reason_txt = "+".join(reasons)
                is_position_switch = True
                marker_info = {
                    "date": d_str,
                    "effectiveDate": dates[i + 1] if i + 1 < i1 else d_str,
                    "qqqPrice": round(q_px, 2),
                    "shape": "triangle",
                    "direction": "down",
                    "hollow": True,
                    "color": "#F59E0B",
                    "tag": "一层→25%",
                    "hud": f"一层预警({reason_txt})→25%TQQQ",
                }
            elif top_watch_armed and bool(is_l2_confirm[i]):
                if i + 1 < i1 and cur_nav > 0.0:
                    shares_qqq = cur_nav / q_px
                    shares_tqqq = 0.0
                in_state2_bear_wave = False
                is_position_switch = True
                marker_info = {
                    "date": d_str,
                    "effectiveDate": dates[i + 1] if i + 1 < i1 else d_str,
                    "qqqPrice": round(q_px, 2),
                    "shape": "triangle",
                    "direction": "down",
                    "hollow": False,
                    "color": "#D97706",
                    "tag": "逃顶→QQQ",
                    "hud": "逃顶→QQQ(二层破周MA20+RSI<50+MACD死叉)",
                }
                next_state = 0
                bear_peak = None
                top_watch_armed = False
            elif is_bear_sig[i]:
                bear_peak = float(qqq_peak[i])
                top_watch_armed = False
                if not in_state2_bear_wave:
                    in_state2_bear_wave = True
                    marker_info = {
                        "date": d_str,
                        "effectiveDate": d_str,
                        "qqqPrice": round(q_px, 2),
                        "shape": "circle",
                        "hollow": True,
                        "color": "#E11D48",
                        "tag": f"再入熊市 ({q_px:.2f})",
                        "hud": f"再入熊市 · 前高 {bear_peak:.2f}",
                    }
            elif is_week_end[i]:
                in_state2_bear_wave = False
        elif cur_state == 3:
            if bool(is_l2_confirm[i]):
                if i + 1 < i1 and cur_nav > 0.0:
                    shares_qqq = cur_nav / q_px
                    shares_tqqq = 0.0
                is_position_switch = True
                marker_info = {
                    "date": d_str,
                    "effectiveDate": dates[i + 1] if i + 1 < i1 else d_str,
                    "qqqPrice": round(q_px, 2),
                    "shape": "triangle",
                    "direction": "down",
                    "hollow": False,
                    "color": "#D97706",
                    "tag": "二层→QQQ",
                    "hud": "逃顶清仓→QQQ(二层破周MA20+RSI<50+MACD死叉)",
                }
                next_state = 0
                bear_peak = None
                top_watch_armed = False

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
    parser = argparse.ArgumentParser(description="运行 TQQQ/QQQ 周线逃顶策略回测")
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
    print(f"换仓次数: {len(res['markers'])}")
    for m in res["markers"]:
        print(f"  信号日 {m['date']} -> 生效日 {m['effectiveDate']}: {m['hud']}")


if __name__ == "__main__":
    main()
