"""
BTC Trade Plan Bot (Binance -> Telegram)
----------------------------------------------------------------------------
Phân tích BTCUSDT trên 3 khung 30m / 1h / 4h (chỉ dùng nến ĐÃ ĐÓNG):
  - Xu hướng theo EMA34 / EMA89
  - RSI(14), ATR(14)
  - Vùng hỗ trợ / kháng cự: gom các đỉnh-đáy (pivot) của 3 khung + đường EMA34/89 của 1h và 4h
  - Kế hoạch LONG / SHORT: vùng vào, cắt lỗ (SL), các mục tiêu (TP) và tỷ lệ lời/lỗ (R:R)

Khi nào gửi Telegram:
  1) BÁO CÁO ĐỊNH KỲ: mỗi khi nến 4h vừa đóng (xu hướng, RSI, vùng S/R, kế hoạch đang chờ).
  2) TÍN HIỆU VÀO LỆNH: khi nến 30m vừa đóng "bật" khỏi vùng hỗ trợ (long) / bị "từ chối" tại
     vùng kháng cự (short) và kế hoạch đạt điều kiện (cùng xu hướng khung lớn, R:R đủ tốt, RSI không quá nóng).
  3) FORCE_REPORT=true: gửi báo cáo đầy đủ ngay (dùng để test).

LƯU Ý: đây là công cụ hỗ trợ ra quyết định, KHÔNG đảm bảo lợi nhuận. Hãy backtest/chạy thử với vốn nhỏ trước.
Dữ liệu dùng giá BTCUSDT Spot (API Futures của Binance bị chặn khi gọi từ GitHub Actions).
"""

import os
import time
from datetime import datetime, timezone, timedelta

import requests

BINANCE_SPOT_BASE = "https://data-api.binance.vision"
SYMBOL = "BTCUSDT"

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# (nhãn, khung Binance, trọng số khi tính độ mạnh vùng S/R)
TIMEFRAMES = [("30M", "30m", 1), ("1H", "1h", 2), ("4H", "4h", 3)]
# trọng số khi tính độ đồng thuận xu hướng
TREND_WEIGHTS = {"30M": 1, "1H": 2, "4H": 2}

HISTORY_LIMIT = 500
EMA_FAST = 34
EMA_SLOW = 89
RSI_PERIOD = 14
ATR_PERIOD = 14

# --- Vùng hỗ trợ / kháng cự ---
PIVOT_LOOKBACK = 5        # 1 đỉnh/đáy phải cao/thấp hơn 5 nến mỗi bên
SR_MAX_CANDLES = 300      # chỉ xét 300 nến gần nhất của mỗi khung
CLUSTER_ATR = 0.5         # gộp các mức cách nhau không quá 0.5 x ATR(1h) thành 1 vùng
MIN_ZONE_STRENGTH = 3     # vùng phải đủ "mạnh" mới dùng (vd 1 đáy 4h, hoặc 2 đáy 1h...)

# --- Kế hoạch giao dịch ---
MIN_BIAS_SCORE = 3        # độ đồng thuận xu hướng tối thiểu (thang -5..+5) mới cho phép long/short
SL_ATR_BUFFER = 0.5       # SL nằm ngoài vùng thêm 0.5 x ATR(1h)
ENTRY_ZONE_ATR = 0.3      # giá cách vùng không quá 0.3 x ATR(1h) thì coi là "đang ở vùng"
MIN_RR = 2.0              # tỷ lệ lời/lỗ tối thiểu tới ít nhất 1 mục tiêu
MAX_SL_PERCENT = 4.0      # SL xa hơn 4% giá thì bỏ (quá rộng)
RSI_LONG_MAX_1H = 70      # không long đuổi khi RSI 1h quá nóng
RSI_LONG_MAX_4H = 75
RSI_SHORT_MIN_1H = 30     # không short đuổi khi RSI 1h quá thấp
RSI_SHORT_MIN_4H = 25

# --- Quản lý vốn (tùy chọn) ---
RISK_PERCENT = 1.0        # rủi ro mỗi lệnh = 1% vốn
FRESH_WINDOW_MINUTES = 25  # chỉ coi là "vừa đóng nến" nếu nến đóng cách đây không quá số phút này


def env_float(name):
    try:
        return float(os.environ.get(name, "").strip())
    except ValueError:
        return None


