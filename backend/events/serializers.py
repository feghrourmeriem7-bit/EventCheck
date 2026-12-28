from collections.abc import Mapping
from copy import copy

from django.core.exceptions import (
    NON_FIELD_ERRORS,
    ValidationError as DjangoValidationError,
)
from django.db import IntegrityError, transaction
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .models import Event, Reservation, Ticket, TicketCategory
from .services import confirmed_reservation_count
from .ticket_services import get_presentable_ticket_qr_payload


_EDITABLE_EVENT_FIELDS = (
    "title",
    "description",
    "location",
    "address",
    "city",
    "country",
    "latitude",
    "longitude",
    "image_url",
    "start_date",
    "end_date",
    "registration_deadline",
    "is_outdoor",
)

_PROTECTED_EVENT_FIELDS = (
    "organizer",
    "status",
    "id",
    "created_at",
    "updated_at",
)

_TICKET_CATEGORY_FIELDS = (
    "category_type",
    "total_quota",
)

_PROTECTED_TICKET_CATEGORY_FIELDS = (
    "id",
    "event",
    "created_at",
    "updated_at",
)

_DUPLICATE_CATEGORY_MESSAGE = (
    "A ticket category of this type already exists for this event."
)

_PROTECTED_RESERVATION_CREATE_FIELDS = (
    "id",
    "student",
    "student_id",
    "event",
    "event_id",
    "category",
    "status",
    "created_at",
    "updated_at",
    "cancelled_at",
)


def _reject_protected_fields(
    initial_data,
    protected_fields=_PROTECTED_EVENT_FIELDS,
):
    """Reject client submissions that explicitly contain protected fields."""
    if not isinstance(initial_data, Mapping):
        return
    errors = {
        field: ["This field is read-only."]
        for field in protected_fields
        if field in initial_data
    }
    if errors:
        raise serializers.ValidationError(errors)


def _to_drf_validation_error(exc):
    """Convert a Django ValidationError into a DRF ValidationError."""
    detail = {}
    if hasattr(exc, "message_dict"):
        for field, messages in exc.message_dict.items():
            key = "non_field_errors" if field == NON_FIELD_ERRORS else field
            detail[key] = list(messages)
    else:
        detail["non_field_errors"] = list(exc.messages)
    return serializers.ValidationError(detail)


def _validate_event_model(event):
    try:
        event.full_clean()
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc) from exc


class EventSerializer(serializers.ModelSerializer):
    """Read-only serializer for safely representing an event."""

    class Meta:
        model = Event
        fields = (
            "id",
            "organizer",
            "title",
            "description",
            "location",
            "address",
            "city",
            "country",
            "latitude",
            "longitude",
            "image_url",
            "start_date",
            "end_date",
            "registration_deadline",
            "is_outdoor",
            "status",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class EventCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating an event as the authenticated ORGANIZER."""

    class Meta:
        model = Event
        fields = _EDITABLE_EVENT_FIELDS

    def _get_request_user(self):
        context = self.context or {}
        request = context.get("request")
        user = getattr(request, "user", None)
        if (
            user is None
            or not getattr(user, "is_authenticated", False)
            or not getattr(user, "is_active", False)
            or getattr(user, "pk", None) is None
        ):
            raise serializers.ValidationError(
                {"organizer": "An authenticated ORGANIZER user is required."}
            )
        return user

    def validate(self, attrs):
        _reject_protected_fields(self.initial_data)
        organizer = self._get_request_user()
        _validate_event_model(Event(organizer=organizer, **attrs))
        return attrs

    def create(self, validated_data):
        organizer = self._get_request_user()
        event = Event(organizer=organizer, **validated_data)
        _validate_event_model(event)
        event.save()
        return event


class EventUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating an existing event without changing ownership or status."""

    class Meta:
        model = Event
        fields = _EDITABLE_EVENT_FIELDS

    def validate(self, attrs):
        _reject_protected_fields(self.initial_data)
        if self.instance is None:
            raise serializers.ValidationError(
                {"non_field_errors": ["An existing event is required."]}
            )
        candidate = copy(self.instance)
        for field, value in attrs.items():
            setattr(candidate, field, value)
        _validate_event_model(candidate)
        return attrs

    def update(self, instance, validated_data):
        candidate = copy(instance)
        for field, value in validated_data.items():
            setattr(candidate, field, value)
        _validate_event_model(candidate)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()
        return instance


def _validate_ticket_category_model(category):
    try:
        category.full_clean()
    except DjangoValidationError as exc:
        raise _to_drf_validation_error(exc) from exc


def _validate_unique_ticket_category_type(
    event,
    category_type,
    exclude_pk=None,
):
    queryset = TicketCategory.objects.filter(
        event=event,
        category_type=category_type,
    )
    if exclude_pk is not None:
        queryset = queryset.exclude(pk=exclude_pk)
    if queryset.exists():
        raise serializers.ValidationError(
            {"category_type": [_DUPLICATE_CATEGORY_MESSAGE]}
        )


def _save_ticket_category(category):
    try:
        with transaction.atomic():
            category.save()
    except IntegrityError as exc:
        raise serializers.ValidationError(
            {"category_type": [_DUPLICATE_CATEGORY_MESSAGE]}
        ) from exc


def _get_context_event(serializer):
    event = (serializer.context or {}).get("event")
    if not isinstance(event, Event) or event.pk is None:
        raise serializers.ValidationError(
            {"event": ["A saved event is required in serializer context."]}
        )
    return event


class TicketCategorySerializer(serializers.ModelSerializer):
    """Read-only serializer for safely representing a ticket category."""

    class Meta:
        model = TicketCategory
        fields = (
            "id",
            "event",
            "category_type",
            "total_quota",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class TicketCategoryCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating a category on an event from serializer context."""

    class Meta:
        model = TicketCategory
        fields = _TICKET_CATEGORY_FIELDS

    def to_internal_value(self, data):
        _reject_protected_fields(data, _PROTECTED_TICKET_CATEGORY_FIELDS)
        return super().to_internal_value(data)

    def validate(self, attrs):
        event = _get_context_event(self)
        _validate_unique_ticket_category_type(
            event,
            attrs["category_type"],
        )
        _validate_ticket_category_model(
            TicketCategory(event=event, **attrs)
        )
        return attrs

    def create(self, validated_data):
        event = _get_context_event(self)
        category = TicketCategory(event=event, **validated_data)
        _validate_ticket_category_model(category)
        _save_ticket_category(category)
        return category


class TicketCategoryUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating a ticket category without changing its event."""

    class Meta:
        model = TicketCategory
        fields = _TICKET_CATEGORY_FIELDS

    def to_internal_value(self, data):
        _reject_protected_fields(data, _PROTECTED_TICKET_CATEGORY_FIELDS)
        return super().to_internal_value(data)

    def validate(self, attrs):
        if self.instance is None:
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        "An existing ticket category is required."
                    ]
                }
            )
        event = _get_context_event(self)
        if self.instance.event_id != event.pk:
            raise serializers.ValidationError(
                {"event": ["Ticket category does not belong to this event."]}
            )
        category_type = attrs.get(
            "category_type",
            self.instance.category_type,
        )
        _validate_unique_ticket_category_type(
            event,
            category_type,
            exclude_pk=self.instance.pk,
        )
        candidate = copy(self.instance)
        candidate.event = event
        for field, value in attrs.items():
            setattr(candidate, field, value)
        _validate_ticket_category_model(candidate)
        new_total_quota = attrs.get(
            "total_quota",
            self.instance.total_quota,
        )
        confirmed_count = confirmed_reservation_count(self.instance)
        if new_total_quota < confirmed_count:
            raise serializers.ValidationError(
                {
                    "total_quota": [
                        "Total quota cannot be lower than the number of "
                        "confirmed reservations."
                    ]
                }
            )
        return attrs

    def update(self, instance, validated_data):
        candidate = copy(instance)
        candidate.event = _get_context_event(self)
        for field, value in validated_data.items():
            setattr(candidate, field, value)
        _validate_ticket_category_model(candidate)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        _save_ticket_category(instance)
        return instance


