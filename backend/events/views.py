from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from users.models import User

from .models import Event
from .serializers import (
    EventCreateSerializer,
    EventSerializer,
    EventUpdateSerializer,
)


def _visible_events_for(user):
    queryset = Event.objects.select_related("organizer")
    if user.role == User.Role.ORGANIZER:
        return queryset.filter(
            Q(status=Event.Status.PUBLISHED) | Q(organizer=user)
        )
    return queryset.filter(status=Event.Status.PUBLISHED)


def _require_organizer(user):
    if user.role != User.Role.ORGANIZER:
        raise PermissionDenied("Only ORGANIZER users can create events.")


def _get_editable_event(user, pk):
    event = get_object_or_404(_visible_events_for(user), pk=pk)
    if user.role != User.Role.ORGANIZER or event.organizer_id != user.pk:
        raise PermissionDenied("You can only modify your own events.")
    return event


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def event_list_create(request):
    """List visible events or create a new event as an ORGANIZER."""
    if request.method == "GET":
        events = _visible_events_for(request.user).order_by("start_date", "id")
        return Response(
            EventSerializer(events, many=True).data,
            status=status.HTTP_200_OK,
        )

    _require_organizer(request.user)
    serializer = EventCreateSerializer(
        data=request.data,
        context={"request": request},
    )
    serializer.is_valid(raise_exception=True)
    event = serializer.save()
    return Response(
        EventSerializer(event).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(["GET", "PUT", "PATCH"])
@permission_classes([IsAuthenticated])
def event_detail(request, pk):
    """Retrieve a visible event or update an event owned by the organizer."""
    if request.method == "GET":
        event = get_object_or_404(_visible_events_for(request.user), pk=pk)
        return Response(
            EventSerializer(event).data,
            status=status.HTTP_200_OK,
        )

    event = _get_editable_event(request.user, pk)
    serializer = EventUpdateSerializer(
        event,
        data=request.data,
        partial=request.method == "PATCH",
        context={"request": request},
    )
    serializer.is_valid(raise_exception=True)
    updated = serializer.save()
    return Response(
        EventSerializer(updated).data,
        status=status.HTTP_200_OK,
    )
