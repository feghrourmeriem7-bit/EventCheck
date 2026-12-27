import re
from datetime import datetime

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from users.models import User

from .models import Event, Reservation, TicketCategory
from .serializers import (
    EventCreateSerializer,
    EventSerializer,
    EventUpdateSerializer,
    ReservationCreateSerializer,
    ReservationSerializer,
    ReservationTicketSerializer,
    TicketCategoryCreateSerializer,
    TicketCategorySerializer,
    TicketCategoryUpdateSerializer,
    TicketScanSerializer,
)
from .services import (
    ReservationConflictError,
    ReservationNotFoundError,
    ReservationPermissionError,
    ReservationServiceError,
    ReservationValidationError,
    cancel_event_reservations_and_tickets,
    cancel_reservation,
    create_reservation,
    get_reservation_ticket,
)
from .ticket_services import (
    TicketScanPermissionError,
    scan_ticket,
)
from .weather_services import get_event_weather


_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class EventPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50

    def _raise_invalid(self, field, message):
        raise ValidationError({field: [message]})

    def get_page_number(self, request, paginator):
        raw_page = request.query_params.get(self.page_query_param)
        if raw_page in (None, ""):
            return 1
        try:
            page_number = int(raw_page)
        except (TypeError, ValueError):
            self._raise_invalid("page", "Page must be a positive integer.")
        if page_number < 1:
            self._raise_invalid("page", "Page must be a positive integer.")
        return page_number

    def get_page_size(self, request):
        raw_page_size = request.query_params.get(self.page_size_query_param)
        if raw_page_size in (None, ""):
            return self.page_size
        try:
            page_size = int(raw_page_size)
        except (TypeError, ValueError):
            self._raise_invalid(
                "page_size",
                "Page size must be a positive integer.",
            )
        if page_size < 1:
            self._raise_invalid(
                "page_size",
                "Page size must be a positive integer.",
            )
        return min(page_size, self.max_page_size)

    def paginate_queryset(self, queryset, request, view=None):
        try:
            return super().paginate_queryset(queryset, request, view=view)
        except NotFound:
            self._raise_invalid("page", "Invalid page number.")


def _parse_date_filter(query_params, field_name, errors):
    raw_value = query_params.get(field_name)
    if raw_value is None or raw_value.strip() == "":
        return None
    value = raw_value.strip()
    if not _DATE_PATTERN.fullmatch(value):
        errors[field_name] = ["Invalid date format. Use YYYY-MM-DD."]
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        errors[field_name] = ["Invalid date. Use a real calendar date."]
        return None


def _filter_visible_events(queryset, query_params):
    errors = {}

    search = (query_params.get("search") or "").strip()
    if search:
        queryset = queryset.filter(title__icontains=search)

    city = (query_params.get("city") or "").strip()
    if city:
        queryset = queryset.filter(city__iexact=city)

    date_from = _parse_date_filter(query_params, "date_from", errors)
    date_to = _parse_date_filter(query_params, "date_to", errors)
    if date_from and date_to and date_to < date_from:
        errors["date_to"] = ["date_to must be on or after date_from."]

    status_value = (query_params.get("status") or "").strip()
    if status_value:
        if status_value not in Event.Status.values:
            valid_statuses = ", ".join(Event.Status.values)
            errors["status"] = [
                f"Invalid status. Choose from: {valid_statuses}."
            ]
        else:
            queryset = queryset.filter(status=status_value)

    if errors:
        raise ValidationError(errors)

    if date_from:
        queryset = queryset.filter(start_date__date__gte=date_from)
    if date_to:
        queryset = queryset.filter(start_date__date__lte=date_to)
    return queryset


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


