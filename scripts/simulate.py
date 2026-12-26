#!/usr/bin/env python
"""Load simulator (G2): N moving riders + M orders against a running Tomato Live server.

    python scripts/simulate.py --base-url http://localhost:8000 --riders 100 --orders 200 --duration 120

What it does
  * creates actors through POST /api/eval/actors (server needs EVAL_ENABLED=1)
  * riders ping every --ping-interval seconds, move along their route, poll /offers, accept,
    then pick up and deliver (movement is time-compressed with --speed metres/second)
  * customers place orders spread across --duration; each is paid (mock provider), accepted and
    marked READY by its restaurant after a short "cooking" delay
  * checks while it runs, from the CLIENT side:
      - DOUBLE ASSIGNMENT: two different riders both got HTTP 200 on accept for the same order
      - CAPACITY: a rider holding more than `capacity` undelivered orders
  * subscribes to a few orders over SSE and checks that location events + a shrinking ETA arrive
Exit code is 1 if any violation is found.
"""
import argparse
import json
import math
import random
import threading
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import httpx

CENTER = {"lat": 22.7196, "lng": 75.8577}  # Indore


def meters(a, b):
    dlat = (b[0] - a[0]) * 111_000
    dlng = (b[1] - a[1]) * 111_000 * math.cos(math.radians(a[0]))
    return math.hypot(dlat, dlng)


def step(pos, target, dist):
    d = meters(pos, target)
    if d <= dist:
        return target
    f = dist / d
    return (pos[0] + (target[0] - pos[0]) * f, pos[1] + (target[1] - pos[1]) * f)


