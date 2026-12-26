web: python manage.py migrate --noinput && python manage.py bootstrap_admin && uvicorn tomato.asgi:application --host 0.0.0.0 --port $PORT --workers 2
worker: celery -A tomato worker -B --pool=threads --concurrency=16 -l info
