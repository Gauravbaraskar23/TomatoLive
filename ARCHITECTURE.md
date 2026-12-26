# Tomato Live: Architecture

Order dispatch and live tracking backend for one city (about 50,000 orders/day).
Stack: Python 3.13, Django 5.2, DRF, PostgreSQL, Redis, Celery, uvicorn (ASGI), SSE.

## 1. Goals and rules the design protects

| Rule | Where it is enforced |
|---|---|
| The nearest free rider gets the order within seconds | Async dispatch worker + Redis GEO search |
| No order is ever assigned to two riders | Row lock + partial unique index + compare-and-set (section 5) |
| No rider carries more than their capacity | Slot reservation + `CHECK (load <= capacity)` |
| Customers see the rider move live with an ETA | Redis pub/sub + SSE + ETA model |
| Dispatch never blocks an HTTP request | Celery task queue |

## 2. Components

```
 customer / restaurant / rider apps
          | HTTPS (JSON, JWT)                         +--------------+
          v                                           |  PostgreSQL  |  orders, offers, rider load,
 +--------------------+   enqueue (Celery over Redis)  | source of    |  idempotency keys, webhook events
 | web (uvicorn/ASGI) | -----------------------------> | truth        |
 |  Order API         |                                +------^-------+
 |  Rider ping API    | --> Redis GEO + ZSET (locations)      | row locks, CAS updates
 |  SSE gateway  <----+---- Redis pub/sub  <-----------+      |
 +--------------------+                                |  +----+------------------------+
                                                       +--| worker (Celery, threads)    |
                                                          |  dispatch_order             |
                                                          |  expire_offer (30 s)        |
 beat (separate process) ---- sweep every 3 s ----------> |  sweep                      |
                                                          +-----------------------------+
```

Processes: `web`, `worker`, `beat`, plus PostgreSQL and Redis.
On Windows the worker and beat run as two separate processes (the embedded `-B` flag is not supported).

### Django apps

| App | Responsibility |
|---|---|
| `accounts` | Users, roles (customer, restaurant, rider, admin), JWT login, `RiderProfile` (capacity, load) |
| `orders` | Order model, state machine, idempotent create, status API |
| `locations` | Rider pings into Redis GEO, nearest-rider query, offline detection |
| `dispatch` | Offers, race-safe assignment, accept/decline/expire, Celery tasks, sweeper |
| `payments` | Signed webhook, idempotent processing, mock provider |
| `tracking` | ETA model, Redis pub/sub fan-out, SSE endpoint |
| `support` | AI support assistant that answers from real data through tools |
| `ops` | Delay classifier, admin metrics |
| `evalhooks` | Test hook `POST /api/eval/actors`, only when `EVAL_ENABLED=1` |
| `common` | Error format, JWT auth, Redis client, rate limiter, geo helpers |

## 3. Data model (PostgreSQL)

* **User**: role, email, saved lat/lng.
* **RiderProfile**: `capacity`, `load`. Constraint `rider_load_lte_capacity`.
* **Order**: status, payment_status, restaurant, customer, rider, delivery point, total, timestamps.
* **OrderEvent**: append-only timeline (type, actor role, metadata).
* **IdempotencyRecord**: `UNIQUE(user, key)`, request hash, order.
* **Offer**: order, rider, status (`PENDING`, `ACCEPTED`, `EXPIRED`, `DECLINED`, `CANCELLED`, `COMPLETED`), `expires_at`.
  Partial unique index `uniq_live_offer_per_order` on `(order) WHERE status IN ('PENDING','ACCEPTED')`.
* **WebhookEvent**: provider event id as primary key.

## 4. Order life-cycle

```
PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED
   \         \          \
    +---------+----------+--> CANCELLED      (not possible once PICKED_UP)
```

