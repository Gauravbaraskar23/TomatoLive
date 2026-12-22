from django.db import models

class WebhookEvent(models.Model):
    '''
    One row per provider event id we have processed. Primary key = event.id,
    so the same event can only ever be recorded (and therefore applied)
    once, even if delivered twice at the same instant.
    '''
    
    id = models.CharField(max_length=128, primary_key=True)
    type = models.CharField(max_length=64)
    order_id = models.UUIDField(null=True, db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    received_at = models.DateTimeField(auto_now_add=True)
    

    