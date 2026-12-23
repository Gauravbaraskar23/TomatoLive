# Create (or reset) the admin user from ADMIN_EMAIL / ADMIN_PASSWORD. Safe to run on every deploy.
from django.conf import settings
from django.core.management.base import BaseCommand

from accounts.models import Role, User


class Command(BaseCommand):
    help = "Create the admin account from ADMIN_EMAIL/ ADMIN_PASSWORD env vars"
    
    def handle(self, *args, **opts):
        email, password = settings.ADMIN_EMAIL, settings.ADMIN_PASSWORD
        if not email or not password:
            self.stdout.write("ADMIN_EMAIL/ADMIN_APSSWORD not set; skipping")
            return
        user, created = user.objects.get_or_create(email=email, defaults={"name": "Admin", "role": Role.ADMIN})
        user.role = Role.ADMIN
        user.set_password(password)
        user.save()
        self.stdout.write(f"admin {'created' if created else 'updated'} : {email}")
        
        
        