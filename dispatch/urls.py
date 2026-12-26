from django.urls import path

from locations.views import RiderLocationView

from .views import AcceptOfferView, DeclineOfferView, RiderOffersView

urlpatterns = [
    path("riders/<uuid:rider_id>/location", RiderLocationView.as_view()),
    path("riders/<uuid:rider_id>/offers", RiderOffersView.as_view()),
    path("riders/<uuid:rider_id>/offers/<uuid:offer_id>/accept", AcceptOfferView.as_view()),
    path("riders/<uuid:rider_id>/offers/<uuid:offer_id>/reject", DeclineOfferView.as_view()),
    path("riders/<uuid:rider_id>/offers/<uuid:offer_id>/decline", DeclineOfferView.as_view()),
]