ACCOUNT_USDT = env_float("ACCOUNT_USDT")
FORCE_REPORT = os.environ.get("FORCE_REPORT", "").strip().lower() in ("1", "true", "yes")


# ------------------------------------------------------------------ dữ liệu
def fetch_candles(interval, now_ms=None):
    """Tải nến và BỎ nến đang chạy dở. Trả về dict các list: open/high/low/close/close_time."""
    r = requests.get(
        f"{BINANCE_SPOT_BASE}/api/v3/klines",
        params={"symbol": SYMBOL, "interval": interval, "limit": HISTORY_LIMIT},
        timeout=20,
    )
    r.raise_for_status()
    now_ms = now_ms or time.time() * 1000
    closed = [k for k in r.json() if k[6] < now_ms]
    return {
        "open": [float(k[1]) for k in closed],
        "high": [float(k[2]) for k in closed],
        "low": [float(k[3]) for k in closed],
        "close": [float(k[4]) for k in closed],
        "close_time": [k[6] for k in closed],
    }


# ---------------------------------------------------------------- chỉ báo
def ema_last(values, period):
    if len(values) < period:
        return None
    ema = sum(values[:period]) / period
    k = 2 / (period + 1)
    for v in values[period:]:
        ema = (v - ema) * k + ema
    return ema


