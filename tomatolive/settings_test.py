from .settings import *  # noqa

REDIS_URL = "redis://127.0.0.1:6379/15"
CELERY_BROKER_URL = REDIS_URL
CELERY_TASK_ALWAYS_EAGER = True
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
EVAL_ENABLED = True
RATE_LIMIT_ENABLED = False
ANTHROPIC_API_KEY = ""
PAYMENT_WEBHOOK_SECRET = "whsec_aiopen_r2_test"

DATABASES["default"].pop("OPTIONS", None)  # no pool in tests: simpler teardown with threads
