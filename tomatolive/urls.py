from django.contrib import admin
from django.urls import path, include
from django.http import JsonResponse
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

handler404 = "common.errors.handler404"
handler500 = "common.errors.handler500"

def health(request):
    return JsonResponse({"status": "ok"})

urlpatterns = [
    path("health", health),
    path('admin/', admin.site.urls),
    path('api/schema', SpectacularAPIView.as_view(), name="schema"),
    path("docs", SpectacularSwaggerView.as_view(url_name="schema"), name="docs"),
    path('api/auth/', include("accounts.urls")),
    path("api/", include("orders.urls")),
    # path("api/", include("dispatch.urls")),
    # path("api/", include("payments.urls")),
    # path("api/", include("support.urls")),
    # path("api/", include("evalhoooks.urls")),
    # path("api/", include("ops.urls")),
]
