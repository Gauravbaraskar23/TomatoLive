# Tomato Live — order dispatch & live tracking backend

Python 3.13 · Django 5.2 · DRF · PostgreSQL · Redis · Celery · SSE. One codebase, three processes
(`web`, `worker`, plus Postgres and Redis).

```
 customer / restaurant / rider apps
          │ HTTPS (JSON, JWT)                          ┌──────────────┐
          ▼                                            │  PostgreSQL  │  orders, offers, riders' load,
 ┌──────────────────┐   enqueue (Celery/Redis)         │ (source of   │  idempotency keys, webhook events
 │ web  (uvicorn)   │ ───────────────────────────────► │   truth)     │
 │  Order API       │                                  └──────▲───────┘
 │  Rider ping API  │ ──► Redis GEO + ZSET (locations)        │ row locks, CAS updates
 │  SSE gateway ◄───┼─── Redis pub/sub  ◄──────────────┐      │
 └──────────────────┘                                  │ ┌────┴─────────────────────┐
                                                       └─┤ worker (Celery + beat)   │
                                                         │  dispatch_order          │
                                                         │  expire_offer (30 s)     │
                                                         │  sweep (every 3 s)       │
                                                         └──────────────────────────┘
```

| Module | Job |
|---|---|
| `accounts` | users + roles (customer/restaurant/rider/admin), JWT login, `RiderProfile` (capacity/load) |
| `orders` | order model, **state machine**, idempotent create, status API |
| `locations` | rider pings → Redis GEO, nearest query, offline detection |
| `dispatch` | offers, race-safe assignment, accept/decline/expire, Celery tasks, sweeper |
| `payments` | signed webhook, idempotent processing, mock provider |
| `tracking` | ETA model, Redis pub/sub fan-out, **SSE** endpoint |
| `support` | AI support assistant (tool calls over real data) |
| `ops` | delay classifier, admin metrics + surge state |
| `evalhooks` | `POST /api/eval/actors` (only when `EVAL_ENABLED=1`) |
| `common` | error format, JWT, Redis client, rate limiter |

## Run it

```bash
docker compose up --build          # web on :8000, worker, Postgres, Redis
# docs:   http://localhost:8000/docs      schema: /api/schema      health: /health
python scripts/simulate.py --base-url http://localhost:8000 --riders 100 --orders 300 --duration 120
```
Without Docker: start Postgres + Redis, `pip install -r requirements.txt`, set env from `.env.example`,
`python manage.py migrate`, then `uvicorn tomatolive.asgi:application` and
`celery -A tomatolive worker -B --pool=threads --concurrency=16`. (`scripts/dev_stack.sh` does this for a dev box.)
Tests: `pytest` (needs Postgres and Redis; uses Redis db 15).

Environment: `DATABASE_URL`, `REDIS_URL`, `SECRET_KEY`, `PAYMENT_WEBHOOK_SECRET` (**set to `whsec_aiopen_r2_test`**
for the graders), `EVAL_ENABLED=1`, `ADMIN_EMAIL`/`ADMIN_PASSWORD`, optional `ANTHROPIC_API_KEY`. Tunables:
`OFFER_TTL_SECONDS` (30), `RIDER_OFFLINE_AFTER_SECONDS` (60), `DISPATCH_RADIUS_KM` (5), `DB_POOL_MAX` (20), rate limits `RL_*`.

## API contract

All errors: `{"error": {"code", "message", "details", "request_id"}}` — 401 unauthenticated, 403 wrong role, 404, 409 state conflicts, 422 validation, 429 rate limit.

| Endpoint | Who | Notes |
|---|---|---|
| `POST /api/auth/register`, `/login`, `GET /api/auth/me` | any | admin is created from env, not self-registered |
| `POST /api/orders` | customer | header **`Idempotency-Key`** required. Body: `restaurant_id`, `items[{name,quantity,price}]` (or `total`), optional `delivery{lat,lng,address}` (defaults to profile location). Returns order with `id`, `status`, `total` |
| `GET /api/orders/:id` | owner/rider/admin | timeline + live `tracking` (rider location, ETA) |
| `POST /api/orders/:id/status` `{"status": "..."}` | role-dependent | restaurant: ACCEPTED/READY/CANCELLED · rider: PICKED_UP/DELIVERED · customer: CANCELLED |
| `POST /api/riders/:id/location` `{lat,lng}` | that rider | every ~5 s; 0 DB queries |
| `GET /api/riders/:id/offers` | that rider | `{"offers":[{"offer_id","order_id",...}]}` |
| `POST /api/riders/:id/offers/:offerId/accept` (also `/reject`) | that rider | 409 `OFFER_EXPIRED` if late |
| `GET /api/orders/:id/track` | owner/admin | **SSE**, see below |
| `POST /api/payments/webhook` | provider | `X-Signature: t=..,v1=..` |
| `POST /api/payments/mock/charge/:orderId` | customer | mock provider: signs + delivers a webhook for you |
| `POST /api/support/ask` `{question, order_id?}` | any | AI support |
| `GET /api/admin/metrics`, `/api/admin/ops/delays` | admin | surge state, delay report |
| `POST /api/eval/actors` | none (flag) | test hook, exactly as in the brief |