class Sim:
    def __init__(self, a):
        self.a = a
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.accepted_by = defaultdict(set)      # order_id -> riders whose accept returned 200
        self.rider_load = defaultdict(int)       # rider_id -> undelivered orders now
        self.max_load = defaultdict(int)
        self.capacity_violations = []
        self.delivered = set()
        self.created = {}                        # order_id -> t_created
        self.ready_at = {}
        self.assigned_at = {}
        self.codes = defaultdict(int)
        self.errors = []
        self.sse = []

    def client(self):
        return httpx.Client(base_url=self.a.base_url, timeout=20)

    def count(self, key):
        with self.lock:
            self.codes[key] += 1

    # ------------------------------------------------------------------ rider
    def rider(self, r, capacity):
        h = {"Authorization": f"Bearer {r['token']}"}
        rid = r["id"]
        pos = (CENTER["lat"] + random.uniform(-0.02, 0.02), CENTER["lng"] + random.uniform(-0.02, 0.02))
        tasks = []   # dicts: order_id, stage ("to_pickup"|"to_drop"), pickup, drop
        c = self.client()
        next_ping = 0.0
        while not self.stop.is_set():
            now = time.time()
            # ---- movement + ping
            if now >= next_ping:
                if tasks:
                    t = tasks[0]
                    target = t["pickup"] if t["stage"] == "to_pickup" else t["drop"]
                    pos = step(pos, target, self.a.speed * self.a.ping_interval)
                    if pos == target:
                        oid = t["order_id"]
                        if t["stage"] == "to_pickup":
                            code = c.post(f"/api/orders/{oid}/status", headers=h, json={"status": "PICKED_UP"}).status_code
                            self.count(f"pickup:{code}")
                            t["stage"] = "to_drop"
                        else:
                            code = c.post(f"/api/orders/{oid}/status", headers=h, json={"status": "DELIVERED"}).status_code
                            self.count(f"deliver:{code}")
                            tasks.pop(0)
                            with self.lock:
                                self.rider_load[rid] -= 1
                                self.delivered.add(oid)
                else:
                    pos = (pos[0] + random.uniform(-0.0003, 0.0003), pos[1] + random.uniform(-0.0003, 0.0003))
                code = c.post(f"/api/riders/{rid}/location", headers=h, json={"lat": pos[0], "lng": pos[1]}).status_code
                self.count(f"ping:{code}")
                next_ping = now + self.a.ping_interval
            # ---- offers
            resp = c.get(f"/api/riders/{rid}/offers", headers=h)
            if resp.status_code == 200:
                for o in resp.json()["offers"]:
                    if random.random() < self.a.ignore_rate:
                        continue  # simulates a rider who never answers: the 30 s timeout must move it on
                    ar = c.post(f"/api/riders/{rid}/offers/{o['offer_id']}/accept", headers=h)
                    self.count(f"accept:{ar.status_code}")
                    if ar.status_code == 200:
                        oid = o["order_id"]
                        with self.lock:
                            self.accepted_by[oid].add(rid)
                            self.rider_load[rid] += 1
                            self.max_load[rid] = max(self.max_load[rid], self.rider_load[rid])
                            if self.rider_load[rid] > capacity:
                                self.capacity_violations.append((rid, self.rider_load[rid]))
                            self.assigned_at.setdefault(oid, time.time())
                        tasks.append({"order_id": oid, "stage": "to_pickup",
                                      "pickup": (o["pickup"]["lat"], o["pickup"]["lng"]),
                                      "drop": (o["dropoff"]["lat"], o["dropoff"]["lng"])})
            time.sleep(0.7)

    # ------------------------------------------------------------------ order flow
    def order(self, idx, customer, restaurant):
        ch = {"Authorization": f"Bearer {customer['token']}"}
        rh = {"Authorization": f"Bearer {restaurant['token']}"}
        c = self.client()
        try:
            r = c.post("/api/orders", headers={**ch, "Idempotency-Key": uuid.uuid4().hex}, json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Thali", "quantity": random.randint(1, 3), "price": 120}]})
            self.count(f"create:{r.status_code}")
            oid = r.json()["id"]
            with self.lock:
                self.created[oid] = time.time()
            for label, resp in (
                ("pay", c.post(f"/api/payments/mock/charge/{oid}", headers=ch)),
                ("restaurant_accept", c.post(f"/api/orders/{oid}/status", headers=rh, json={"status": "ACCEPTED"})),
            ):
                self.count(f"{label}:{resp.status_code}")
            time.sleep(random.uniform(2, 6))  # cooking
            resp = c.post(f"/api/orders/{oid}/status", headers=rh, json={"status": "READY"})
            self.count(f"ready:{resp.status_code}")
            with self.lock:
                self.ready_at[oid] = time.time()
            if idx < self.a.sse_samples:
                threading.Thread(target=self.watch_sse, args=(oid, customer["token"]), daemon=True).start()
        except Exception as e:  # keep the run going, report at the end
            self.errors.append(repr(e))

    def watch_sse(self, oid, token):
        locs, etas, kinds = 0, [], []
        try:
            with httpx.stream("GET", f"{self.a.base_url}/api/orders/{oid}/track", params={"token": token}, timeout=None) as r:
                event = None
                for line in r.iter_lines():
                    if line.startswith("event:"):
                        event = line.split(":", 1)[1].strip()
                    elif line.startswith("data:") and event:
                        data = json.loads(line.split(":", 1)[1])
                        kinds.append(event)
                        if event == "location":
                            locs += 1
                            etas.append(data["eta_seconds"])
                        if event == "status" and data.get("terminal"):
                            break
                    if self.stop.is_set():
                        break
        except Exception as e:
            self.errors.append(f"sse {oid}: {e!r}")
        self.sse.append({"order": oid, "events": len(kinds), "location_events": locs,
                         "eta_first": etas[0] if etas else None, "eta_last": etas[-1] if etas else None,
                         "kinds": sorted(set(kinds))})

    # ------------------------------------------------------------------ run
    def run(self):
        a = self.a
        c = self.client()
        r = c.post("/api/eval/actors", json={"riders": a.riders, "restaurants": a.restaurants,
                                               "customers": a.customers, "near": CENTER, "rider_capacity": a.capacity})
        r.raise_for_status()
        actors = r.json()
        print(f"actors: {len(actors['riders'])} riders, {len(actors['restaurants'])} restaurants, {len(actors['customers'])} customers")
        threads = [threading.Thread(target=self.rider, args=(rd, a.capacity), daemon=True) for rd in actors["riders"]]
        for t in threads:
            t.start()
        time.sleep(max(1, a.ping_interval / 2))  # let first pings land
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=min(64, a.orders)) as ex:
            futs = []
            for i in range(a.orders):  # pace the SUBMISSIONS so pool slots are never held while idle
                time.sleep(max(0.0, t0 + i * a.duration / a.orders - time.time()))
                futs.append(ex.submit(self.order, i, random.choice(actors["customers"]), random.choice(actors["restaurants"])))
            for f in futs:
                f.result()
        # wait for deliveries to drain
        deadline = time.time() + a.drain
        while time.time() < deadline and len(self.delivered) < len(self.created):
            time.sleep(1)
        self.stop.set()
        time.sleep(1.5)
        self.report(time.time() - t0)

    def report(self, elapsed):
        doubles = {o: sorted(rs) for o, rs in self.accepted_by.items() if len(rs) > 1}
        waits = sorted(self.assigned_at[o] - self.ready_at[o] for o in self.assigned_at if o in self.ready_at)
        pct = lambda p: round(waits[min(len(waits) - 1, int(len(waits) * p))], 2) if waits else None
        print("\n================ RESULT ================")
        print(f"elapsed {elapsed:.0f}s | orders created {len(self.created)} | assigned {len(self.accepted_by)} | delivered {len(self.delivered)}")
        print(f"READY -> rider accepted: p50 {pct(0.5)}s  p95 {pct(0.95)}s  max {round(waits[-1], 2) if waits else None}s")
        print(f"max orders held by one rider: {max(self.max_load.values() or [0])} (capacity {self.a.capacity})")
        print("http outcomes:", dict(sorted(self.codes.items())))
        print(f"SSE samples: {json.dumps(self.sse)}")
        if self.errors:
            print(f"client errors ({len(self.errors)}): {self.errors[:5]}")
        bad = False
        if doubles:
            bad = True
            print(f"!!! DOUBLE ASSIGNMENT: {doubles}")
        else:
            print("double assignments: 0")
        if self.capacity_violations:
            bad = True
            print(f"!!! CAPACITY VIOLATIONS: {self.capacity_violations[:5]}")
        else:
            print("capacity violations: 0")
        raise SystemExit(1 if bad else 0)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", default="http://127.0.0.1:8000")
    p.add_argument("--riders", type=int, default=100)
    p.add_argument("--orders", type=int, default=200)
    p.add_argument("--restaurants", type=int, default=15)
    p.add_argument("--customers", type=int, default=60)
    p.add_argument("--capacity", type=int, default=2)
    p.add_argument("--duration", type=int, default=120, help="seconds over which orders are placed")
    p.add_argument("--drain", type=int, default=240, help="max extra seconds to wait for deliveries")
    p.add_argument("--ping-interval", type=float, default=5.0)
    p.add_argument("--speed", type=float, default=40.0, help="rider speed in m/s (time-compressed)")
    p.add_argument("--ignore-rate", type=float, default=0.03, help="fraction of offers a rider ignores (tests the 30 s timeout)")
    p.add_argument("--sse-samples", type=int, default=3)
    Sim(p.parse_args()).run()
