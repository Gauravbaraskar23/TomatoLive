"""ETA model (pure functions, easy to unit test).

ETA = time for the rider to reach the restaurant (or the remaining cooking time, whichever is
longer) + pickup handover + restaurant -> customer travel + drop-off handover.
Once the order is PICKED_UP it is just rider -> customer + handover.

Straight-line distance is scaled by ROAD_FACTOR to approximate real roads. Speed is the 
riders's smoothed speed from recent pings, clamped to a sane city range; with no history we
use DEFAULT_SPPED_MPS (~20 km/h).
"""
from common.geo import haversine_m

ROAD_FACTOR = 1.35
DEFAULT_SPEED_MPS = 5.5
MIN_SPEED_MPS = 2.5
MAX_SPEED_MPS = 12.0
PICKUP_HANDOVER_S = 90
DROPOFF_HANDOVER_S = 60
DEFAULT_PREP_S = 600
DEFAULT_RIDER_TO_RESTAURANT_S = 300 # when no rider is assigned yet


def clamp_speed(speed):
    if not speed:
        return DEFAULT_SPEED_MPS
    return max(MIN_SPEED_MPS, min(MAX_SPEED_MPS, speed))


def _travel_s(a, b, speed):
    return haversine_m(a[0], a[1], b[0], b[1]) * ROAD_FACTOR / speed


def estimate_eta_seconds(status, rider, restaurant, customer, speed=None, prep_remaining_s=0.0):
    """rider/restaurant/customer are (lat, lng) tuples (rider may be None). Returns seconds or None."""
    if status == "DELIVERED":
        return 0
    if status == "CANCELLED":
        return None
    speed = clamp_speed(speed)
    if status == "PICKED_UP" and rider:
        return round(_travel_s(rider, customer, speed) + DROPOFF_HANDOVER_S)
    to_restaurant = _travel_s(rider, restaurant, speed) if rider else DEFAULT_RIDER_TO_RESTAURANT_S
    at_pickup = max(to_restaurant, prep_remaining_s) + PICKUP_HANDOVER_S
    return round(at_pickup + _travel_s(restaurant, customer, speed) + DROPOFF_HANDOVER_S)


def prep_remaining(status, accepted_ts, now):
    """Seconds of cooking left, using a default prep time from the moment the restaurant accepted."""
    if status == "READY" or status in ("PICKED_UP", "DELIVERED"):
        return 0.0
    if status == "PLACED" or not accepted_ts:
        return float(DEFAULT_PREP_S + 120)
    return max(0.0, DEFAULT_PREP_S - (now - accepted_ts))
    
    