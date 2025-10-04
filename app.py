import json
import time
import hmac
import hashlib
import threading
import queue
import requests
from typing import Optional, Dict, Any
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

# =======================
# Config via env or defaults (Render will set env vars)
# =======================
import os
BASE_URL = os.getenv("BASE_URL", "https://api.india.delta.exchange")  # or https://api.delta.exchange
DELTA_API_KEY = os.getenv("DELTA_API_KEY", "")
DELTA_API_SECRET_STR = os.getenv("DELTA_API_SECRET", "")
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN", "CHANGE_ME")

if not DELTA_API_SECRET_STR:
    raise RuntimeError("DELTA_API_SECRET not set")
DELTA_API_SECRET = DELTA_API_SECRET_STR.encode("utf-8")

POLL_INTERVAL_SEC = float(os.getenv("POLL_INTERVAL_SEC", "0.8"))

# =======================
# Delta signing (official)
# signature = method + timestamp + path + query_string + payload
# =======================
def ts_seconds_str() -> str:
    return str(int(time.time()))

def build_query_string(params: Dict[str, Any] | None) -> str:
    if not params:
        return ""
    parts = [f"{k}={v}" for k, v in params.items()]
    return "?" + "&".join(parts)

def compact_json(d: Dict[str, Any] | None) -> str:
    if not d:
        return ""
    return json.dumps(d, separators=(',', ':'), ensure_ascii=False)

def sign_message(secret_bytes: bytes, message: str) -> str:
    return hmac.new(secret_bytes, message.encode("utf-8"), hashlib.sha256).hexdigest()

def make_headers(method: str, path: str, query_string: str, body: str, timestamp: str) -> Dict[str, str]:
    msg = method.upper() + timestamp + path + query_string + body
    sig = sign_message(DELTA_API_SECRET, msg)
    return {
        "api-key": DELTA_API_KEY,
        "timestamp": timestamp,
        "signature": sig,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "delta-web-bot"
    }

def request_private(method: str, path: str, params: Dict[str, Any] | None, payload: Dict[str, Any] | None):
    qs = build_query_string(params or {})
    body = compact_json(payload if method.upper() == "POST" else None)
    ts = ts_seconds_str()
    headers = make_headers(method, path, qs, body, ts)
    url = BASE_URL + path
    r = requests.request(method, url, params=(params or {}), data=body, headers=headers, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"{r.status_code} {r.text} | signed={{'m':'{method}','ts':{ts},'path':'{path}','qs':'{qs}','body':{body}}}")
    return r.json()

# =======================
# Delta endpoints
# =======================
def get_product(symbol: str):
    url = BASE_URL + "/v2/products"
    r = requests.get(url, headers={"Accept": "application/json"}, timeout=20)
    r.raise_for_status()
    for p in r.json().get("result", []):
        if p.get("symbol", "").upper() == symbol.upper():
            return p
    return None

def place_market(product_id: int, side: str, size: int):
    payload = {"product_id": product_id, "side": side.lower(), "size": size,
               "order_type": "market_order", "time_in_force": "ioc"}
    return request_private("POST", "/v2/orders", None, payload)

def place_limit(product_id: int, side: str, size: int, limit_price: float):
    payload = {"product_id": product_id, "side": side.lower(), "size": size,
               "order_type": "limit_order", "time_in_force": "gtc", "limit_price": str(limit_price)}
    return request_private("POST", "/v2/orders", None, payload)

def place_reduce_only_limit(product_id: int, side: str, size: int, price: float):
    payload = {"product_id": product_id, "side": side.lower(), "size": size,
               "order_type": "limit_order", "time_in_force": "gtc",
               "limit_price": str(price), "reduce_only": True}
    return request_private("POST", "/v2/orders", None, payload)

def get_order(order_id: str | int):
    return request_private("GET", f"/v2/orders/{order_id}", None, None)

def get_position(product_id: int):
    res = request_private("GET", "/v2/positions/margined", None, None)
    for pos in res.get("result", []):
        if pos.get("product_id") == product_id and float(pos.get("size", 0)) != 0:
            return pos
    return None

