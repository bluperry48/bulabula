import os
import time
import requests

BINANCE_SPOT_BASE = "https://data-api.binance.vision"
BINANCE_FUTURES_BASE = "https://fapi.binance.com"

# Đọc từ GitHub Secrets (biến môi trường)
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

QUOTE_ASSET = "USDT"
REQUEST_DELAY = 0.25

# --- Các cặp EMA cần báo khi cắt nhau: (EMA nhanh, EMA chậm) ---
# Muốn tắt cặp nào thì xóa hoặc comment dòng đó.
EMA_PAIRS = [(50, 200), (9, 21)]

# Khung thời gian cần báo: tên khung -> độ dài nến (giây)
TIMEFRAMES = {"1h": 3600, "4h": 14400}

# Số nến tải về mỗi lần. EMA200 cần nhiều nến để hội tụ, khớp với TradingView.
# 1000 là tối đa của Spot; Futures cho phép tới 1500 nhưng 1000 là đủ.
HISTORY_LIMIT = 1000

# Chỉ báo nếu nến vừa đóng cách thời điểm bắt đầu quét không quá số phút này (tránh báo lặp ở lượt sau).
# Nên khoảng bằng chu kỳ chạy của lịch (cron). Ví dụ cron 30 phút => 25.
FRESH_WINDOW_MINUTES = 25

# --- Luật lọc: LOẠI mọi cặp có chữ B ngay trước USDT (bStocks như NVDABUSDT...) ---
# Coin thật có tên kết thúc bằng B thì ghi vào KEEP_SYMBOLS (hiện giữ BNBUSDT).
EXCLUDE_B_SUFFIX = "B" + QUOTE_ASSET
KEEP_SYMBOLS = {"BNBUSDT"}


def is_excluded_symbol(symbol: str) -> bool:
    return symbol.endswith(EXCLUDE_B_SUFFIX) and symbol not in KEEP_SYMBOLS


def send_telegram_message(text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}
    try:
        r = requests.post(url, data=payload, timeout=10)
        if r.status_code != 200:
            print(f"[Telegram] Lỗi gửi tin nhắn: {r.status_code} - {r.text}")
    except Exception as e:
        print(f"[Telegram] Exception: {e}")


def get_all_spot_usdt_symbols():
    """Cặp Spot USDT đang giao dịch, tự cập nhật mỗi lần chạy, đã loại cặp có chữ B trước USDT."""
    url = f"{BINANCE_SPOT_BASE}/api/v3/exchangeInfo"
    r = requests.get(url, timeout=15)
    r.raise_for_status()
    data = r.json()

    all_symbols = [
        s["symbol"] for s in data["symbols"]
        if s["quoteAsset"] == QUOTE_ASSET
        and s["status"] == "TRADING"
        and s.get("isSpotTradingAllowed", True)
    ]
    excluded = sorted(s for s in all_symbols if is_excluded_symbol(s))
    symbols = [s for s in all_symbols if not is_excluded_symbol(s)]

    print(f"[Lọc] Loại {len(excluded)} cặp có chữ B trước {QUOTE_ASSET}: {excluded}")
    return sorted(symbols)


def get_all_futures_usdt_symbols():
    """Cặp Futures USDT-M perpetual. Trả về [] nếu bị chặn/lỗi."""
    url = f"{BINANCE_FUTURES_BASE}/fapi/v1/exchangeInfo"
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
        symbols = []
        for s in data["symbols"]:
            if (
                s["quoteAsset"] == QUOTE_ASSET
                and s["status"] == "TRADING"
                and s["contractType"] == "PERPETUAL"
                and not is_excluded_symbol(s["symbol"])
            ):
                symbols.append(s["symbol"])
        return sorted(symbols)
    except Exception as e:
        print(f"[Futures] Không lấy được danh sách Futures: {e}")
        return []


def get_klines(base_url: str, path: str, symbol: str, interval: str, limit: int):
    url = f"{base_url}{path}"
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    return r.json()


def ema_series(values, period: int):
    """
    EMA giống ta.ema của TradingView: khởi tạo bằng SMA của `period` giá đầu,
    sau đó alpha = 2 / (period + 1). Trả về list cùng độ dài, phần đầu là None.
    """
    n = len(values)
    out = [None] * n
    if n < period:
        return out
    alpha = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    out[period - 1] = ema
    for i in range(period, n):
        ema = values[i] * alpha + ema * (1 - alpha)
        out[i] = ema
    return out


def detect_ema_cross(closes, fast_period: int, slow_period: int):
    """
    So EMA nhanh và EMA chậm của 2 nến đã đóng gần nhất.
    Trả về "up" nếu EMA nhanh vừa cắt LÊN trên EMA chậm, "down" nếu vừa cắt XUỐNG dưới, None nếu không cắt.
    """
    if len(closes) < slow_period + 1:
        return None  # coin mới list, chưa đủ nến cho EMA chậm
    fast = ema_series(closes, fast_period)
    slow = ema_series(closes, slow_period)
    f_prev, f_curr = fast[-2], fast[-1]
    s_prev, s_curr = slow[-2], slow[-1]
    if None in (f_prev, f_curr, s_prev, s_curr):
        return None
    if f_prev <= s_prev and f_curr > s_curr:
        return "up"
    if f_prev >= s_prev and f_curr < s_curr:
        return "down"
    return None


