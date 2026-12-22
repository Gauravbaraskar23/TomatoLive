import uuid

from django.db import models
from django.db.models import Q
from accounts.models import User

class OrderStatus(models.TextChoices):
    PLACED = 'PLACED'
    ACCEPTED = 'ACCEPTED'
    READY = 'READY'
    PICKED_UP = 'PICKED_UP'
    DELIVERED = 'DELIVERED'
    CANCELLED = 'CANCELLED'
    
class PaymentStatus(models.TextChoices):
    UNPAID = 'UNPAID'
    PAID = 'PAID'
    REFUND_REQUIRED = 'REFUND_REQUIRED' # payment arrived for an already-cancelled order
    
class Order(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(User, on_delete=models.PROTECT, related_name='orders')
    restaurant = models.ForeignKey(User, on_delete=models.PROTECT, related_name='restaurant_orders')
    rider = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='deliveries')
    
    status = models.CharField(max_length=12, choices=OrderStatus.choices, default=OrderStatus.PLACED)
    payment_status = models.CharField(max_length=16, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID)
    items = models.JSONField(default=list)
    total = models.DecimalField(max_digits=10, decimal_places=2)
    
    delivery_lat = models.FloatField()
    delivery_lng = models.FloatField()    
    delivery_address = models.CharField(max_length=255, blank=True, default="")
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    picked_up_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.CharField(max_length=12, blank=True, default="")
    cancel_reason = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        indexes = [
            models.Index(fields=["customer", "-created_at"]),
            models.Index(fields=["restaurant", "-created_at"]),
            models.Index(fields=["rider", "status"]), # The dispatcher's hot query: READY orders nobody holds yet.
            models.Index(fields=["ready_at"], condition=Q(status="READY", rider__isnull=True), name="order_ready_unassigned"),
                   
        ]

class OrderEvent(models.Model):
    '''Append-only timeline. Feeds GET /orders/:id and the delay classifier.'''
    
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="events")
    type = models.CharField(max_length=32) # a status name, or PAYMENT_SUCCEEDED, OFFER_SENT, RIDER_ASSIGNED....
    actor_role = models.CharField(max_length=12, blank=True, default="")
    meta = models.JSONField(default=dict, blank=True)
    at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ["at", "id"]
        indexes = [models.Index(fields=["order", "at"])]
        
class IdempotencyRecord(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    key = models.CharField(max_length=255)
    request_hash = models.CharField(max_length=64)
    order = models.ForeignKey(Order, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="uniq_idempotency_key_per_user")]
        
        