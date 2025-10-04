# Delta Web Bot (TradingView Webhook)

FastAPI service that receives TradingView webhooks, places an entry on Delta Exchange (India/Global),
waits for fill, and posts a reverse reduce-only limit order at the take-profit price.

## Deploy on Render
1) Fork this repo. Set secrets in Render:
   - BASE_URL=https://api.india.delta.exchange (or https://api.delta.exchange)
   - DELTA_API_KEY=...
   - DELTA_API_SECRET=...
   - WEBHOOK_TOKEN=CHANGE_ME
2) Build: pip install -r requirements.txt
3) Start: uvicorn app:app --host 0.0.0.0 --port $PORT

## TradingView Alert JSON
{
  "symbol": "SOLUSD",
  "direction": "short",
  "entry": 0,
  "points": 0.20,
  "lots": 1,
  "token": "CHANGE_ME"
}

## Endpoints
- GET /health
- POST /webhook -> returns {"job_id": "..."}
- GET /jobs/{job_id} -> execution result

## Notes
- The service uses official Delta HMAC signature: method + timestamp + path + query_string + payload.
- Reverse reduce-only TP is GTC and visible in Open Orders immediately after fill.
