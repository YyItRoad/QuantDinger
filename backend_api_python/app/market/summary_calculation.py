"""M01 从核验后的收盘槽位计算摘要。以连续窗口计算指标，缺失字段显式给出 null。"""

from math import isfinite

import pandas as pd

from app.services.factors import compute_talib_indicator

from .source import LOOKBACK_BARS, WINDOW_BARS, utc_text

SMA_WINDOWS = (7, 20, 90)
CHANGE_WINDOW = 5
MOMENTUM_WINDOWS = (3, 5, 10, 20)
DIRECTION_WINDOW = 10
ATR_PERIOD = 14
RANGE_WINDOWS = (10, 20, 60)
VOLUME_WINDOWS = (5, 20)
BAR_COLUMNS = ("open_time", "open", "high", "low", "close", "volume")

CALCULATION_CONFIG = {
    "window_bars": WINDOW_BARS, "lookback_bars": LOOKBACK_BARS,
    "sma_windows": SMA_WINDOWS, "sma_change_window": CHANGE_WINDOW,
    "momentum_windows": MOMENTUM_WINDOWS, "direction_count_window": DIRECTION_WINDOW,
    "atr_period": ATR_PERIOD, "atr_smoothing": "wilder", "atr_change_window": CHANGE_WINDOW,
    "atr_seed": "mean_first_14_consecutive_tr", "range_windows": RANGE_WINDOWS,
    "volume_average_windows": VOLUME_WINDOWS, "percentage_unit": "percent", "volume_basis": "provider_reported",
}


def _finite(value):
    return float(value) if value is not None and isfinite(value) else None


def _ratio(numerator, denominator, scale=1):
    return _finite(numerator / denominator * scale) if numerator is not None and denominator else None


def _change(current, previous):
    value = _ratio(current, previous)
    return _finite(100 * (value - 1)) if value is not None else None


def _price(current, previous):
    keys = ("open", "high", "low", "close", "previous_close", "change_pct", "amplitude_pct",
            "body_pct", "upper_wick_pct", "lower_wick_pct")
    if current is None:
        return dict.fromkeys(keys)
    opening, high, low, close = current.open, current.high, current.low, current.close
    previous_close = previous.close if previous else None
    return dict(zip(keys, (
        opening, high, low, close, previous_close, _change(close, previous_close),
        _ratio(high - low, previous_close, 100), _ratio(abs(close - opening), high - low, 100),
        _ratio(high - max(opening, close), high - low, 100), _ratio(min(opening, close) - low, high - low, 100),
    )))


def _moving_average(frame, close):
    result = {}
    for size in SMA_WINDOWS:
        value = average_change = None
        if len(frame) >= size:
            values = compute_talib_indicator("SMA", frame, {"timeperiod": size}).tolist()
            value = _finite(values[-1])
            if len(frame) >= size + CHANGE_WINDOW:
                tail = values[-(CHANGE_WINDOW + 1):]
                changes = [_change(new, old) for old, new in zip(tail, tail[1:])]
                if all(change is not None for change in changes):
                    average_change = _finite(sum(changes) / CHANGE_WINDOW)
        result[f"sma{size}"] = dict(value=value, avg_change_5_pct=average_change,
                                     price_distance_pct=_change(close, value))
    return result


def _momentum(tail, close):
    result = {
        f"return_{size}_pct": _change(close, tail[-size - 1].close) if len(tail) > size else None
        for size in MOMENTUM_WINDOWS
    }
    counts = dict.fromkeys(("up", "down", "flat"))
    if len(tail) > DIRECTION_WINDOW:
        bars = tail[-(DIRECTION_WINDOW + 1):]
        pairs = [(a.close, b.close) for a, b in zip(bars, bars[1:])]
        counts = dict(up=sum(a < b for a, b in pairs), down=sum(a > b for a, b in pairs),
                      flat=sum(a == b for a, b in pairs))
    return {**result, "last_10": counts}


def _volatility(frame, tail, period):
    tr = atr = previous = compare = seeded = None
    if len(frame) >= 2:
        tr = _finite(compute_talib_indicator("TRANGE", frame).iloc[-1])
    if len(frame) > ATR_PERIOD:
        # 第一个点提供前收。TA-Lib 以其后首 14 个 TR 平均初始化 Wilder ATR。
        values = compute_talib_indicator("ATR", frame, {"timeperiod": ATR_PERIOD}).tolist()
        atr, previous = _finite(values[-1]), _finite(values[-2])
        compare = _finite(values[-(CHANGE_WINDOW + 1)]) if len(values) > CHANGE_WINDOW else None
        if atr is not None:
            seeded = utc_text(tail[ATR_PERIOD].time + period)
    close = tail[-1].close if tail else None
    return dict(tr=tr, atr14=atr, atr_pct=_ratio(atr, close, 100), atr_change_pct=_change(atr, compare),
                tr_to_previous_atr=_ratio(tr, previous)), seeded


def _extremes(tail, size):
    if len(tail) < size:
        return None, None, None, None
    high = max(tail[-size:], key=lambda bar: (bar.high, bar.time))
    low = min(tail[-size:], key=lambda bar: (bar.low, -bar.time))
    return high.high, utc_text(high.time), low.low, utc_text(low.time)


