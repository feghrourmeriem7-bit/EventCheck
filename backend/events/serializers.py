from collections.abc import Mapping
from copy import copy

from django.core.exceptions import (
    NON_FIELD_ERRORS,
    ValidationError as DjangoValidationError,
)
from rest_framework import serializers

from .models import Event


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


def _reject_protected_fields(initial_data):
    """Reject client submissions that explicitly contain protected fields."""
    if not isinstance(initial_data, Mapping):
        return
    errors = {
        field: ["This field is read-only."]
        for field in _PROTECTED_EVENT_FIELDS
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
