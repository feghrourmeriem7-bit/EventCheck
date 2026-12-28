import re
from datetime import datetime

from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    inline_serializer,
)
from rest_framework import serializers, status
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
    TicketScanResult,
    scan_ticket,
)
from .weather_services import get_event_weather


_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_EVENT_ERROR_DETAIL = inline_serializer(
    "EventErrorDetail",
    {"detail": serializers.CharField()},
)

_EVENT_JWT_AUTH_ERROR_SCHEMA = {
    "type": "object",
    "description": (
        "Missing credentials return only detail. Invalid or malformed Bearer "
        "tokens also include code, and invalid tokens may include messages."
    ),
    "properties": {
        "detail": {"type": "string"},
        "code": {"type": "string"},
        "messages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "token_class": {"type": "string"},
                    "token_type": {"type": "string"},
                    "message": {"type": "string"},
                },
                "required": ["token_class", "token_type", "message"],
            },
        },
    },
    "required": ["detail"],
}

_PAGINATED_EVENTS_RESPONSE = inline_serializer(
    "PaginatedEventsResponse",
    {
        "count": serializers.IntegerField(),
        "next": serializers.URLField(allow_null=True),
        "previous": serializers.URLField(allow_null=True),
        "results": EventSerializer(many=True),
    },
)

_EVENT_LIST_PARAMETERS = [
    OpenApiParameter(
        name="search",
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        required=False,
        description="Case-insensitive substring match on event title.",
    ),
    OpenApiParameter(
        name="city",
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        required=False,
        description="Case-insensitive exact match on event city.",
    ),
    OpenApiParameter(
        name="date_from",
        type=OpenApiTypes.DATE,
        location=OpenApiParameter.QUERY,
        required=False,
        description="Minimum event start date (YYYY-MM-DD).",
    ),
    OpenApiParameter(
        name="date_to",
        type=OpenApiTypes.DATE,
        location=OpenApiParameter.QUERY,
        required=False,
        description=(
            "Maximum event start date (YYYY-MM-DD). Must be on or after "
            "date_from."
        ),
    ),
    OpenApiParameter(
        name="status",
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        required=False,
        enum=list(Event.Status.values),
        description="Filter by event status.",
    ),
    OpenApiParameter(
        name="page",
        type=OpenApiTypes.INT,
        location=OpenApiParameter.QUERY,
        required=False,
        default=1,
        description="1-based page number (default 1).",
    ),
    OpenApiParameter(
        name="page_size",
        type=OpenApiTypes.INT,
        location=OpenApiParameter.QUERY,
        required=False,
        default=10,
        description="Number of events per page (default 10, maximum 50).",
    ),
]

_WEATHER_FORECAST_DAY_SCHEMA = {
    "type": "object",
    "properties": {
        "date": {"type": "string", "format": "date"},
        "weather_code": {"type": "integer"},
        "temperature_max_c": {"type": "number"},
        "temperature_min_c": {"type": "number"},
        "precipitation_probability_max_percent": {"type": "number"},
        "precipitation_sum_mm": {"type": "number"},
        "wind_speed_max_kmh": {"type": "number"},
        "wind_gusts_max_kmh": {"type": "number"},
        "uv_index_max": {"type": "number"},
    },
    "required": [
        "date",
        "weather_code",
        "temperature_max_c",
        "temperature_min_c",
        "precipitation_probability_max_percent",
        "precipitation_sum_mm",
        "wind_speed_max_kmh",
        "wind_gusts_max_kmh",
        "uv_index_max",
    ],
}

_WEATHER_RESPONSE_SCHEMA = {
    "oneOf": [
        {
            "type": "object",
            "properties": {
                "available": {"type": "boolean", "enum": [True]},
                "timezone": {"type": "string"},
                "forecast": {
                    "type": "array",
                    "items": _WEATHER_FORECAST_DAY_SCHEMA,
                },
                "attribution": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "url": {"type": "string", "format": "uri"},
                    },
                    "required": ["text", "url"],
                },
            },
            "required": [
                "available",
                "timezone",
                "forecast",
                "attribution",
            ],
        },
        {
            "type": "object",
            "properties": {
                "available": {"type": "boolean", "enum": [False]},
                "reason": {
                    "type": "string",
                    "enum": [
                        "INDOOR_EVENT",
                        "MISSING_COORDINATES",
                        "INVALID_COORDINATES",
                        "EVENT_NOT_ACTIVE",
                        "OUTSIDE_FORECAST_WINDOW",
                        "WEATHER_UNAVAILABLE",
                    ],
                },
            },
            "required": ["available", "reason"],
        },
    ],
}

