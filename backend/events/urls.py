from django.urls import path

from .views import (
    event_cancel,
    event_complete,
    event_delete,
    event_detail,
    event_list_create,
    event_publish,
    event_weather,
    reservation_create,
    ticket_category_detail,
    ticket_category_list_create,
)

urlpatterns = [
    path("", event_list_create, name="event-list"),
    path("<int:pk>/", event_detail, name="event-detail"),
    path("<int:pk>/weather/", event_weather, name="event-weather"),
    path("<int:pk>/publish/", event_publish, name="event-publish"),
    path("<int:pk>/cancel/", event_cancel, name="event-cancel"),
    path("<int:pk>/complete/", event_complete, name="event-complete"),
    path("<int:pk>/delete/", event_delete, name="event-delete"),
    path(
        "<int:event_id>/categories/",
        ticket_category_list_create,
        name="ticket-category-list-create",
    ),
    path(
        "<int:event_id>/reservations/",
        reservation_create,
        name="reservation-create",
    ),
    path(
        "<int:event_id>/categories/<int:category_id>/",
        ticket_category_detail,
        name="ticket-category-detail",
    ),
]
