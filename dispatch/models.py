import uuid 

from django.db import models
from django.db.models import Q
from accounts.models import User
from orders.models import Order

class OfferStatus(models.TextChoices):
    PENDING = "PENDING" #Waiting for the rider (30s)
    ACCEPTED = "ACCEPTED" # rider holds the order until it is delivered
    DECLINED = "DECLINED" 
    EXPIRED = "EXPIRED"  # rider did not answer in time
    CANCELLED = "CANCELLED" # order was cancelled / taken away
    COMPLETED = "COMPLETED" # order delivered
    
LIVE = (OfferStatus.PENDING, OfferStatus.ACCEPTED) # statuses that occupy a rider slot

class Offer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="offers")
    rider = models.ForeignKey(User, on_delete=models.CASCADE, related_name="offers")
    status = models.CharField(max_length=10, choices=OfferStatus.choices, default=OfferStatus.PENDING)
    distance_m = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    responded_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        constraints = [
            # The database-level guarantee against double assignment: at most one live
            # (pending or accepted) offer can exist for an order, no matter how many
            # dispatches race. A second INSERT fails with IntegrityError.
            models.UniqueConstraint(
                fields=["order"], condition=Q(status__in=["PENDING", "ACCEPTED"]),
                name="uniq_live_offer_per_order"
            ),
        ]
        indexes = [
            models.Index(fields=["rider", "status"]),
            models.Index(fields=["status", "expires_at"]),
            models.Index(fields=["order", "created_at"]),
        ]
        
    
