
from pathlib import Path
import os, dj_database_url

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent
from dotenv import load_dotenv
load_dotenv(BASE_DIR / ".env")

def env(name, default=None):
    return os.environ.get(name, default)

def env_bool(name, default=False):
    return str(env(name, str(default))).lower() in ("1", "true", "yes", "on")

def env_int(name, default):
    return int(env(name, default))

def env_float(name, default):
    return float(env(name, default))

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = env("SECRET_KEY", "dev-insecure-secret-change-me-0123456789")


# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = env_bool("DEBUG", False)

ALLOWED_HOSTS = env("ALLOWED_HOSTS", "127.0.0.1, localhost").split(",")
APPEND_SLASH = False


# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'drf_spectacular',
    'common',
    'accounts',
    'orders',
    'locations',
    'dispatch',
    'payments',
    'tracking',
    'evalhooks',
    'support',
    'ops',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'tomatolive.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'tomatolive.wsgi.application'
ASGI_APPLICATION = 'tomatolive.asgi.application'

# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

DATABASES = {
    # 'default': {
    #     'ENGINE': 'django.db.backends.sqlite3',
    #     'NAME': BASE_DIR / 'db.sqlite3',
    # }
    'default': dj_database_url.parse(env("DATABASE_URL", "postgres://postgres@127.0.0.1:5432/tomatolive"))
}
if DATABASES['default']['ENGINE'].endswith('postgresql') and env_bool('DB_POOL', True):
    DATABASES['default']['CONN_MAX_AGE'] = 0
    DATABASES['default'].setdefault('OPTIONS', {})['pool'] = {
        'min_size': env_int("DB_POOL_MIN", 2), 'max_size': env_int("DB_POOL_MAX", 20), 'timeout':20,
    }
    


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = 'static/'

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

AUTH_USER_MODEL = "accounts.User"
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Redis: location store, rate limits, pub/sub for tracking, Celery broker
REDIS_URL = env("REDIS_URL", 'redis://127.0.0.1:6379/0')

# Celery (the dispatch queue)
CELERY_BROKER_URL = env('CELERY_BROKER_URL', REDIS_URL)
CELERY_TASK_ALWAYS_EAGER = env_bool("CELERY_EAGER", False)
CELERY_TASK_EAGER_PROPAGATES = False
CELERY_BROKER_TRANSPORT_OPTIONS = {"visibility_timeout": 3600}
CELERY_TASK_ACKS_LATE = True
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_BEAT_SCHEDULE = {
    # safety net + housekeeping, every few seconds:
    # expire stale offers, re-dispatch unassigned READY orders, mark silent riders offline.
    "dispatch-sweep": {"task": "dispatch.sweep", "schedule": env_float("SWEEP_INTERVAL_SECONDS", 3.0)},
    
}

# DRF / OpenAPI
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["common.auth.JWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    # "DEFAULT_THROTTLE_CLASSES": ["common.throttle.RedisRateThrottle"],
    "EXCEPTION_HANDLER": "common.errors.exception_handler",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "UNAUTHENTICATED_USER": None,
    "COERCE_DECIMAL_TO_STRING": False,
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Tomato Live API",
    "DESCRIPTION" : (
        "Order dispatch and live tracking backend.\n\n"
        "Auth: `Authorization: Bearer <jwt>` (roles: customer, restaurant, rider, admin).\n"
        "Errors always look like `{\"error\": {\"code\", \"message\", \"details\", \"request_id\"}}`.\n\n"
        "Realtime tracking (SSE, not representable in OpenAPI) : `GET /api/orders/{id}/track` "
        "(`Accept: text/event-stream`, token via header or `?token=`). Events: snapshot, status, "
        "assignment, location, rider_offline, payment."
    ),
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "SWAGGER_UI_DIST": "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14",
    "COMPONENT_SPLIT_REQUEST": True,
    "SECURITY": [{"bearerAuth": []}],
    "APPEND_COMPONENTS": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}}},
     
}

# Auth
JWT_SECRET = env("JWT_SECRET", SECRET_KEY)
JWT_TTL_SECONDS = env_int("JWT_TTL_SECONDS", 24 * 3600)
ADMIN_EMAIL = env("ADMIN_EMAIL", "")
ADMIN_PASSWORD = env("ADMIN_PASSWORD", "")

# Dispatch
OFFER_TTL_SECONDS = env_int("OFFER_TTL_SECONDS", 30) # Rider must accept within this time
RIDER_OFFLINE_AFTER_SECONDS = env_int("RIDER_OFFLINE_AFTER_SECONDS", 60)
DISPATCH_RADIUS_KM = env_float("DISPATCH_RADIUS_KM", 5.0)  #starting search radius
DISPATCH_MAX_RADIUS_KM = env_float("DISPATCH_MAX_RADIUS_KM", 10.0)  # grows +1km/min of waiting
DISPATCH_CANDIDATES = env_int("DISPATCH_CANDIDATES", 60) 
OFFER_RETRY_COOLDOWN_SECONDS = env_int("OFFER_RETRY_COOLDOWN_SECONDS", 90) # don't re-offer to same rider too soon
BATCH_BONUS_M = env_int("BATCH_BONUS_M", 1500) # distance "discount" for riders already visiting this restaurant

# Payments
# The brief says the test harness signs webhooks with this secret. Overrride in production.
PAYMENT_WEBHOOK_SECRET = env("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
WEBHOOK_TOLERANCE_SECONDS = env_int("WEBHOOK_TOLERANCE_SECONDS", 300)

# Eval Hooks
EVAL_ENABLED = env_bool("EVAL_ENABLED", False)

# Support/ AI
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = env("ANTHROPIC_MODEL", "claude-sonnet-5-5")
PROMISED_DELIVERY_MINUTES = env_int("PROMISED_DELIVERY_MINUTES", 45)

# Rate limiting (fixed window per minute, per user or IP)
RATE_LIMIT_ENABLED = env_bool("RATE_LIMIT_ENABLED", True)
RATE_LIMITS = {
    'default': env_int("RL_DEFAULT_PER_MIN", 1200),
    'orders_create': env_int("RL_ORDERS_PER_MIN", 600),
    'location': env_int("RL_LOCATION_PER_MIN", 60), # riders pings 12x/min; leave headroom
    'auth': env_int("RL_AUTH_PER_MIN", 60),
    'support': env_int("RL_SUPPORT_PER_MIN", 30),
     
}

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {'console': {'class': 'logging.StreamHandler'}},
    'root': {'handlers': ['console'], 'level':env('LOG_LEVEL', 'INFO')},
     
}