* The transition table lives in `orders/state_machine.py`. Authorization (403) and legality (409) are checked separately.
* A restaurant cannot accept before payment succeeded (`409 PAYMENT_REQUIRED`).
* Cancellation: customer from PLACED or ACCEPTED; restaurant and admin from PLACED, ACCEPTED or READY.
* `transition()` runs under `SELECT ... FOR UPDATE`, then applies a compare-and-set `UPDATE ... WHERE status = <current>`.
* Side effects (SSE publish, tracking metadata) run in `transaction.on_commit`, so clients never see a state that rolled back.
* Moving to READY enqueues dispatch asynchronously. The HTTP request returns immediately.

## 5. Dispatch and double-assignment prevention

Three independent layers in `dispatch/services.py`:

1. **Row lock.** Every change to an order's assignment starts with `SELECT ... FOR UPDATE` on the order row.
   Lock order is always order, then offer, then rider, so there are no deadlocks.
2. **Database constraint.** The partial unique index allows only one live offer per order. Postgres rejects a second one even if application code had a bug.
3. **Compare-and-set.** Accept runs `UPDATE order SET rider=? WHERE status='READY' AND rider IS NULL`. Exactly one caller can flip `NULL` to a rider.

**Capacity.** A rider slot is reserved when an offer is created:
`UPDATE rider SET load = load + 1 WHERE load < capacity`.
It is released when the offer ends (completed, expired, declined, cancelled).
Therefore `rider.load` equals the number of live offers and can never exceed capacity. A `CHECK` constraint backs it up.

**Dispatch flow.**
1. Order becomes READY, a `dispatch_order` task is queued.
2. Worker asks Redis GEO for the nearest online riders (`GEOSEARCH ... ASC COUNT 60`), double-checks freshness against the last-seen ZSET.
3. Candidates are ranked (distance, with a small discount for same-restaurant batching; surge-aware ordering when demand exceeds supply).
4. Worker locks the order, creates a `PENDING` offer (reserving a slot) and schedules `expire_offer` after 30 s.
5. Rider polls `GET /api/riders/:id/offers` and accepts or declines.
6. On decline or expiry the slot is released and the next rider is dispatched.

**Accept after the timeout.** The timer is not trusted. `accept_offer` compares `expires_at` with the server clock under the order lock.
If late, the accept itself expires the offer, releases the slot, dispatches the next rider, and returns `409 OFFER_EXPIRED`.
If the timer wins the race, the accept sees status `EXPIRED` and returns the same 409.
A sweeper (every 3 s) also expires offers whose timer message was lost.

The Redis lock inside `dispatch_order` is only an efficiency shortcut. Correctness does not depend on it.

## 6. Rider locations (Redis)

| Key | Type | Content |
|---|---|---|
| `riders:geo` | GEO | Online riders only (member = rider id) |
| `riders:seen` | ZSET | rider id -> unix time of last ping |
| `rider:{id}:loc` | HASH | lat, lng, ts, smoothed speed (TTL 1 hour) |
| `rider:{id}:orders` | SET | Orders the rider is carrying (for live tracking) |

* A ping is JWT-verified without touching the database, then two pipelined Redis round trips. **Zero Postgres queries** (covered by a test).
* Load: 10,000 riders x 1 ping / 5 s = 2,000 writes/s. This is small for a single Redis.
* Offline detection: a Lua script atomically removes riders whose last ping is older than 60 s from both structures (run every 3 s).
  Queries also re-check freshness, so a silent rider is never offered an order.
* Growth path: shard GEO sets by city or geohash cell, batch pings per rider app, Redis Cluster.

## 7. Live tracking

* Each ping publishes to Redis channel `track:{order_id}` for every order the rider carries.
* `GET /api/orders/:id/track` is an async SSE view served by uvicorn. First event `snapshot`, then `status`, `assignment`, `location`, `rider_offline`, `payment`.
  The stream closes after DELIVERED or CANCELLED. A token can be sent as `?token=` because `EventSource` cannot set headers.
* **ETA** = rider to restaurant (or remaining cook time) + handover + restaurant to customer, with a road factor of 1.35 and the rider's smoothed speed (clamped to 2.5-12 m/s).
* SSE scales horizontally because fan-out goes through Redis pub/sub.

