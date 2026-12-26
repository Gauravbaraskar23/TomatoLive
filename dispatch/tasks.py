"""Celery tasks. Dispatch NEVER runs inside an HTTP request: the API only enqueues these."""
from celery import shared_task

from . import services


@shared_task(name="dispatch.dispatch_order")
def dispatch_order_task(order_id):
    return services.dispatch_order(order_id)


@shared_task(name="dispatch.expire_offer")
def expire_offer_task(offer_id):
    return services.expire_offer(offer_id)


@shared_task(name="dispatch.sweep")
def sweep_task():
    return services.sweep()
