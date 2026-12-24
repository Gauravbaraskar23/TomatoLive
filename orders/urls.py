from django.urls import path
# from tracking.views import track_order
from .views import OrderDetailView, OrderListCreateView, OrderStatusView

urlpatterns = [
    path("orders", OrderListCreateView.as_view()),
    path("orders/<uuid:order_id>", OrderDetailView.as_view()),
    path("orders/<uuid:order_id>/status", OrderStatusView.as_view()),
    # path("orders/<uuid:order_id>/track", track_order),
]

