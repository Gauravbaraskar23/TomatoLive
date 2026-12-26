from django.urls import path 
from .views import MockChargeView, PaymentWebhookView

urlpatterns = [
    path("payments/webhook", PaymentWebhookView.as_view()),
    path("payments/mock/charge/<uuid:order_id>", MockChargeView.as_view()),
]