_TICKET_SCAN_RESPONSE = inline_serializer(
    "TicketScanResponse",
    {
        "result": serializers.ChoiceField(
            choices=[
                (
                    TicketScanResult.ACCEPTED,
                    "Ticket accepted and marked as USED.",
                ),
                (
                    TicketScanResult.ALREADY_USED,
                    "Ticket was already used; first scan timestamp is preserved.",
                ),
                (
                    TicketScanResult.INVALID,
                    "Payload is malformed, has an invalid signature, or references a ticket not owned by this organizer.",
                ),
                (
                    TicketScanResult.CANCELLED,
                    "Ticket, reservation, or event is cancelled.",
                ),
            ]
        ),
    },
)


def _detail_error_response(description):
    return OpenApiResponse(
        description=description,
        response=_EVENT_ERROR_DETAIL,
    )


def _authentication_error_response(description):
    return OpenApiResponse(
        description=description,
        response=_EVENT_JWT_AUTH_ERROR_SCHEMA,
    )


def _validation_error_response(description):
    return OpenApiResponse(
        description=description,
        response=OpenApiTypes.OBJECT,
    )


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


@extend_schema(
    methods=["GET"],
    operation_id="events_list",
    tags=["Events"],
    summary="List visible events",
    description=(
        "List events visible to the authenticated user. STUDENT users see "
        "only PUBLISHED events; ORGANIZER users see PUBLISHED events plus "
        "events they organize. Results are ordered by start date and id."
    ),
    parameters=_EVENT_LIST_PARAMETERS,
    responses={
        200: _PAGINATED_EVENTS_RESPONSE,
        400: _validation_error_response(
            description=(
                "Invalid pagination, date, or status query parameter."
            )
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
    },
)
@extend_schema(
    methods=["POST"],
    operation_id="events_create",
    tags=["Events"],
    summary="Create an event",
    description=(
        "Create an event as the authenticated ORGANIZER. New events start "
        "in DRAFT status. Protected fields are rejected if supplied."
    ),
    request=EventCreateSerializer,
    responses={
        201: EventSerializer,
        400: _validation_error_response(
            description=(
                "Invalid event data or protected field supplied. Protected "
                "fields are organizer, status, id, created_at, and updated_at."
            )
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER."
        ),
    },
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


@extend_schema(
    methods=["GET"],
    operation_id="events_retrieve",
    tags=["Events"],
    summary="Retrieve an event",
    description=(
        "Retrieve a visible event. STUDENT users can retrieve PUBLISHED "
        "events; ORGANIZER users can also retrieve events they organize in "
        "any status."
    ),
    responses={
        200: EventSerializer,
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        404: _detail_error_response(
            "Event not found or not visible to the authenticated user."
        ),
    },
)
@extend_schema(
    methods=["PUT"],
    operation_id="events_update",
    tags=["Events"],
    summary="Update an event",
    description=(
        "Update an event owned by the authenticated ORGANIZER. Ownership "
        "and status cannot be changed, and protected fields are rejected. "
        "Optional fields omitted from the request are left unchanged."
    ),
    request=EventUpdateSerializer,
    responses={
        200: EventSerializer,
        400: _validation_error_response(
            description="Invalid event data or protected field supplied."
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER or does not own the "
            "event."
        ),
        404: _detail_error_response(
            "Event not found or not visible to the authenticated user."
        ),
    },
)
@extend_schema(
    methods=["PATCH"],
    operation_id="events_partial_update",
    tags=["Events"],
    summary="Partially update an event",
    description=(
        "Partially update an event owned by the authenticated ORGANIZER. "
        "Ownership and status cannot be changed, and protected fields are "
        "rejected."
    ),
    request=EventUpdateSerializer,
    responses={
        200: EventSerializer,
        400: _validation_error_response(
            description="Invalid event data or protected field supplied."
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER or does not own the "
            "event."
        ),
        404: _detail_error_response(
            "Event not found or not visible to the authenticated user."
        ),
    },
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


@extend_schema(
    operation_id="events_weather_retrieve",
    tags=["Events"],
    summary="Get weather availability for an event",
    description=(
        "Return weather availability for a visible event. Available forecasts "
        "include daily Open-Meteo values for up to seven local calendar days "
        "within the event range. Ineligible events (indoor, missing or invalid "
        "coordinates, cancelled or completed, or outside the forecast window) "
        "and provider failures return HTTP 200 with available=false and a "
        "reason."
    ),
    responses={
        200: OpenApiResponse(
            description=(
                "Weather forecast when available, otherwise an availability "
                "reason."
            ),
            response=_WEATHER_RESPONSE_SCHEMA,
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        404: _detail_error_response(
            "Event not found or not visible to the authenticated user."
        ),
    },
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


@extend_schema(
    operation_id="events_publish",
    tags=["Events"],
    summary="Publish a draft event",
    description=(
        "Transition a DRAFT event owned by the authenticated ORGANIZER to "
        "PUBLISHED."
    ),
    request=None,
    responses={
        200: EventSerializer,
        400: _detail_error_response(
            "Event is already PUBLISHED or cannot be published from its "
            "current status."
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER."
        ),
        404: _detail_error_response(
            "Event not found or not owned by the authenticated organizer."
        ),
    },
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


@extend_schema(
    operation_id="events_cancel",
    tags=["Events"],
    summary="Cancel an event",
    description=(
        "Cancel a DRAFT or PUBLISHED event owned by the authenticated "
        "ORGANIZER. Confirmed reservations are cancelled and valid tickets "
        "are invalidated."
    ),
    request=None,
    responses={
        200: EventSerializer,
        400: _detail_error_response(
            "Event is already CANCELLED or cannot be cancelled from its "
            "current status."
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER."
        ),
        404: _detail_error_response(
            "Event not found or not owned by the authenticated organizer."
        ),
    },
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


@extend_schema(
    operation_id="events_complete",
    tags=["Events"],
    summary="Complete an event",
    description=(
        "Transition a PUBLISHED event owned by the authenticated ORGANIZER "
        "to COMPLETED."
    ),
    request=None,
    responses={
        200: EventSerializer,
        400: _detail_error_response(
            "Event is already COMPLETED or cannot be completed from its "
            "current status."
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER."
        ),
        404: _detail_error_response(
            "Event not found or not owned by the authenticated organizer."
        ),
    },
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


@extend_schema(
    operation_id="events_delete",
    tags=["Events"],
    summary="Delete a draft event",
    description=(
        "Delete a DRAFT event owned by the authenticated ORGANIZER. "
        "Non-draft events cannot be deleted."
    ),
    request=None,
    responses={
        204: OpenApiResponse(description="Event deleted; no response body."),
        400: _detail_error_response(
            "Event is not in DRAFT status and cannot be deleted."
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER."
        ),
        404: _detail_error_response(
            "Event not found or not owned by the authenticated organizer."
        ),
    },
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


@extend_schema(
    methods=["GET"],
    operation_id="events_categories_list",
    tags=["Ticket categories"],
    summary="List ticket categories for an event",
    description=(
        "List free ticket categories for a visible event, ordered by "
        "category_type and id."
    ),
    responses={
        200: TicketCategorySerializer(many=True),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        404: _detail_error_response(
            "Event not found or not visible to the authenticated user."
        ),
    },
)
@extend_schema(
    methods=["POST"],
    operation_id="events_categories_create",
    tags=["Ticket categories"],
    summary="Create a ticket category",
    description=(
        "Create a free ticket category for an event owned by the "
        "authenticated ORGANIZER. Only one category of each type is allowed "
        "per event. Protected fields are rejected if supplied."
    ),
    request=TicketCategoryCreateSerializer,
    responses={
        201: TicketCategorySerializer,
        400: _validation_error_response(
            description=(
                "Invalid category data, duplicate category type, or "
                "protected field supplied."
            )
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER."
        ),
        404: _detail_error_response(
            "Event not found or not owned by the authenticated organizer."
        ),
    },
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


@extend_schema(
    methods=["GET"],
    operation_id="events_categories_retrieve",
    tags=["Ticket categories"],
    summary="Retrieve a ticket category",
    description=(
        "Retrieve a ticket category belonging to a visible event."
    ),
    responses={
        200: TicketCategorySerializer,
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        404: _detail_error_response(
            "Event or ticket category not found or not visible to the "
            "authenticated user."
        ),
    },
)
@extend_schema(
    methods=["PATCH"],
    operation_id="events_categories_partial_update",
    tags=["Ticket categories"],
    summary="Partially update a ticket category",
    description=(
        "Update category_type or total_quota of a category on an event "
        "owned by the authenticated ORGANIZER. Total quota cannot be reduced "
        "below the number of confirmed reservations. Protected fields are "
        "rejected if supplied."
    ),
    request=TicketCategoryUpdateSerializer,
    responses={
        200: TicketCategorySerializer,
        400: _validation_error_response(
            description=(
                "Invalid category data, duplicate category type, quota below "
                "confirmed reservations, or protected field supplied."
            )
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER."
        ),
        404: _detail_error_response(
            "Event or ticket category not found, or the event is not owned "
            "by the authenticated organizer."
        ),
    },
)
@extend_schema(
    methods=["DELETE"],
    operation_id="events_categories_delete",
    tags=["Ticket categories"],
    summary="Delete a ticket category",
    description=(
        "Delete a ticket category from an event owned by the authenticated "
        "ORGANIZER. A category referenced by existing reservations cannot "
        "be deleted."
    ),
    request=None,
    responses={
        204: OpenApiResponse(
            description="Ticket category deleted; no response body."
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an ORGANIZER."
        ),
        404: _detail_error_response(
            "Event or ticket category not found, or the event is not owned "
            "by the authenticated organizer."
        ),
        409: _detail_error_response(
            "Ticket category is referenced by existing reservations and "
            "cannot be deleted."
        ),
    },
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
            try:
                category.delete()
            except ProtectedError:
                return Response(
                    {
                        "detail": (
                            "This ticket category cannot be deleted because "
                            "it is referenced by existing reservations."
                        )
                    },
                    status=status.HTTP_409_CONFLICT,
                )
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


@extend_schema(
    operation_id="events_reservations_create",
    tags=["Reservations"],
    summary="Create a reservation",
    description=(
        "Create a free reservation and issue one ticket for the "
        "authenticated STUDENT. The event must be PUBLISHED and open for "
        "reservations, and the category must belong to the event with "
        "remaining quota. A student may have only one active reservation "
        "per event. Protected and unknown fields are rejected."
    ),
    request=ReservationCreateSerializer,
    responses={
        201: ReservationSerializer,
        400: _validation_error_response(
            description=(
                "Invalid request data (including an unknown category_id), or "
                "a reservation business-rule validation error such as an "
                "unpublished event, closed registration, or a category that "
                "does not belong to the event."
            )
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an active STUDENT."
        ),
        404: _detail_error_response(
            "Event not found, or the ticket category no longer exists."
        ),
        409: _detail_error_response(
            "The student already has an active reservation for this event, "
            "or the category has no remaining quota."
        ),
    },
)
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


@extend_schema(
    operation_id="reservations_list",
    tags=["Reservations"],
    summary="List the authenticated student's reservations",
    description=(
        "List the authenticated STUDENT's reservations, newest first."
    ),
    responses={
        200: ReservationSerializer(many=True),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an active STUDENT."
        ),
    },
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


@extend_schema(
    operation_id="reservations_retrieve",
    tags=["Reservations"],
    summary="Retrieve a reservation",
    description=(
        "Retrieve one of the authenticated STUDENT's reservations."
    ),
    responses={
        200: ReservationSerializer,
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an active STUDENT."
        ),
        404: _detail_error_response(
            "Reservation not found or not owned by the authenticated student."
        ),
    },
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


@extend_schema(
    operation_id="reservations_ticket_retrieve",
    tags=["Reservations"],
    summary="Retrieve a reservation's ticket and QR payload",
    description=(
        "Retrieve the single ticket for one of the authenticated STUDENT's "
        "reservations. qr_payload is a signed "
        "`<uuid>.<64-character HMAC-SHA256 hex>` value when the ticket is "
        "VALID or USED, the reservation is CONFIRMED, and the event is not "
        "CANCELLED; otherwise qr_payload is null. The signing secret is "
        "never exposed."
    ),
    responses={
        200: ReservationTicketSerializer,
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an active STUDENT."
        ),
        404: _detail_error_response(
            "Reservation not found, not owned by the authenticated student, "
            "or has no ticket."
        ),
    },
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


@extend_schema(
    operation_id="reservations_cancel",
    tags=["Reservations"],
    summary="Cancel a reservation",
    description=(
        "Cancel a CONFIRMED reservation owned by the authenticated STUDENT. "
        "Any VALID ticket for the reservation is invalidated."
    ),
    request=None,
    responses={
        200: ReservationSerializer,
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an active STUDENT or does not "
            "own the reservation."
        ),
        404: _detail_error_response("Reservation not found."),
        409: _detail_error_response(
            "Reservation is not CONFIRMED or changed concurrently, so it "
            "cannot be cancelled."
        ),
    },
)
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


@extend_schema(
    operation_id="tickets_scan",
    tags=["Tickets"],
    summary="Scan a signed QR ticket",
    description=(
        "Validate and consume a signed QR ticket as an active ORGANIZER. "
        "ACCEPTED marks a VALID ticket as USED; ALREADY_USED leaves the "
        "first scan timestamp unchanged; CANCELLED means the ticket, "
        "reservation, or event is cancelled; INVALID means the payload is "
        "malformed, has an invalid signature, or does not reference a ticket "
        "owned by the event of the authenticated organizer. Invalid and "
        "already-used scans do not modify ticket state."
    ),
    request=TicketScanSerializer,
    responses={
        200: _TICKET_SCAN_RESPONSE,
        400: _validation_error_response(
            description=(
                "Missing, blank, or non-string qr_payload, or malformed JSON."
            )
        ),
        401: _authentication_error_response(
            "Authentication credentials were not provided or are invalid."
        ),
        403: _detail_error_response(
            "The authenticated user is not an active ORGANIZER."
        ),
    },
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