def _ranges(tail, before, close):
    result = {}
    for size in RANGE_WINDOWS:
        high, high_at, low, low_at = _extremes(tail, size)
        prior_high, prior_high_at, prior_low, prior_low_at = _extremes(before, size)
        width = _finite(high - low) if high is not None else None
        distance_high = high - close if high is not None else None
        distance_low = close - low if low is not None else None
        result[f"last_{size}"] = dict(
            high=high, high_at=high_at, low=low, low_at=low_at, width=width,
            width_pct=_ratio(width, low, 100), position_pct=_ratio(distance_low, width, 100),
            distance_to_high=distance_high, distance_to_low=distance_low,
            distance_to_high_pct=_ratio(distance_high, close, 100),
            distance_to_low_pct=_ratio(distance_low, close, 100), prior_high=prior_high,
            prior_high_at=prior_high_at, prior_low=prior_low, prior_low_at=prior_low_at,
        )
    return result


def _volume(unit, current, before):
    value = current.volume if current else None
    result = {"unit": unit, "current": value}
    for size in VOLUME_WINDOWS:
        tail = before[-size:]
        average = None
        if len(tail) == size and all(bar.volume is not None for bar in tail):
            average = _finite(sum(bar.volume for bar in tail) / size)
        result[f"average_prev_{size}"] = average
        result[f"relative_to_prev_{size}"] = _ratio(value, average)
    return result


def _continuous_tail(window, latest):
    tail = []
    for stamp in range(latest, window.start - window.period - 1, -window.period):
        bar = window.candles.get(stamp)
        if bar is None:
            break
        tail.append(bar)
    return list(reversed(tail))


def _missing_fields(result, prefix=""):
    fields = []
    for key, value in result.items():
        path = f"{prefix}.{key}" if prefix else key
        if value is None:
            fields.append(path)
        elif isinstance(value, dict):
            fields.extend(_missing_fields(value, path))
    return fields


def _quality(window, actual, valid, contiguous, missing):
    actual_close = actual.time + window.period if actual else None
    quality = dict(status="ok", source=window.source, valid_count=valid,
                   actual_close_at=utc_text(actual_close) if actual_close is not None else None)
    reasons = list(window.reasons)
    # 完全无有效 K 线时原因已说明查询失败，不逐个枚举 120 个不可核验的槽位。
    gaps = [utc_text(time) for time in window.openings if time not in window.candles] if actual else []
    lag = (window.expected_close - actual_close) // window.period if actual_close is not None else None
    if lag:
        reasons.append("latest_bar_missing")
    if not actual and not reasons:
        reasons.append("no_valid_bars")
    if actual and window.start - window.period not in window.candles:
        reasons.append("lookback_bar_missing")
    if gaps:
        reasons.append("data_gap")
    if window.duplicates:
        reasons.append("duplicate_bars")
    if window.anomalies:
        reasons.extend(issue["code"] for issue in window.anomalies)
    if not actual or reasons or missing:
        quality["status"] = "partial" if actual else "error"
        if window.origin is not None:
            quality["expected_close_at"] = utc_text(window.expected_close)
        quality["contiguous_count"] = contiguous
        quality["reasons"] = sorted(set(reasons or ["missing_fields"]))
        if lag is not None:
            quality["lag_periods"] = lag
        if gaps:
            quality["gaps"] = [{"code": "missing_bar", "count": len(gaps), "open_times": gaps}]
        if window.duplicates:
            quality["duplicates"] = window.duplicates
        if window.anomalies:
            quality["anomalies"] = window.anomalies
        if missing:
            quality["missing_fields"] = missing
        if lag and window.fetched_at:
            quality["fetched_at"] = window.fetched_at
    return quality


def calculate_period(window, recent_bars_limit, compact):
    bars = [window.candles[time] for time in window.openings if time in window.candles]
    current = bars[-1] if bars else None
    tail = _continuous_tail(window, current.time) if current else []
    before = tail[:-1]
    frame = pd.DataFrame(
        [(bar.high, bar.low, bar.close) for bar in tail], columns=["high", "low", "close"],
    )
    close = current.close if current else None
    volatility, seeded = _volatility(frame, tail, window.period)
    data = {
        "price": _price(current, before[-1] if before else None),
        "moving_average": _moving_average(frame, close),
        "momentum": _momentum(tail, close),
        "volatility": volatility,
        "range": _ranges(tail, before, close),
        "volume": _volume(window.volume_unit, current, before),
    }
    # 单位属于可选元数据，缺少单位不会妨碍同一序列内的均量和量比计算。
    missing = [path for path in _missing_fields(data) if path != "volume.unit"] if current else list(data)
    recent = [bar.compact() for bar in bars[-recent_bars_limit:]]
    return {
        "period_config": dict(period_seconds=window.period, candle_origin_seconds=window.origin,
                              atr_seeded_at=seeded),
        **data,
        "recent_bars": (
            {"format": "compact", "columns": BAR_COLUMNS, "rows": recent} if compact else
            {"format": "objects", "items": [dict(zip(BAR_COLUMNS, row)) for row in recent]}
        ),
        "quality": _quality(window, current, len(bars), min(len(tail), WINDOW_BARS), missing),
    }