def closed_closes_with_age(klines, run_start: float):
    """
    Chỉ lấy các nến ĐÃ ĐÓNG tính tới thời điểm bắt đầu quét.
    Trả về (list giá đóng cửa, số phút kể từ lúc nến đóng gần nhất đóng cửa).
    """
    run_start_ms = run_start * 1000
    closed = [k for k in klines if k[6] < run_start_ms]  # k[6] = thời điểm đóng nến (ms)
    if not closed:
        return [], None
    age_minutes = (run_start_ms - closed[-1][6]) / 60000
    return [float(k[4]) for k in closed], age_minutes


def minutes_since_candle_close(interval_sec: int, run_start: float) -> float:
    """Nến 1h/4h của Binance căn theo UTC, nên mốc đóng nến gần nhất tính được bằng phép chia dư."""
    return (run_start % interval_sec) / 60


def scan_market(market_label, base_url, klines_path, symbols, active_tfs, run_start):
    """Quét 1 danh sách symbol của 1 thị trường, trả về số cảnh báo đã gửi."""
    alerts_sent = 0
    for symbol in symbols:
        signals = []  # (khung, EMA nhanh, EMA chậm, hướng, giá đóng cửa)

        for tf in active_tfs:
            try:
                klines = get_klines(base_url, klines_path, symbol, tf, limit=HISTORY_LIMIT)
                closes, age = closed_closes_with_age(klines, run_start)
                if age is not None and age <= FRESH_WINDOW_MINUTES:
                    for fast_p, slow_p in EMA_PAIRS:
                        direction = detect_ema_cross(closes, fast_p, slow_p)
                        if direction:
                            signals.append((tf, fast_p, slow_p, direction, closes[-1]))
                            print(f"  -> [{market_label}] {symbol} EMA{fast_p}/{slow_p} ({tf}) cắt {direction}")
            except Exception as e:
                print(f"Lỗi khi xử lý [{market_label}] {symbol} khung {tf}: {e}")
            time.sleep(REQUEST_DELAY)

        if signals:
            parts = []
            emojis = []
            for tf, fast_p, slow_p, direction, price in signals:
                word = "cắt lên" if direction == "up" else "cắt xuống"
                parts.append(f"EMA{fast_p} {word} EMA{slow_p} ({tf.upper()}), giá {price:.8g}")
                emojis.append("🟢" if direction == "up" else "🔴")

            unique_emojis = []
            for e in emojis:
                if e not in unique_emojis:
                    unique_emojis.append(e)

            msg = f"{''.join(unique_emojis)} <b>{symbol}</b> [{market_label}] - " + "; ".join(parts)
            send_telegram_message(msg)
            alerts_sent += 1

    return alerts_sent


def main():
    run_start = time.time()
    print("Bắt đầu quét (1 lần)...")

    # Chỉ quét khung nào vừa có nến đóng trong cửa sổ cho phép => tiết kiệm rất nhiều request
    active_tfs = [
        tf for tf, sec in TIMEFRAMES.items()
        if minutes_since_candle_close(sec, run_start) <= FRESH_WINDOW_MINUTES
    ]
    if not active_tfs:
        print("Chưa có nến 1h/4h nào vừa đóng trong cửa sổ cho phép, bỏ qua lượt này.")
        return
    print(f"Khung cần quét: {active_tfs}")

    total_alerts = 0

    # --- Futures (USDT-M) - quét trước để biết coin nào đã có ở đây ---
    futures_symbols = get_all_futures_usdt_symbols()
    futures_set = set(futures_symbols)

    if futures_symbols:
        print(f"[Futures] Tổng số cặp USDT-M: {len(futures_symbols)}")
        total_alerts += scan_market(
            "FUTURES", BINANCE_FUTURES_BASE, "/fapi/v1/klines", futures_symbols, active_tfs, run_start
        )
    else:
        print("[Futures] Bỏ qua (không lấy được dữ liệu, có thể bị chặn IP).")

    # --- Spot - bỏ qua các cặp đã có bên Futures (ưu tiên Futures, tránh trùng) ---
    spot_symbols_all = get_all_spot_usdt_symbols()
    spot_symbols = [s for s in spot_symbols_all if s not in futures_set]
    skipped = len(spot_symbols_all) - len(spot_symbols)
    print(
        f"[Spot] Tổng số cặp USDT: {len(spot_symbols_all)} "
        f"(bỏ qua {skipped} cặp trùng với Futures, còn quét {len(spot_symbols)})"
    )
    total_alerts += scan_market(
        "SPOT", BINANCE_SPOT_BASE, "/api/v3/klines", spot_symbols, active_tfs, run_start
    )

    print(f"Xong. Đã gửi tổng cộng {total_alerts} cảnh báo.")


if __name__ == "__main__":
    main()