class ReservationEventSerializer(serializers.ModelSerializer):
    """Compact read-only representation of a reservation's event."""

    class Meta:
        model = Event
        fields = (
            "id",
            "title",
            "location",
            "start_date",
            "end_date",
            "status",
        )
        read_only_fields = fields


class ReservationCategorySerializer(serializers.ModelSerializer):
    """Compact read-only representation of a reservation's category."""

    class Meta:
        model = TicketCategory
        fields = (
            "id",
            "category_type",
            "total_quota",
        )
        read_only_fields = fields


class ReservationSerializer(serializers.ModelSerializer):
    """Read-only serializer for safely representing a reservation."""

    event = ReservationEventSerializer(read_only=True)
    category = ReservationCategorySerializer(read_only=True)

    class Meta:
        model = Reservation
        fields = (
            "id",
            "event",
            "category",
            "status",
            "created_at",
            "updated_at",
            "cancelled_at",
        )
        read_only_fields = fields


class ReservationTicketSerializer(serializers.ModelSerializer):
    """Read-only ticket representation with a safe, conditional QR payload."""

    reservation_id = serializers.IntegerField(read_only=True)
    qr_payload = serializers.SerializerMethodField()

    class Meta:
        model = Ticket
        fields = (
            "reservation_id",
            "public_id",
            "status",
            "created_at",
            "used_at",
            "qr_payload",
        )
        read_only_fields = fields

    @extend_schema_field(
        {
            "type": "string",
            "nullable": True,
            "description": (
                "Signed `<uuid>.<64-char HMAC-SHA256 hex>` QR payload when "
                "the ticket is presentable; null for cancelled tickets, "
                "cancelled reservations, or cancelled events."
            ),
        }
    )
    def get_qr_payload(self, ticket):
        reservation = (self.context or {}).get("reservation")
        if reservation is None:
            return None
        return get_presentable_ticket_qr_payload(ticket, reservation)


class ReservationCreateSerializer(serializers.Serializer):
    """Validate a reservation creation request accepting only category_id."""

    category_id = serializers.IntegerField(min_value=1, write_only=True)

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            errors = {}
            for field in data:
                if field == "category_id":
                    continue
                if field in _PROTECTED_RESERVATION_CREATE_FIELDS:
                    errors[field] = ["This field is read-only."]
                else:
                    errors[field] = ["Unknown field."]
            if errors:
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)

    def validate_category_id(self, value):
        if not TicketCategory.objects.filter(pk=value).exists():
            raise serializers.ValidationError("Selected category does not exist.")
        return value


class TicketScanSerializer(serializers.Serializer):
    """Validate a ticket QR scan request containing one signed payload."""

    qr_payload = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        allow_blank=False,
    )

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            if "qr_payload" not in data:
                raise serializers.ValidationError(
                    {"qr_payload": ["This field is required."]}
                )
            qr_payload = data["qr_payload"]
            if not isinstance(qr_payload, str):
                raise serializers.ValidationError(
                    {"qr_payload": ["Not a valid string."]}
                )
            if not qr_payload.strip():
                raise serializers.ValidationError(
                    {"qr_payload": ["This field may not be blank."]}
                )
        return super().to_internal_value(data)