## 8. Payments

* `POST /api/payments/webhook` with `X-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`.
* HMAC is computed over the raw bytes and compared in constant time.
* Timestamp tolerance is 300 s. Stale gives `401 TIMESTAMP_OUT_OF_TOLERANCE`, bad signature gives `401 INVALID_SIGNATURE`.
* The provider event id is a primary key. A duplicate returns `200 {"status": "duplicate"}` and is applied once.
* The amount must match the order total. Payment arriving after cancellation is flagged `REFUND_REQUIRED`.

## 9. Idempotent order creation

`POST /api/orders` requires an `Idempotency-Key` header (missing gives 400).
`UNIQUE(user, key)` lets exactly one of two racing INSERTs win. The loser catches `IntegrityError` and returns the winner's order.
Same key with a different body gives `409 IDEMPOTENCY_KEY_REUSED`.

## 10. Cross-cutting concerns

* **Auth.** JWT with `sub` and `role` claims, so no database hit per request. Admin accounts are created from environment variables and cannot self-register.
* **Errors.** One format everywhere: `{"error": {"code", "message", "details", "request_id"}}`.
  Statuses: 401, 403, 404, 409, 422, 429 (400 for a missing Idempotency-Key).
* **Rate limiting.** Redis fixed window per user and route, returns 429 with `Retry-After`.
* **DB connections.** A psycopg pool per process (`DB_POOL_MAX`) with `CONN_MAX_AGE=0`.
  Persistent per-thread connections leaked under ASGI and exhausted Postgres during load testing.
* **AI support.** `POST /api/support/ask` answers only from tools (`get_order_status`, `get_live_tracking`, `analyze_delay`).
  With `ANTHROPIC_API_KEY` it runs a Claude tool-use loop. Otherwise, or if the text contradicts the data, a deterministic rule engine calls the same tools.
* **Delay classification.** Per-stage durations produce reasons such as `KITCHEN_DELAY`, `NO_RIDER_AVAILABLE`, `RIDER_SLOW_TO_PICKUP`, `TRANSIT_DELAY`, `RIDER_OFFLINE`.

## 11. Sizing for 50,000 orders/day

* Average is about 0.6 orders/s. Assuming a 10x lunch and dinner peak, about 6 orders/s. A single Postgres handles this comfortably.
* The hot path is rider pings (about 2,000/s at 10,000 riders), and it avoids Postgres entirely.
* Dispatch work per order is a few short transactions with row locks held for milliseconds.
* Scale-out: more `web` processes (stateless), more `worker` threads or processes, Redis for fan-out. Postgres stays the single source of truth.

## 12. Failure modes

| Failure | Behaviour |
|---|---|
| Timer message lost | Sweeper (every 3 s) expires the offer |
| Worker crashes mid-dispatch | Transaction rolls back, task is retried, unique index prevents duplicates |
| Rider stops pinging | Removed from GEO within about 60 s, never offered new orders; customer gets `rider_offline` |
| Webhook delivered twice | Primary key on event id makes the second a no-op |
| Client retries order create | Idempotency key returns the original order |
| Redis lock lost or expires | Correctness still holds through row lock, constraint and CAS |

## 13. Testing

* 59 automated tests (`pytest`, needs Postgres and Redis): API and orders, dispatch races, payments, locations, tracking, support.
* Race tests fire 16-20 parallel threads at one order and 30 orders at 5 riders, plus accept-versus-cancel races, then re-check the invariants in Postgres.
* `scripts/simulate.py` runs N riders and M orders against a live server and reports double assignments, capacity violations, latency percentiles and SSE checks.

## 14. Known limits and next steps

* An assigned rider who goes offline is not auto-reassigned (customers get `rider_offline`, ops can see it).
* No refund flow; the order is only flagged `REFUND_REQUIRED`.
* The rate limiter is a fixed window, not a sliding one.
* Batching is same-restaurant only.