def get_live_size(product_id: int) -> int:
    res = request_private("GET", "/v2/positions/margined", None, None)
    for pos in res.get("result", []):
        if pos.get("product_id") == product_id:
            return int(abs(float(pos.get("size", 0))))
    return 0

# =======================
# Trading logic
# =======================
def snap(price: float, tick: float, decimals: int) -> float:
    steps = round(price / tick)
    return round(steps * tick, decimals)

def execute_trade(symbol: str, direction: str, entry: float, points: float, lots: int) -> str:
    product = get_product(symbol)
    if not product:
        return f"Product not found: {symbol}"
    product_id = product["id"]
    tick = float(product.get("tick_size", 0.01))
    decimals = int(product.get("price_decimals", 2))
    side = "BUY" if direction.lower() == "long" else "SELL"

    # Entry
    try:
        if entry <= 0:
            resp = place_market(product_id, side, lots)
        else:
            resp = place_limit(product_id, side, lots, entry)
        entry_id = resp.get("result", {}).get("id")
    except Exception as e:
        return f"Entry failed: {e}"

    # Wait fill
    fill_price = None
    last_check = 0
    while True:
        now = time.time()
        if now - last_check < POLL_INTERVAL_SEC:
            time.sleep(0.1); continue
        last_check = now
        try:
            od = get_order(entry_id)
            st = od.get("result", {}).get("state") or od.get("result", {}).get("status")
            if st in ("filled", "open_filled", "closed"):
                pos = get_position(product_id)
                if pos:
                    fill_price = float(pos.get("entry_price"))
                    break
        except Exception as e:
            return f"Order check error: {e}"
    if fill_price is None:
        return "Unable to read fill price"

    # Reverse reduce-only limit TP
    if side == "BUY":
        tp_price = snap(fill_price + points, tick, decimals); exit_side = "SELL"
    else:
        tp_price = snap(fill_price - points, tick, decimals); exit_side = "BUY"
    try:
        live_size = get_live_size(product_id)
    except Exception:
        live_size = 0
    size_to_close = live_size if live_size > 0 else lots

    try:
        ro = place_reduce_only_limit(product_id, exit_side, size_to_close, tp_price)
        rid = ro.get("result", {}).get("id")
        return f"OK | entry_id={entry_id} fill={fill_price} tp_limit_id={rid} tp={tp_price}"
    except Exception as e:
        return f"Reverse TP placement failed: {e}"

# =======================
# FastAPI + background queue
# =======================
class SignalIn(BaseModel):
    symbol: str = Field(..., description="e.g. SOLUSD")
    direction: str = Field(..., pattern="^(long|short|LONG|SHORT)$")
    entry: float = 0.0
    points: float = Field(..., gt=0)
    lots: int = Field(..., gt=0)
    token: str = Field(..., description="shared secret")

app = FastAPI(title="Delta Web Bot")

jobs_q: "queue.Queue[tuple[str, SignalIn]]" = queue.Queue()
results: Dict[str, str] = {}
lock = threading.Lock()

def worker_loop():
    while True:
        job_id, sig = jobs_q.get()
        try:
            res = execute_trade(sig.symbol, sig.direction, sig.entry, sig.points, sig.lots)
            with lock:
                results[job_id] = res
        except Exception as e:
            with lock:
                results[job_id] = f"ERROR: {e}"
        finally:
            jobs_q.task_done()

threading.Thread(target=worker_loop, daemon=True).start()

@app.get("/health")
def health():
    return {"ok": True}

@app.post("/webhook")
def webhook(sig: SignalIn):
    if sig.token != WEBHOOK_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    job_id = f"job-{int(time.time()*1000)}"
    jobs_q.put((job_id, sig))
    return {"accepted": True, "job_id": job_id}

@app.get("/jobs/{job_id}")
def job_status(job_id: str):
    with lock:
        res = results.get(job_id)
    return {"job_id": job_id, "result": res}
