"""
EMA Cross Alert Bot cho Binance -> Telegram (bản chạy trên GitHub Actions)
--------------------------------------------------------------------
Quét TẤT CẢ cặp USDT 1 LẦN rồi thoát (GitHub Actions sẽ tự chạy lại theo lịch).
Báo khi EMA34 cắt EMA89 ở khung 1h và 4h (tính trên nến ĐÃ ĐÓNG).
Token/Chat ID được đọc từ biến môi trường (GitHub Secrets), KHÔNG lưu
trực tiếp trong code để tránh lộ thông tin khi đẩy code lên GitHub công khai.
"""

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

# Các khung thời gian cần kiểm tra: (nhãn hiển thị, khung của Binance)
TIMEFRAMES = [("1H", "1h"), ("4H", "4h")]

# EMA69 cắt EMA420
EMA_FAST = 69
EMA_SLOW = 420

# Số nến tải về mỗi lần (đủ để EMA89 tính ổn định)
HISTORY_LIMIT = 300

# Chỉ báo nếu nến vừa đóng cách hiện tại không quá số phút này, để các lượt quét sau không báo lặp.
# Nên lớn hơn thời gian của 1 lượt quét, và nhỏ hơn khoảng cách giữa 2 lần cron chạy liên tiếp.
FRESH_WINDOW_MINUTES = 25

# --- Luật lọc: LOẠI mọi cặp có chữ B ngay trước USDT (bStocks như NVDABUSDT, SOXLBUSDT, STXBUSDT...) ---
# Vì luật này cũng trúng cả coin thật có tên kết thúc bằng B, những coin đó cần giữ lại
# thì ghi vào KEEP_SYMBOLS (hiện giữ BNBUSDT).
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
    """
    Lấy danh sách cặp Spot USDT đang giao dịch, TỰ CẬP NHẬT mỗi lần chạy:
    cặp mới list sẽ được quét, cặp bị hủy niêm yết (không còn TRADING) tự biến mất.
    Đồng thời loại các cặp có chữ B trước USDT.
    """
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
    """Lấy danh sách cặp Futures USDT-M. Trả về [] nếu bị chặn/lỗi."""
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


def get_klines(base_url: str, path: str, symbol: str, interval: str, limit: int = 100):
    url = f"{base_url}{path}"
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    return r.json()


def closed_closes_with_age(klines):
    """
    Bỏ cây nến đang chạy dở (chưa đóng). Trả về (list giá đóng cửa các nến ĐÃ ĐÓNG,
    số phút kể từ lúc nến đóng gần nhất đóng cửa).
    """
    now_ms = time.time() * 1000
    closed = [k for k in klines if k[6] < now_ms]  # k[6] = thời điểm đóng nến (ms)
    if not closed:
        return [], None
    age_minutes = (now_ms - closed[-1][6]) / 60000
    return [float(k[4]) for k in closed], age_minutes


def calculate_ema_series(values, period: int):
    """Trả về list EMA, ema[0] tương ứng values[period-1] (điểm đầu tiên đủ dữ liệu)."""
    if len(values) < period:
        return []
    ema = [sum(values[:period]) / period]  # SMA làm giá trị khởi tạo
    multiplier = 2 / (period + 1)
    for price in values[period:]:
        ema.append((price - ema[-1]) * multiplier + ema[-1])
    return ema


def detect_ema_cross(closes, fast=EMA_FAST, slow=EMA_SLOW):
    """
    So EMA nhanh và EMA chậm ở 2 nến đã đóng gần nhất.
    Trả về "up" nếu EMA nhanh vừa cắt LÊN trên EMA chậm, "down" nếu vừa cắt XUỐNG, None nếu không có.
    """
    ema_fast = calculate_ema_series(closes, fast)
    ema_slow = calculate_ema_series(closes, slow)
    if not ema_fast or not ema_slow:
        return None

    offset = slow - fast  # ema_fast bắt đầu sớm hơn ema_slow "offset" nến
    diff = []
    for j in range(len(ema_slow)):
        if j + offset >= len(ema_fast):
            break
        diff.append(ema_fast[j + offset] - ema_slow[j])
    if len(diff) < 2:
        return None

    prev, curr = diff[-2], diff[-1]
    if prev < 0 <= curr:
        return "up"
    if prev >= 0 > curr:
        return "down"
    return None


def scan_market(market_label, base_url, klines_path, symbols):
    """Quét 1 danh sách symbol của 1 thị trường (Spot hoặc Futures), trả về số cảnh báo đã gửi."""
    alerts_sent = 0
    for symbol in symbols:
        crosses = []  # danh sách (nhãn khung, "up"/"down") của các khung vừa có EMA cắt nhau

        for label, interval in TIMEFRAMES:
            try:
                klines = get_klines(base_url, klines_path, symbol, interval, limit=HISTORY_LIMIT)
                closed_closes, age_minutes = closed_closes_with_age(klines)

                # Chỉ xét khi nến vừa đóng cách đây không lâu (tránh báo lặp)
                if age_minutes is not None and age_minutes <= FRESH_WINDOW_MINUTES:
                    direction = detect_ema_cross(closed_closes)
                    if direction:
                        crosses.append((label, direction))
                        print(f"  -> [{market_label}] {symbol} EMA{EMA_FAST}/{EMA_SLOW}({label}) cắt {direction}")

            except Exception as e:
                print(f"Lỗi khi xử lý [{market_label}] {symbol} khung {label}: {e}")

            time.sleep(REQUEST_DELAY)

        if crosses:
            parts = []
            emojis = []
            for label, direction in crosses:
                word = "cắt lên" if direction == "up" else "cắt xuống"
                parts.append(f"[{label}] EMA{EMA_FAST} {word} EMA{EMA_SLOW}")
                emoji = "🟢" if direction == "up" else "🔴"
                if emoji not in emojis:
                    emojis.append(emoji)

            msg = f"{''.join(emojis)} <b>{symbol}</b> [{market_label}] - " + "; ".join(parts)
            send_telegram_message(msg)
            alerts_sent += 1

    return alerts_sent


def main():
    print("Bắt đầu quét (1 lần)...")
    total_alerts = 0

    # --- Futures (USDT-M) - quét trước để biết coin nào đã có ở đây ---
    futures_symbols = get_all_futures_usdt_symbols()
    futures_set = set(futures_symbols)

    if futures_symbols:
        print(f"[Futures] Tổng số cặp USDT-M: {len(futures_symbols)}")
        total_alerts += scan_market(
            "FUTURES", BINANCE_FUTURES_BASE, "/fapi/v1/klines", futures_symbols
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
    total_alerts += scan_market("SPOT", BINANCE_SPOT_BASE, "/api/v3/klines", spot_symbols)

    print(f"Xong. Đã gửi tổng cộng {total_alerts} cảnh báo.")


if __name__ == "__main__":
    main()
