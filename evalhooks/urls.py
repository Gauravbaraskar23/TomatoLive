from django.urls import path

from .views import EvalActorsView

urlpatterns = [
    path("eval/actors", EvalActorsView.as_view())
]