### Realtime tracking (SSE)
`GET /api/orders/{id}/track` — `Authorization: Bearer <jwt>` or `?token=<jwt>` (EventSource can't set headers).
First event `snapshot`, then `status`, `assignment`, `location` (`{location:{lat,lng,ts}, eta_seconds, eta_at}` on every rider ping ≈ 5 s),
`rider_offline`, `payment`. Stream closes after DELIVERED/CANCELLED. `curl -N "http://localhost:8000/api/orders/$ID/track?token=$TOKEN"`

## Order life-cycle
`PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`, cancel allowed before pickup (customer: PLACED/ACCEPTED; restaurant & admin: PLACED/ACCEPTED/READY).
The restaurant **cannot accept until payment succeeded** (`409 PAYMENT_REQUIRED`). Wrong role → 403, illegal move → 409 `ILLEGAL_TRANSITION`.

---
## Walkthrough answers

### 1. How do we prevent double assignment?
Three independent layers, all in `dispatch/services.py`:
1. **Row lock** – any change to an order's assignment starts with `SELECT … FOR UPDATE` on the order row, so two dispatchers / an accept / a cancel on the same order run one after another. (Lock order is always order → offer → rider, so no deadlocks.)
2. **Database constraint** – partial unique index `uniq_live_offer_per_order` on `Offer(order) WHERE status IN (PENDING, ACCEPTED)`. Postgres itself refuses a second live offer, even if the code had a bug.
3. **Compare-and-set** – accepting does `UPDATE orders SET rider=? WHERE id=? AND status='READY' AND rider IS NULL`; exactly one caller can flip `NULL → rider`.

Capacity: a rider *slot* is reserved when an offer is created (`UPDATE rider SET load=load+1 WHERE load < capacity`) and released when the offer ends (accepted→delivered, expired, declined, cancelled). So `rider.load == number of live offers` and can never exceed `capacity` (also a `CHECK` constraint). The Redis lock in `dispatch_order` is only an efficiency shortcut — correctness never depends on it.
Proof: `tests/test_dispatch.py` fires 16–20 parallel threads at one order, 30 orders at 5 riders, accept-vs-cancel races, and re-checks the invariants against Postgres after each.

### 2. What if a rider accepts after the timeout?
The timer (Celery `expire_offer` after 30 s) is not trusted. `accept_offer` compares `expires_at` with the server clock **under the order lock**. If late, the accept itself expires the offer (slot released, next rider dispatched immediately) and returns `409 OFFER_EXPIRED`. If the timer wins the race instead, the accept sees status `EXPIRED` and gets the same 409. Both paths are CAS-guarded, so exactly one of "accepted" / "expired" happens. A sweeper (every 3 s) also expires offers whose timer message was lost.

### 3. How do location writes scale?
A ping is JWT-verified (no DB), then 2 pipelined Redis round trips: `GEOADD` + `ZADD` (last-seen) + `HSET` (latest point and smoothed speed). **Zero Postgres queries** (there is a test asserting 0 queries). 10 000 riders × 1 ping/5 s = 2 000 writes/s — trivial for one Redis. Nearest-rider search is `GEOSEARCH … ASC COUNT 60`. Offline detection: a Lua script atomically removes riders from the GEO set whose last ping is > 60 s old (every 3 s), and queries also re-check freshness, so a silent rider is never offered an order. Growth path: shard GEO sets by city/geohash cell, batch pings per rider-app, Redis Cluster; history can be streamed to a time-series store if needed.

## Other design notes
* **Idempotent create** – `UNIQUE(user, key)`; concurrent identical requests: one INSERT wins, the others return its order. Same key + different body → 409 `IDEMPOTENCY_KEY_REUSED`.
* **Webhook** – HMAC-SHA256 over the *raw bytes*, constant-time compare, ±5 min timestamp tolerance (stale → 401, i.e. a captured request can't be replayed later), event id is a primary key (duplicate → `200 {"status":"duplicate"}`, applied once). Amount must match the order total. Paid-after-cancel → `REFUND_REQUIRED`.
* **ETA** – rider→restaurant (or remaining cook time) + handover + restaurant→customer, road-factor 1.35, rider's smoothed speed from pings (clamped 9–43 km/h).
* **AI support** – tools `get_order_status`, `get_live_tracking`, `analyze_delay` are the only source of facts. With `ANTHROPIC_API_KEY` Claude runs a tool-use loop; otherwise (or on failure, or if the text contradicts the data) a deterministic rule engine calls the same tools. Every response lists its `tool_calls`. Delay reasons (`KITCHEN_DELAY`, `NO_RIDER_AVAILABLE`, `RIDER_SLOW_TO_PICKUP`, `TRANSIT_DELAY`, `RIDER_OFFLINE`, …) come from per-stage durations; ops see them in `/api/admin/ops/delays`.
* **Bonuses** – *rate limiting* (Redis fixed window per user/route, 429 + `Retry-After`); *surge-aware assignment* (demand/supply ratio from READY-unassigned orders vs free rider slots: oldest order first, search radius not widened while surging; otherwise it grows +1 km/min of waiting); *batching* (a rider already heading to the same restaurant gets a 1.5 km distance discount for a second order from it — same-restaurant batching only).
* **DB connections** – a psycopg pool (`DB_POOL_MAX`) per process. Persistent per-thread connections leaked under ASGI and exhausted Postgres during load testing, which is why the pool exists.

## Simulator result (local run, 1 Postgres + 1 Redis, 2 web workers, 1 worker process)
`python scripts/simulate.py --riders 100 --orders 300 --duration 120`: 300/300 orders assigned, **0 double assignments, 0 capacity violations**, 0 HTTP 5xx, READY→accepted p50 0.6 s. The p95 (~70 s) is queueing, not dispatch latency: the simulated riders (cap. 2 = 200 slots) can't deliver 300 orders in 2 minutes. SSE samples showed location events with an ETA falling from ~500 s to ~70 s.

## Known limits / next steps
Assigned riders who go dark aren't auto-reassigned (customers get `rider_offline`; ops see it); no refund flow (flag only); rate limiter is fixed-window; batching is same-restaurant only; SSE needs one process per ~10⁴ idle connections, scale web horizontally (fan-out is Redis pub/sub).