def rsi_last(closes, period=RSI_PERIOD):
    if len(closes) < period + 1:
        return None
    deltas = [closes[i + 1] - closes[i] for i in range(len(closes) - 1)]
    gains = [d if d > 0 else 0 for d in deltas]
    losses = [-d if d < 0 else 0 for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def atr_last(highs, lows, closes, period=ATR_PERIOD):
    if len(closes) < period + 1:
        return None
    trs = [
        max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        for i in range(1, len(closes))
    ]
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def trend_state(candles):
    """+1 tăng (EMA34 > EMA89 và giá > EMA34), -1 giảm (ngược lại), 0 trung tính / đang điều chỉnh."""
    c = candles["close"]
    e_fast, e_slow = ema_last(c, EMA_FAST), ema_last(c, EMA_SLOW)
    if e_fast is None or e_slow is None:
        return 0, e_fast, e_slow
    if e_fast > e_slow and c[-1] > e_fast:
        return 1, e_fast, e_slow
    if e_fast < e_slow and c[-1] < e_fast:
        return -1, e_fast, e_slow
    return 0, e_fast, e_slow


# ------------------------------------------------------- vùng hỗ trợ / kháng cự
def find_pivots(highs, lows, k=PIVOT_LOOKBACK):
    ph, pl = [], []
    for i in range(k, len(highs) - k):
        neighbors = [j for j in range(i - k, i + k + 1) if j != i]
        if all(highs[i] > highs[j] for j in neighbors):
            ph.append(highs[i])
        if all(lows[i] < lows[j] for j in neighbors):
            pl.append(lows[i])
    return ph, pl


def collect_levels(data):
    """Danh sách (giá, trọng số, nhãn) gồm đỉnh/đáy pivot của 3 khung và EMA34/89 của 1h, 4h."""
    levels = []
    for label, _, weight in TIMEFRAMES:
        d = data[label]
        highs, lows = d["high"][-SR_MAX_CANDLES:], d["low"][-SR_MAX_CANDLES:]
        ph, pl = find_pivots(highs, lows)
        levels += [(p, weight, f"đỉnh {label}") for p in ph]
        levels += [(p, weight, f"đáy {label}") for p in pl]
    for label, weight in (("1H", 2), ("4H", 3)):
        closes = data[label]["close"]
        for period in (EMA_FAST, EMA_SLOW):
            e = ema_last(closes, period)
            if e is not None:
                levels.append((e, weight, f"EMA{period} {label}"))
    return levels


def build_zones(levels, tolerance):
    """Gom các mức giá gần nhau thành vùng. Mỗi vùng: low/high/mid/strength/labels."""
    zones, current = [], []

    def flush():
        prices = [x[0] for x in current]
        weights = [x[1] for x in current]
        zones.append({
            "low": min(prices),
            "high": max(prices),
            "mid": sum(p * w for p, w in zip(prices, weights)) / sum(weights),
            "strength": sum(weights),
            "labels": sorted({x[2] for x in current}),
        })

    for lv in sorted(levels, key=lambda x: x[0]):
        if current and lv[0] - current[0][0] > tolerance:
            flush()
            current = []
        current.append(lv)
    if current:
        flush()
    return [z for z in zones if z["strength"] >= MIN_ZONE_STRENGTH]


# ------------------------------------------------------------- kế hoạch giao dịch
def evaluate_plan(direction, price, atr, zones, rsi_1h, rsi_4h, market_entry=False):
    """
    Dựng kế hoạch cho 1 hướng. Trả về dict có khóa:
      valid (bool), reason (nếu không hợp lệ), zone, entry, sl, targets, risk_pct, in_zone.
    market_entry=True: vào lệnh ngay tại giá hiện tại (dùng khi nến 30m vừa bật khỏi vùng),
    ngược lại: nếu giá còn xa vùng thì đặt điểm vào ở mép vùng và chờ giá về.
    """
    tol = ENTRY_ZONE_ATR * atr
    plan = {"direction": direction, "valid": False, "reason": ""}

    if direction == "long":
        cands = [z for z in zones if z["mid"] < price]
        if not cands:
            plan["reason"] = "không có vùng hỗ trợ đủ mạnh bên dưới giá"
            return plan
        z = max(cands, key=lambda x: x["high"])          # hỗ trợ gần nhất bên dưới
        in_zone = price <= z["high"] + tol
        entry = price if (in_zone or market_entry) else z["high"]
        sl = z["low"] - SL_ATR_BUFFER * atr
        risk = entry - sl
        opp = sorted((x for x in zones if x["low"] > entry), key=lambda x: x["low"])
        targets_px = [x["low"] for x in opp[:3]]
        if rsi_1h is not None and rsi_1h >= RSI_LONG_MAX_1H or rsi_4h is not None and rsi_4h >= RSI_LONG_MAX_4H:
            plan["reason"] = "RSI đang quá nóng, không nên long đuổi"
    else:
        cands = [z for z in zones if z["mid"] > price]
        if not cands:
            plan["reason"] = "không có vùng kháng cự đủ mạnh bên trên giá"
            return plan
        z = min(cands, key=lambda x: x["low"])           # kháng cự gần nhất bên trên
        in_zone = price >= z["low"] - tol
        entry = price if (in_zone or market_entry) else z["low"]
        sl = z["high"] + SL_ATR_BUFFER * atr
        risk = sl - entry
        opp = sorted((x for x in zones if x["high"] < entry), key=lambda x: -x["high"])
        targets_px = [x["high"] for x in opp[:3]]
        if rsi_1h is not None and rsi_1h <= RSI_SHORT_MIN_1H or rsi_4h is not None and rsi_4h <= RSI_SHORT_MIN_4H:
            plan["reason"] = "RSI đang quá thấp, không nên short đuổi"

    plan.update({"zone": z, "entry": entry, "sl": sl, "in_zone": in_zone})
    if risk <= 0:
        plan["reason"] = plan["reason"] or "khoảng cách SL không hợp lệ"
        return plan

    plan["risk"] = risk
    plan["risk_pct"] = risk / entry * 100
    plan["targets"] = [
        {"price": tp, "rr": abs(tp - entry) / risk} for tp in targets_px
    ]

    if plan["reason"]:
        return plan
    if plan["risk_pct"] > MAX_SL_PERCENT:
        plan["reason"] = f"SL quá xa ({plan['risk_pct']:.1f}% giá)"
        return plan
    if not plan["targets"]:
        plan["reason"] = "chưa có vùng mục tiêu phía trước để tính R:R"
        return plan
    best_rr = max(t["rr"] for t in plan["targets"])
    if best_rr < MIN_RR:
        plan["reason"] = f"R:R tối đa chỉ {best_rr:.1f}, thấp hơn mức tối thiểu {MIN_RR:.1f}"
        return plan

    plan["valid"] = True
    return plan


def rejection_candle(direction, candle, zone, atr):
    """
    Nến 30m vừa đóng có "bật" khỏi vùng không?
      long : nến xanh, bóng dưới chạm vào vùng hỗ trợ và đóng cửa vẫn nằm trên đáy vùng.
      short: nến đỏ, bóng trên chạm vào vùng kháng cự và đóng cửa vẫn nằm dưới đỉnh vùng.
    """
    o, h, l, c = candle
    tol = ENTRY_ZONE_ATR * atr
    if direction == "long":
        return c > o and l <= zone["high"] + tol and c > zone["low"]
    return c < o and h >= zone["low"] - tol and c < zone["high"]


# ------------------------------------------------------------------- phân tích
def analyze(data, now_ms=None):
    now_ms = now_ms or time.time() * 1000
    c30, c1h, c4h = data["30M"], data["1H"], data["4H"]
    price = c30["close"][-1]

    atr1h = atr_last(c1h["high"], c1h["low"], c1h["close"])
    if atr1h is None:
        raise ValueError("Không đủ dữ liệu để tính ATR")

    trends, bias = {}, 0
    for label, _, _ in TIMEFRAMES:
        state, e_fast, e_slow = trend_state(data[label])
        trends[label] = {"state": state, "ema_fast": e_fast, "ema_slow": e_slow}
        bias += TREND_WEIGHTS[label] * state

    rsi = {label: rsi_last(data[label]["close"]) for label, _, _ in TIMEFRAMES}

    zones = build_zones(collect_levels(data), CLUSTER_ATR * atr1h)
    supports = sorted((z for z in zones if z["mid"] < price), key=lambda z: -z["high"])
    resistances = sorted((z for z in zones if z["mid"] >= price), key=lambda z: z["low"])

    direction = "long" if bias >= MIN_BIAS_SCORE else "short" if bias <= -MIN_BIAS_SCORE else None
    plan = evaluate_plan(direction, price, atr1h, zones, rsi["1H"], rsi["4H"]) if direction else None

    age_30m = (now_ms - c30["close_time"][-1]) / 60000
    age_4h = (now_ms - c4h["close_time"][-1]) / 60000

    # Tín hiệu vào lệnh: nến 30m vừa đóng bật khỏi vùng, và nếu vào ngay tại giá hiện tại
    # thì kế hoạch (SL, R:R, RSI) vẫn đạt điều kiện.
    entry_plan = None
    if plan and plan.get("zone") and age_30m <= FRESH_WINDOW_MINUTES:
        last_candle = (c30["open"][-1], c30["high"][-1], c30["low"][-1], c30["close"][-1])
        if rejection_candle(plan["direction"], last_candle, plan["zone"], atr1h):
            candidate = evaluate_plan(plan["direction"], price, atr1h, zones,
                                      rsi["1H"], rsi["4H"], market_entry=True)
            if candidate["valid"]:
                entry_plan = candidate

    return {
        "price": price, "atr1h": atr1h, "trends": trends, "bias": bias, "rsi": rsi,
        "supports": supports, "resistances": resistances,
        "direction": direction, "plan": plan,
        "entry_plan": entry_plan,
        "entry_signal": entry_plan is not None,
        "four_hour_just_closed": age_4h <= FRESH_WINDOW_MINUTES,
    }


# ---------------------------------------------------------------------- tin nhắn
def fmt(x):
    return f"{x:,.1f}"


def zone_line(z):
    labels = ", ".join(z["labels"][:3])
    return f"• {fmt(z['low'])} – {fmt(z['high'])}  (độ mạnh {z['strength']}: {labels})"


def position_text(plan):
    if ACCOUNT_USDT:
        risk_usd = ACCOUNT_USDT * RISK_PERCENT / 100
        qty = risk_usd / plan["risk"]
        notional = qty * plan["entry"]
        return (f"Khối lượng gợi ý (rủi ro {RISK_PERCENT:g}% vốn = {risk_usd:,.1f} USDT): "
                f"{qty:.4f} BTC ≈ {notional:,.0f} USDT, đòn bẩy cần khoảng x{notional / ACCOUNT_USDT:.1f}")
    return (f"Khối lượng = (vốn × {RISK_PERCENT:g}%) ÷ {fmt(plan['risk'])} USDT "
            f"(đặt biến ACCOUNT_USDT để bot tự tính)")


def plan_text(plan, active):
    icon = "🟢" if plan["direction"] == "long" else "🔴"
    name = "LONG" if plan["direction"] == "long" else "SHORT"
    z = plan["zone"]
    lines = []
    if active:
        lines.append(f"{icon} <b>TÍN HIỆU {name}</b> - nến 30m vừa đóng bật khỏi vùng")
    elif plan["in_zone"]:
        lines.append(f"{icon} <b>Kế hoạch {name}</b> - giá đang ở vùng vào lệnh (chờ nến 30m xác nhận)")
    else:
        lines.append(f"{icon} <b>Kế hoạch {name}</b> - CHỜ giá về vùng")
    lines.append(f"Vùng vào: {fmt(z['low'])} – {fmt(z['high'])}")
    lines.append(f"Vào: <b>{fmt(plan['entry'])}</b>   SL: <b>{fmt(plan['sl'])}</b> "
                 f"(cách {plan['risk_pct']:.2f}% giá)")
    for i, t in enumerate(plan["targets"], 1):
        lines.append(f"TP{i}: {fmt(t['price'])}  (R:R {t['rr']:.1f})")
    lines.append(position_text(plan))
    return "\n".join(lines)


STATE_TEXT = {1: "🟢 Tăng", -1: "🔴 Giảm", 0: "⚪ Trung tính"}


def build_report(a, title):
    now_vn = datetime.now(timezone(timedelta(hours=7))).strftime("%d/%m %H:%M")
    lines = [f"📊 <b>{title}</b> - BTCUSDT {fmt(a['price'])}  ({now_vn} giờ VN)"]
    lines.append("Xu hướng: " + " | ".join(
        f"{label} {STATE_TEXT[a['trends'][label]['state']]}" for label in ("4H", "1H", "30M")))
    lines.append("RSI: " + " | ".join(
        f"{label} {a['rsi'][label]:.1f}" for label in ("4H", "1H", "30M") if a["rsi"][label] is not None))
    lines.append(f"ATR(1H): {fmt(a['atr1h'])}   Điểm đồng thuận xu hướng: {a['bias']:+d}/5")

    lines.append("")
    lines.append("<b>Kháng cự gần nhất:</b>")
    lines += [zone_line(z) for z in reversed(a["resistances"][:3])] or ["• (chưa có vùng đủ mạnh)"]
    lines.append("<b>Hỗ trợ gần nhất:</b>")
    lines += [zone_line(z) for z in a["supports"][:3]] or ["• (chưa có vùng đủ mạnh)"]

    lines.append("")
    plan = a["entry_plan"] or a["plan"]
    if a["entry_plan"]:
        lines.append(plan_text(a["entry_plan"], True))
    elif plan is None:
        lines.append("⏸ Chưa có kèo: xu hướng 3 khung chưa đủ đồng thuận - nên đứng ngoài.")
    elif not plan["valid"]:
        name = "LONG" if plan["direction"] == "long" else "SHORT"
        lines.append(f"⏸ Hướng {name} nhưng chưa đạt điều kiện: {plan['reason']}.")
    else:
        lines.append(plan_text(plan, False))

    lines.append("")
    lines.append("⚠️ Công cụ hỗ trợ, không đảm bảo lợi nhuận. Luôn đặt SL và chỉ rủi ro số vốn bạn chấp nhận mất.")
    return "\n".join(lines)


def send_telegram_message(text):
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        data={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
        timeout=15,
    )
    if r.status_code != 200:
        print(f"[Telegram] Lỗi gửi tin nhắn: {r.status_code} - {r.text}")


def main():
    data = {label: fetch_candles(interval) for label, interval, _ in TIMEFRAMES}
    a = analyze(data)
    print(f"Giá {a['price']:.1f} | điểm xu hướng {a['bias']:+d} | hướng: {a['direction']} | "
          f"tín hiệu vào lệnh: {a['entry_signal']} | 4h vừa đóng: {a['four_hour_just_closed']}")
    if a["plan"]:
        print("Kế hoạch:", {k: v for k, v in a["plan"].items() if k != "zone"})

    if a["entry_signal"]:
        send_telegram_message(build_report(a, "TÍN HIỆU VÀO LỆNH"))
    elif FORCE_REPORT:
        send_telegram_message(build_report(a, "BÁO CÁO (theo yêu cầu)"))
    elif a["four_hour_just_closed"]:
        send_telegram_message(build_report(a, "BÁO CÁO ĐỊNH KỲ 4H"))
    else:
        print("Không có gì cần báo ở lượt này.")


if __name__ == "__main__":
    main()