def _transition_event_status(
    request,
    pk,
    *,
    allowed_statuses,
    target_status,
    action,
):
    if request.user.role != User.Role.ORGANIZER:
        raise PermissionDenied(
            "Only ORGANIZER users can change an event's status."
        )

    with transaction.atomic():
        event = get_object_or_404(
            Event.objects.select_for_update(),
            pk=pk,
            organizer=request.user,
        )
        current_status = event.status
        if current_status not in allowed_statuses:
            if current_status == target_status:
                detail = f"Event is already {target_status}."
            else:
                detail = (
                    f"Cannot {action} an event in {current_status} status."
                )
            return Response(
                {"detail": detail},
                status=status.HTTP_400_BAD_REQUEST,
            )

        event.status = target_status
        event.save(update_fields=["status", "updated_at"])
        if target_status == Event.Status.CANCELLED:
            cancel_event_reservations_and_tickets(event)
        return Response(
            EventSerializer(event).data,
            status=status.HTTP_200_OK,
        )


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def event_list_create(request):
    """List visible events or create a new event as an ORGANIZER."""
    if request.method == "GET":
        events = _filter_visible_events(
            _visible_events_for(request.user),
            request.query_params,
        ).order_by("start_date", "id")
        paginator = EventPagination()
        page = paginator.paginate_queryset(events, request)
        serializer = EventSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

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


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def event_weather(request, pk):
    """Retrieve forecast availability for a visible event."""
    event = get_object_or_404(_visible_events_for(request.user), pk=pk)
    return Response(
        get_event_weather(event),
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def event_publish(request, pk):
    """Publish a DRAFT event owned by the authenticated ORGANIZER."""
    return _transition_event_status(
        request,
        pk,
        allowed_statuses=(Event.Status.DRAFT,),
        target_status=Event.Status.PUBLISHED,
        action="publish",
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def event_cancel(request, pk):
    """Cancel a DRAFT or PUBLISHED event owned by the authenticated ORGANIZER."""
    return _transition_event_status(
        request,
        pk,
        allowed_statuses=(Event.Status.DRAFT, Event.Status.PUBLISHED),
        target_status=Event.Status.CANCELLED,
        action="cancel",
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def event_complete(request, pk):
    """Complete a PUBLISHED event owned by the authenticated ORGANIZER."""
    return _transition_event_status(
        request,
        pk,
        allowed_statuses=(Event.Status.PUBLISHED,),
        target_status=Event.Status.COMPLETED,
        action="complete",
    )


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def event_delete(request, pk):
    """Delete a DRAFT event owned by the authenticated ORGANIZER."""
    if request.user.role != User.Role.ORGANIZER:
        raise PermissionDenied("Only ORGANIZER users can delete events.")

    with transaction.atomic():
        event = get_object_or_404(
            Event.objects.select_for_update(),
            pk=pk,
            organizer=request.user,
        )
        if event.status != Event.Status.DRAFT:
            return Response(
                {
                    "detail": (
                        f"Cannot delete an event in {event.status} status. "
                        "Only DRAFT events can be deleted."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        event.delete()

    return Response(status=status.HTTP_204_NO_CONTENT)


def _require_organizer_for_categories(user):
    if user.role != User.Role.ORGANIZER:
        raise PermissionDenied(
            "Only ORGANIZER users can manage ticket categories."
        )


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def ticket_category_list_create(request, event_id):
    """List visible event categories or create one as the owning organizer."""
    if request.method == "GET":
        event = get_object_or_404(
            _visible_events_for(request.user),
            pk=event_id,
        )
        categories = event.ticket_categories.order_by("category_type", "id")
        return Response(
            TicketCategorySerializer(categories, many=True).data,
            status=status.HTTP_200_OK,
        )

    _require_organizer_for_categories(request.user)
    with transaction.atomic():
        event = get_object_or_404(
            Event.objects.select_for_update(),
            pk=event_id,
            organizer=request.user,
        )
        serializer = TicketCategoryCreateSerializer(
            data=request.data,
            context={"event": event, "request": request},
        )
        serializer.is_valid(raise_exception=True)
        category = serializer.save()
        return Response(
            TicketCategorySerializer(category).data,
            status=status.HTTP_201_CREATED,
        )


@api_view(["GET", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def ticket_category_detail(request, event_id, category_id):
    """Retrieve, update, or delete an event's ticket category."""
    if request.method == "GET":
        event = get_object_or_404(
            _visible_events_for(request.user),
            pk=event_id,
        )
        category = get_object_or_404(
            TicketCategory,
            pk=category_id,
            event=event,
        )
        return Response(
            TicketCategorySerializer(category).data,
            status=status.HTTP_200_OK,
        )

    _require_organizer_for_categories(request.user)
    with transaction.atomic():
        event = get_object_or_404(
            Event.objects.select_for_update(),
            pk=event_id,
            organizer=request.user,
        )
        category = get_object_or_404(
            TicketCategory.objects.select_for_update(),
            pk=category_id,
            event=event,
        )
        if request.method == "DELETE":
            category.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)

        serializer = TicketCategoryUpdateSerializer(
            category,
            data=request.data,
            partial=True,
            context={"event": event, "request": request},
        )
        serializer.is_valid(raise_exception=True)
        updated = serializer.save()
        return Response(
            TicketCategorySerializer(updated).data,
            status=status.HTTP_200_OK,
        )


def _require_student(user):
    if user.role != User.Role.STUDENT:
        raise PermissionDenied("Only STUDENT users can manage reservations.")


def _reservation_error_response(exc):
    if isinstance(exc, ReservationPermissionError):
        raise PermissionDenied(str(exc)) from exc
    if isinstance(exc, ReservationNotFoundError):
        raise NotFound(str(exc)) from exc
    if isinstance(exc, ReservationValidationError):
        return Response(
            {"detail": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if isinstance(exc, ReservationConflictError):
        return Response(
            {"detail": str(exc)},
            status=status.HTTP_409_CONFLICT,
        )
    raise exc


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def reservation_create(request, event_id):
    """Create a reservation for the authenticated student."""
    _require_student(request.user)
    serializer = ReservationCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        reservation = create_reservation(
            request.user,
            event_id,
            serializer.validated_data["category_id"],
        )
    except ReservationServiceError as exc:
        return _reservation_error_response(exc)
    return Response(
        ReservationSerializer(reservation).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def reservation_list(request):
    """List the authenticated student's reservations newest first."""
    _require_student(request.user)
    reservations = (
        Reservation.objects.filter(student=request.user)
        .select_related("event", "category")
        .order_by("-created_at", "-id")
    )
    return Response(
        ReservationSerializer(reservations, many=True).data,
        status=status.HTTP_200_OK,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def reservation_detail(request, reservation_id):
    """Retrieve one of the authenticated student's reservations."""
    _require_student(request.user)
    reservation = get_object_or_404(
        Reservation.objects.select_related("event", "category"),
        pk=reservation_id,
        student=request.user,
    )
    return Response(
        ReservationSerializer(reservation).data,
        status=status.HTTP_200_OK,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def reservation_ticket(request, reservation_id):
    """Retrieve one of the authenticated student's tickets and QR payload."""
    _require_student(request.user)
    try:
        reservation, ticket = get_reservation_ticket(
            request.user,
            reservation_id,
        )
    except ReservationServiceError as exc:
        return _reservation_error_response(exc)
    serializer = ReservationTicketSerializer(
        ticket,
        context={"reservation": reservation},
    )
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def reservation_cancel(request, reservation_id):
    """Cancel one of the authenticated student's reservations."""
    _require_student(request.user)
    try:
        reservation = cancel_reservation(request.user, reservation_id)
    except ReservationServiceError as exc:
        return _reservation_error_response(exc)
    return Response(
        ReservationSerializer(reservation).data,
        status=status.HTTP_200_OK,
    )


def _require_organizer_for_tickets(user):
    if (
        getattr(user, "role", None) != User.Role.ORGANIZER
        or not getattr(user, "is_active", False)
    ):
        raise PermissionDenied(
            "Only active ORGANIZER users can scan tickets."
        )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def ticket_scan(request):
    """Scan a signed QR ticket for the authenticated ORGANIZER."""
    _require_organizer_for_tickets(request.user)
    serializer = TicketScanSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        result = scan_ticket(
            request.user,
            serializer.validated_data["qr_payload"],
        )
    except TicketScanPermissionError as exc:
        raise PermissionDenied(str(exc)) from exc
    return Response(
        {"result": result},
        status=status.HTTP_200_OK,
    )
