import uuid

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.db import models
from django.db.models import F, Q

class Role(models.TextChoices):
    CUSTOMER = "customer"
    RESTAURANT = "restaurant"
    RIDER = "rider"
    ADMIN = "admin"
    
class UserManager(BaseUserManager):
    def create_user(self, email, password=None, **extra):
        user = self.model(email=self.normalize_email(email), **extra)
        user.set_password(password) # password=None -> unusable password (eval actors use tokens)
        user.save(using=self._db)
        return user


class User(AbstractBaseUser):
    '''
        One table for all four roles. A restaurant's lat/lng is its pickup point,
        a customer's lat/lng is their default delivery address.    
    '''
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True)
    name = models.CharField(max_length=120)
    role = models.CharField(max_length=12, choices=Role.choices)
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    objects = UserManager()
    USERNAME_FIELD = 'email'
    
    class Meta:
        indexes = [models.Index(fields=["role"])]
        
    
class RiderProfile(models.Model):
    """Per-rider dispatch state.
    `load` = number of LIVE offers (pending + accepted-but-not-delivered) the rider holds.
    A slot is reserved when an offer is created and released when the offer ends, using
    atomic conditional UPDATEs, so `load <= capacity` always holds (also enforced by a CHECK contraint as a last line of defence).
    """
    
    user = models.OneToOneField(User, primary_key=True, on_delete=models.CASCADE, related_name="rider")
    capacity = models.PositiveSmallIntegerField(default=2)
    load = models.PositiveSmallIntegerField(default=0)
    
    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(load__lte=F("capacity")), name="rider_load_lte_capacity"),
        ]
    
    
   