from django.urls import path

from .views import SupportAskView

urlpatterns = [path("support/ask", SupportAskView.as_view())]
