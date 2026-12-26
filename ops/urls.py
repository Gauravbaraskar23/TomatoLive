from django.urls import path

from .views import DelaysView, MetricsView

urlpatterns = [
    path("admin/metrics", MetricsView.as_view()),
    path("admin/ops/delays", DelaysView.as_view()),
]
