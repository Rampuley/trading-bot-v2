"""Klien REST Binance USDT-M Futures (dipakai untuk TESTNET).

Keamanan:
- Verifikasi TLS selalu AKTIF (tidak ada verify=False).
- API key hanya dikirim lewat header, tidak pernah ditulis ke log.
- Signature tidak ikut dicatat.
"""
import hashlib
import hmac
import logging
import time
from urllib.parse import urlencode

import requests

log = logging.getLogger("binance")


class BinanceError(Exception):
    def __init__(self, status, code, message):
        super().__init__(f"HTTP {status} code {code}: {message}")
        self.status = status
        self.code = code


class BinanceFutures:
    def __init__(self, base_url, api_key, api_secret):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.session = requests.Session()
        self.session.headers["X-MBX-APIKEY"] = api_key
        self.time_offset_ms = 0

    # ----------------------------------------------------------------- dasar
    def sync_time(self):
        server = self.request("GET", "/fapi/v1/time")["serverTime"]
        self.time_offset_ms = server - int(time.time() * 1000)

    def request(self, method, path, params=None, signed=False, tries=3):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        for attempt in range(1, tries + 1):
            query = dict(params)
            if signed:
                query["timestamp"] = int(time.time() * 1000) + self.time_offset_ms
                query["recvWindow"] = 10000
                text = urlencode(query)
                signature = hmac.new(self.api_secret.encode(), text.encode(), hashlib.sha256).hexdigest()
                text += f"&signature={signature}"
            else:
                text = urlencode(query)
            url = f"{self.base_url}{path}?{text}"
            try:
                r = self.session.request(method, url, timeout=15)
            except requests.RequestException as e:
                log.warning("%s %s gagal (percobaan %d): %s", method, path, attempt, type(e).__name__)
                time.sleep(2 * attempt)
                continue

            if r.status_code == 200:
                log.info("%s %s %s -> OK", method, path, params)
                return r.json()
            try:
                body = r.json()
            except ValueError:
                body = {"code": None, "msg": r.text[:200]}
            log.warning("%s %s %s -> HTTP %s %s", method, path, params, r.status_code, body)
            if signed and body.get("code") == -1021 and attempt < tries:
                self.sync_time()
                continue
            if r.status_code in (429, 418, 500, 502, 503, 504) and attempt < tries:
                time.sleep(3 * attempt)
                continue
            raise BinanceError(r.status_code, body.get("code"), body.get("msg"))
        raise BinanceError(None, None, f"{method} {path} gagal setelah {tries} percobaan")

    # ------------------------------------------------------------ data pasar
    def exchange_info(self):
        return self.request("GET", "/fapi/v1/exchangeInfo")

    def klines(self, symbol, interval, limit=500):
        return self.request("GET", "/fapi/v1/klines",
                            {"symbol": symbol, "interval": interval, "limit": limit})

    # ---------------------------------------------------------------- akun
    def usdt_balance(self):
        """Saldo wallet USDT (dipakai sebagai equity untuk sizing)."""
        for item in self.request("GET", "/fapi/v2/balance", signed=True):
            if item["asset"] == "USDT":
                return float(item["balance"])
        return 0.0

    def position_amount(self, symbol):
        """Jumlah posisi: > 0 long, < 0 short, 0 tidak ada."""
        data = self.request("GET", "/fapi/v2/positionRisk", {"symbol": symbol}, signed=True)
        return sum(float(p["positionAmt"]) for p in data)

    def user_trades(self, symbol, start_ms):
        return self.request("GET", "/fapi/v1/userTrades",
                            {"symbol": symbol, "startTime": start_ms, "limit": 1000}, signed=True)

    # ------------------------------------------------------------- pengaturan
    def set_isolated(self, symbol):
        try:
            self.request("POST", "/fapi/v1/marginType",
                         {"symbol": symbol, "marginType": "ISOLATED"}, signed=True)
        except BinanceError as e:
            if e.code not in (-4046, -4168):  # -4046 = sudah isolated
                raise

    def set_leverage(self, symbol, leverage):
        self.request("POST", "/fapi/v1/leverage",
                     {"symbol": symbol, "leverage": int(leverage)}, signed=True)

    # ----------------------------------------------------------------- order
    def market_order(self, symbol, side, qty, reduce_only=False):
        return self.request("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": side, "type": "MARKET", "quantity": qty,
            "reduceOnly": "true" if reduce_only else None, "newOrderRespType": "RESULT",
        }, signed=True)

    def conditional_order(self, symbol, side, order_type, trigger_price,
                          qty=None, close_position=False):
        """STOP_MARKET / TAKE_PROFIT_MARKET di server Binance (Algo Order API)."""
        return self.request("POST", "/fapi/v1/algoOrder", {
            "algoType": "CONDITIONAL", "symbol": symbol, "side": side, "type": order_type,
            "triggerPrice": trigger_price, "workingType": "MARK_PRICE",
            "quantity": None if close_position else qty,
            "reduceOnly": None if close_position else "true",
            "closePosition": "true" if close_position else None,
        }, signed=True)

    def open_conditional_orders(self, symbol):
        data = self.request("GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol}, signed=True)
        return data.get("orders", data) if isinstance(data, dict) else data

    def cancel_conditional(self, symbol, algo_id):
        try:
            self.request("DELETE", "/fapi/v1/algoOrder",
                         {"symbol": symbol, "algoId": algo_id}, signed=True)
        except BinanceError as e:
            log.warning("cancel algo %s (%s) gagal: %s", symbol, algo_id, e)

    def cancel_all_conditional(self, symbol):
        for order in self.open_conditional_orders(symbol):
            self.cancel_conditional(symbol, order["algoId"])
