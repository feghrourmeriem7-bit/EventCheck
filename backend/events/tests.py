import hashlib
import hmac
import json
import socket
import uuid
from datetime import (
    date,
    datetime,
    time,
    timedelta,
    timezone as datetime_timezone,
)
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.exceptions import (
    FieldDoesNotExist,
    ImproperlyConfigured,
    ValidationError,
)
from django.db import IntegrityError, models, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from users.models import User

from .admin import (
    EventAdmin,
    ReservationAdmin,
    TicketAdmin,
    TicketCategoryAdmin,
    TicketCategoryInline,
)
from .models import Event, Reservation, Ticket, TicketCategory
from .serializers import (
    EventCreateSerializer,
    EventSerializer,
    EventUpdateSerializer,
    ReservationCreateSerializer,
    ReservationSerializer,
)
from .services import (
    ReservationConflictError,
    ReservationNotFoundError,
    ReservationPermissionError,
    ReservationValidationError,
    cancel_reservation,
    create_reservation,
)
from .ticket_services import (
    TicketIssuanceError,
    TicketScanPermissionError,
    TicketScanResult,
    generate_ticket_qr_payload,
    issue_ticket,
    scan_ticket,
    verify_ticket_qr_payload,
)
from . import weather_services
from .weather_services import (
    ATTRIBUTION,
    DAILY_FIELDS,
    MAX_RESPONSE_BYTES,
    OPEN_METEO_CACHE_KEY_PREFIX,
    OPEN_METEO_CACHE_TTL_SECONDS,
    OPEN_METEO_FORECAST_URL,
    get_event_weather,
)


class EventModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def make_event(self, **overrides):
        data = {
            "organizer": self.organizer,
            "title": "Campus Music Night",
            "location": "Main Hall",
            "start_date": self.start,
            "end_date": self.end,
        }
        data.update(overrides)
        return Event(**data)

    def test_create_event(self):
        event = self.make_event()
        event.full_clean()
        event.save()
        event.refresh_from_db()

        self.assertIsNotNone(event.pk)
        self.assertEqual(event.organizer, self.organizer)
        self.assertEqual(event.title, "Campus Music Night")
        self.assertEqual(event.location, "Main Hall")
        self.assertEqual(event.start_date, self.start)
        self.assertEqual(event.end_date, self.end)
        self.assertEqual(event.status, Event.Status.DRAFT)
        self.assertFalse(event.is_outdoor)
        self.assertIsNotNone(event.created_at)
        self.assertIsNotNone(event.updated_at)

    def test_optional_fields_can_be_provided(self):
        deadline = self.start - timedelta(days=1)
        event = self.make_event(
            description="An evening of live music.",
            address="12 University Road",
            city="Algiers",
            country="Algeria",
            latitude=Decimal("36.753800"),
            longitude=Decimal("3.058800"),
            image_url="https://example.com/event.jpg",
            registration_deadline=deadline,
            is_outdoor=True,
        )
        event.full_clean()
        event.save()
        event.refresh_from_db()

        self.assertEqual(event.description, "An evening of live music.")
        self.assertEqual(event.address, "12 University Road")
        self.assertEqual(event.city, "Algiers")
        self.assertEqual(event.country, "Algeria")
        self.assertEqual(event.latitude, Decimal("36.753800"))
        self.assertEqual(event.longitude, Decimal("3.058800"))
        self.assertEqual(event.image_url, "https://example.com/event.jpg")
        self.assertEqual(event.registration_deadline, deadline)
        self.assertTrue(event.is_outdoor)

    def test_optional_fields_have_expected_defaults(self):
        event = self.make_event()
        event.full_clean()
        event.save()
        event.refresh_from_db()

        self.assertEqual(event.description, "")
        self.assertEqual(event.address, "")
        self.assertEqual(event.city, "")
        self.assertEqual(event.country, "")
        self.assertIsNone(event.latitude)
        self.assertIsNone(event.longitude)
        self.assertEqual(event.image_url, "")
        self.assertIsNone(event.registration_deadline)
        self.assertFalse(event.is_outdoor)

    def test_required_fields_are_enforced(self):
        required_fields = [
            "organizer",
            "title",
            "location",
            "start_date",
            "end_date",
        ]
        values = {
            "organizer": self.organizer,
            "title": "Campus Music Night",
            "location": "Main Hall",
            "start_date": self.start,
            "end_date": self.end,
        }
        for field_name in required_fields:
            with self.subTest(field=field_name):
                data = dict(values)
                if field_name in {"start_date", "end_date"}:
                    data[field_name] = None
                elif field_name == "organizer":
                    data[field_name] = None
                else:
                    data[field_name] = ""
                event = Event(**data)
                with self.assertRaises(ValidationError) as context:
                    event.full_clean()
                self.assertIn(field_name, context.exception.message_dict)

    def test_status_choices_are_defined(self):
        self.assertEqual(
            list(Event.Status.values),
            ["DRAFT", "PUBLISHED", "CANCELLED", "COMPLETED"],
        )

    def test_every_status_choice_can_be_saved(self):
        for status in Event.Status.values:
            with self.subTest(status=status):
                event = self.make_event(status=status)
                event.full_clean()
                event.save()
                event.refresh_from_db()
                self.assertEqual(event.status, status)

    def test_default_status_is_draft(self):
        event = self.make_event()
        event.full_clean()
        event.save()
        self.assertEqual(event.status, Event.Status.DRAFT)

    def test_invalid_status_is_rejected(self):
        event = self.make_event(status="INVALID")
        with self.assertRaises(ValidationError) as context:
            event.full_clean()
        self.assertIn("status", context.exception.message_dict)

    def test_organizer_relationship_and_related_name(self):
        event = self.make_event()
        event.full_clean()
        event.save()

        self.assertEqual(event.organizer, self.organizer)
        self.assertEqual(list(self.organizer.events.all()), [event])
        self.assertEqual(event.organizer.events.get(pk=event.pk), event)

    def test_student_cannot_be_organizer(self):
        event = self.make_event(organizer=self.student)
        with self.assertRaises(ValidationError) as context:
            event.full_clean()
        self.assertIn("organizer", context.exception.message_dict)
        self.assertIn(
            "ORGANIZER",
            " ".join(context.exception.message_dict["organizer"]),
        )

    def test_end_date_must_be_after_start_date(self):
        invalid_end_dates = [
            self.start - timedelta(seconds=1),
            self.start,
        ]
        for end_date in invalid_end_dates:
            with self.subTest(end_date=end_date):
                event = self.make_event(end_date=end_date)
                with self.assertRaises(ValidationError) as context:
                    event.full_clean()
                self.assertIn("end_date", context.exception.message_dict)

    def test_end_date_later_than_start_date_is_valid(self):
        event = self.make_event(end_date=self.start + timedelta(minutes=1))
        event.full_clean()

    def test_registration_deadline_must_not_be_after_start_date(self):
        event = self.make_event(
            registration_deadline=self.start + timedelta(seconds=1)
        )
        with self.assertRaises(ValidationError) as context:
            event.full_clean()
        self.assertIn("registration_deadline", context.exception.message_dict)

    def test_registration_deadline_before_or_equal_to_start_date_is_valid(self):
        valid_deadlines = [
            None,
            self.start - timedelta(days=1),
            self.start,
        ]
        for deadline in valid_deadlines:
            with self.subTest(deadline=deadline):
                event = self.make_event(registration_deadline=deadline)
                event.full_clean()

    def test_protect_prevents_deleting_organizer_with_events(self):
        event = self.make_event()
        event.full_clean()
        event.save()

        with self.assertRaises(ProtectedError):
            self.organizer.delete()

        self.assertTrue(User.objects.filter(pk=self.organizer.pk).exists())
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())

    def test_outdoor_and_indoor_events(self):
        indoor_event = self.make_event(
            title="Indoor Workshop",
            is_outdoor=False,
        )
        outdoor_event = self.make_event(
            title="Outdoor Festival",
            is_outdoor=True,
        )
        for event in (indoor_event, outdoor_event):
            event.full_clean()
            event.save()
            event.refresh_from_db()

        self.assertFalse(indoor_event.is_outdoor)
        self.assertTrue(outdoor_event.is_outdoor)

    def test_string_representation(self):
        event = self.make_event(title="Graduation Ceremony")
        self.assertEqual(str(event), "Graduation Ceremony")

    def test_expected_fields_and_field_types(self):
        self.assertIsInstance(
            Event._meta.get_field("id"),
            models.BigAutoField,
        )
        self.assertTrue(Event._meta.get_field("id").primary_key)
        self.assertIsInstance(
            Event._meta.get_field("organizer"),
            models.ForeignKey,
        )
        self.assertIs(
            Event._meta.get_field("organizer").remote_field.on_delete,
            models.PROTECT,
        )
        self.assertEqual(
            Event._meta.get_field("organizer").remote_field.related_name,
            "events",
        )
        max_lengths = {
            "title": 255,
            "location": 255,
            "address": 255,
            "city": 100,
            "country": 100,
            "image_url": 500,
            "status": 20,
        }
        for field_name, max_length in max_lengths.items():
            with self.subTest(field=field_name):
                self.assertEqual(
                    Event._meta.get_field(field_name).max_length,
                    max_length,
                )
        for field_name in ("latitude", "longitude"):
            with self.subTest(field=field_name):
                field = Event._meta.get_field(field_name)
                self.assertIsInstance(field, models.DecimalField)
                self.assertEqual(field.max_digits, 9)
                self.assertEqual(field.decimal_places, 6)
                self.assertTrue(field.null)
                self.assertTrue(field.blank)

    def test_expected_indexes_exist(self):
        indexed_fields = {
            tuple(index.fields)
            for index in Event._meta.indexes
        }
        self.assertIn(("organizer",), indexed_fields)
        self.assertIn(("status",), indexed_fields)
        self.assertIn(("start_date",), indexed_fields)


class EventAdminTests(TestCase):
    def test_event_is_registered_with_expected_admin_configuration(self):
        model_admin = admin.site._registry[Event]
        self.assertIsInstance(model_admin, EventAdmin)
        self.assertEqual(
            model_admin.list_display,
            (
                "title",
                "organizer",
                "start_date",
                "end_date",
                "status",
                "is_outdoor",
            ),
        )
        self.assertEqual(model_admin.list_filter, ("status", "is_outdoor"))
        self.assertEqual(
            model_admin.search_fields,
            ("title", "location", "city", "organizer__email"),
        )
        self.assertEqual(model_admin.date_hierarchy, "start_date")


class EventSerializerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="serializer-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="serializer-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def make_event_data(self, **overrides):
        data = {
            "title": "Campus Music Night",
            "location": "Main Hall",
            "start_date": self.start,
            "end_date": self.end,
        }
        data.update(overrides)
        return data

    def create_saved_event(self, **overrides):
        data = self.make_event_data(**overrides)
        event = Event(organizer=self.organizer, **data)
        event.full_clean()
        event.save()
        return event

    def request_context(self, user):
        return {"request": SimpleNamespace(user=user)}

    def test_event_representation(self):
        event = self.create_saved_event(
            description="An evening of live music.",
            address="12 University Road",
            city="Algiers",
            country="Algeria",
            latitude=Decimal("36.753800"),
            longitude=Decimal("3.058800"),
            image_url="https://example.com/event.jpg",
            is_outdoor=True,
        )
        data = EventSerializer(event).data

        self.assertEqual(
            set(data.keys()),
            {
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
            },
        )
        self.assertEqual(data["id"], event.id)
        self.assertEqual(data["organizer"], self.organizer.id)
        self.assertEqual(data["title"], "Campus Music Night")
        self.assertEqual(data["description"], "An evening of live music.")
        self.assertEqual(data["location"], "Main Hall")
        self.assertEqual(data["address"], "12 University Road")
        self.assertEqual(data["city"], "Algiers")
        self.assertEqual(data["country"], "Algeria")
        self.assertEqual(Decimal(data["latitude"]), Decimal("36.753800"))
        self.assertEqual(Decimal(data["longitude"]), Decimal("3.058800"))
        self.assertEqual(data["image_url"], "https://example.com/event.jpg")
        self.assertEqual(data["status"], Event.Status.DRAFT)
        self.assertTrue(data["is_outdoor"])
        self.assertIsNotNone(data["created_at"])
        self.assertIsNotNone(data["updated_at"])

    def test_protected_fields_are_read_only(self):
        serializer = EventSerializer()
        for field_name in (
            "id",
            "organizer",
            "status",
            "created_at",
            "updated_at",
        ):
            with self.subTest(field=field_name):
                self.assertTrue(serializer.fields[field_name].read_only)

    def test_no_sensitive_user_information_is_exposed(self):
        event = self.create_saved_event()
        data = EventSerializer(event).data
        for forbidden_key in (
            "password",
            "email",
            "is_staff",
            "is_superuser",
            "groups",
            "user_permissions",
        ):
            with self.subTest(key=forbidden_key):
                self.assertNotIn(forbidden_key, data)
        self.assertIsInstance(data["organizer"], int)


class EventCreateSerializerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="create-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="create-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="create-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def make_event_data(self, **overrides):
        data = {
            "title": "Campus Music Night",
            "location": "Main Hall",
            "start_date": self.start,
            "end_date": self.end,
        }
        data.update(overrides)
        return data

    def request_context(self, user):
        return {"request": SimpleNamespace(user=user)}

    def test_organizer_can_create_event_with_optional_fields(self):
        deadline = self.start - timedelta(days=1)
        serializer = EventCreateSerializer(
            data=self.make_event_data(
                description="An evening of live music.",
                address="12 University Road",
                city="Algiers",
                country="Algeria",
                latitude=Decimal("36.753800"),
                longitude=Decimal("3.058800"),
                image_url="https://example.com/event.jpg",
                registration_deadline=deadline,
                is_outdoor=True,
            ),
            context=self.request_context(self.organizer),
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        event = serializer.save()

        self.assertIsNotNone(event.pk)
        self.assertEqual(event.organizer, self.organizer)
        self.assertEqual(event.status, Event.Status.DRAFT)
        self.assertEqual(event.title, "Campus Music Night")
        self.assertEqual(event.description, "An evening of live music.")
        self.assertEqual(event.address, "12 University Road")
        self.assertEqual(event.city, "Algiers")
        self.assertEqual(event.country, "Algeria")
        self.assertEqual(event.latitude, Decimal("36.753800"))
        self.assertEqual(event.longitude, Decimal("3.058800"))
        self.assertEqual(event.image_url, "https://example.com/event.jpg")
        self.assertEqual(event.registration_deadline, deadline)
        self.assertTrue(event.is_outdoor)

    def test_optional_fields_default_when_omitted(self):
        serializer = EventCreateSerializer(
            data=self.make_event_data(),
            context=self.request_context(self.organizer),
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        event = serializer.save()

        self.assertEqual(event.description, "")
        self.assertEqual(event.address, "")
        self.assertEqual(event.city, "")
        self.assertEqual(event.country, "")
        self.assertIsNone(event.latitude)
        self.assertIsNone(event.longitude)
        self.assertEqual(event.image_url, "")
        self.assertIsNone(event.registration_deadline)
        self.assertFalse(event.is_outdoor)

    def test_organizer_is_assigned_from_request_context(self):
        serializer = EventCreateSerializer(
            data=self.make_event_data(),
            context=self.request_context(self.organizer),
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        event = serializer.save()
        self.assertEqual(event.organizer, self.organizer)

    def test_client_cannot_choose_another_organizer(self):
        serializer = EventCreateSerializer(
            data=self.make_event_data(organizer=self.other_organizer.id),
            context=self.request_context(self.organizer),
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("organizer", serializer.errors)
        self.assertEqual(Event.objects.count(), 0)

    def test_client_cannot_set_status(self):
        serializer = EventCreateSerializer(
            data=self.make_event_data(status=Event.Status.PUBLISHED),
            context=self.request_context(self.organizer),
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("status", serializer.errors)
        self.assertEqual(Event.objects.count(), 0)

    def test_client_cannot_set_protected_fields(self):
        serializer = EventCreateSerializer(
            data=self.make_event_data(
                id=999999,
                created_at="2000-01-01T00:00:00Z",
                updated_at="2000-01-01T00:00:00Z",
            ),
            context=self.request_context(self.organizer),
        )
        self.assertFalse(serializer.is_valid())
        for field_name in ("id", "created_at", "updated_at"):
            with self.subTest(field=field_name):
                self.assertIn(field_name, serializer.errors)
        self.assertEqual(Event.objects.count(), 0)

    def test_all_protected_fields_are_rejected_with_field_errors(self):
        serializer = EventCreateSerializer(
            data=self.make_event_data(
                organizer=self.other_organizer.id,
                status=Event.Status.PUBLISHED,
                id=999999,
                created_at="2000-01-01T00:00:00Z",
                updated_at="2000-01-01T00:00:00Z",
            ),
            context=self.request_context(self.organizer),
        )
        self.assertFalse(serializer.is_valid())
        for field_name in (
            "organizer",
            "status",
            "id",
            "created_at",
            "updated_at",
        ):
            with self.subTest(field=field_name):
                self.assertIn(field_name, serializer.errors)
                self.assertEqual(
                    serializer.errors[field_name],
                    ["This field is read-only."],
                )
        self.assertEqual(Event.objects.count(), 0)

    def test_missing_or_unauthenticated_context_is_rejected(self):
        cases = [
            ("no context", None),
            ("empty context", {}),
            (
                "no request user",
                {"request": SimpleNamespace(user=None)},
            ),
            (
                "anonymous user",
                self.request_context(AnonymousUser()),
            ),
        ]
        for label, context in cases:
            with self.subTest(case=label):
                serializer = EventCreateSerializer(
                    data=self.make_event_data(),
                    context=context,
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn("organizer", serializer.errors)
        self.assertEqual(Event.objects.count(), 0)

    def test_student_cannot_create_event(self):
        serializer = EventCreateSerializer(
            data=self.make_event_data(),
            context=self.request_context(self.student),
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("organizer", serializer.errors)
        self.assertEqual(Event.objects.count(), 0)

    def test_invalid_dates_are_rejected(self):
        invalid_end_dates = [
            self.start - timedelta(seconds=1),
            self.start,
        ]
        for end_date in invalid_end_dates:
            with self.subTest(end_date=end_date):
                serializer = EventCreateSerializer(
                    data=self.make_event_data(end_date=end_date),
                    context=self.request_context(self.organizer),
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn("end_date", serializer.errors)
        self.assertEqual(Event.objects.count(), 0)

    def test_invalid_registration_deadline_is_rejected(self):
        serializer = EventCreateSerializer(
            data=self.make_event_data(
                registration_deadline=self.start + timedelta(seconds=1)
            ),
            context=self.request_context(self.organizer),
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("registration_deadline", serializer.errors)
        self.assertEqual(Event.objects.count(), 0)


class EventUpdateSerializerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="update-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="update-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def make_event_data(self, **overrides):
        data = {
            "title": "Campus Music Night",
            "location": "Main Hall",
            "start_date": self.start,
            "end_date": self.end,
        }
        data.update(overrides)
        return data

    def create_saved_event(self, **overrides):
        data = self.make_event_data(**overrides)
        event = Event(organizer=self.organizer, **data)
        event.full_clean()
        event.save()
        return event

    def test_valid_update(self):
        event = self.create_saved_event()
        serializer = EventUpdateSerializer(
            event,
            data={
                "title": "Updated Music Night",
                "location": "New Hall",
                "start_date": self.start + timedelta(days=1),
                "end_date": self.end + timedelta(days=1),
            },
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        updated.refresh_from_db()

        self.assertEqual(updated.pk, event.pk)
        self.assertEqual(updated.title, "Updated Music Night")
        self.assertEqual(updated.location, "New Hall")
        self.assertEqual(updated.start_date, self.start + timedelta(days=1))
        self.assertEqual(updated.end_date, self.end + timedelta(days=1))

    def test_partial_update_preserves_omitted_fields(self):
        deadline = self.start - timedelta(days=1)
        event = self.create_saved_event(
            description="Original description",
            address="Original address",
            city="Algiers",
            country="Algeria",
            latitude=Decimal("36.753800"),
            longitude=Decimal("3.058800"),
            image_url="https://example.com/original.jpg",
            registration_deadline=deadline,
            is_outdoor=True,
        )
        original_values = {
            "description": event.description,
            "location": event.location,
            "address": event.address,
            "city": event.city,
            "country": event.country,
            "latitude": event.latitude,
            "longitude": event.longitude,
            "image_url": event.image_url,
            "start_date": event.start_date,
            "end_date": event.end_date,
            "registration_deadline": event.registration_deadline,
            "is_outdoor": event.is_outdoor,
            "status": event.status,
            "organizer_id": event.organizer_id,
        }

        serializer = EventUpdateSerializer(
            event,
            data={"title": "New Title"},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        updated.refresh_from_db()

        self.assertEqual(updated.title, "New Title")
        for field_name, expected in original_values.items():
            with self.subTest(field=field_name):
                self.assertEqual(getattr(updated, field_name), expected)

    def test_invalid_resulting_dates_are_rejected(self):
        cases = [
            ("start after existing end", {"start_date": self.end + timedelta(hours=1)}),
            ("end equal to existing start", {"end_date": self.start}),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                event = self.create_saved_event()
                original_start = event.start_date
                original_end = event.end_date
                serializer = EventUpdateSerializer(
                    event,
                    data=payload,
                    partial=True,
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn("end_date", serializer.errors)
                event.refresh_from_db()
                self.assertEqual(event.start_date, original_start)
                self.assertEqual(event.end_date, original_end)

    def test_invalid_registration_deadline_is_rejected(self):
        cases = [
            (
                "deadline after existing start",
                {"registration_deadline": self.start + timedelta(seconds=1)},
            ),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                event = self.create_saved_event()
                serializer = EventUpdateSerializer(
                    event,
                    data=payload,
                    partial=True,
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn("registration_deadline", serializer.errors)

        event = self.create_saved_event(
            registration_deadline=self.start - timedelta(days=1)
        )
        serializer = EventUpdateSerializer(
            event,
            data={"start_date": self.start - timedelta(days=2)},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("registration_deadline", serializer.errors)

    def test_organizer_cannot_be_changed(self):
        event = self.create_saved_event()
        serializer = EventUpdateSerializer(
            event,
            data={
                "organizer": self.other_organizer.id,
                "title": "Updated Title",
            },
            partial=True,
        )
        self.assertNotIn("organizer", serializer.fields)
        self.assertFalse(serializer.is_valid())
        self.assertIn("organizer", serializer.errors)
        event.refresh_from_db()
        self.assertEqual(event.organizer, self.organizer)
        self.assertEqual(event.title, "Campus Music Night")

    def test_status_cannot_be_changed(self):
        event = self.create_saved_event()
        serializer = EventUpdateSerializer(
            event,
            data={
                "status": Event.Status.PUBLISHED,
                "title": "Updated Title",
            },
            partial=True,
        )
        self.assertNotIn("status", serializer.fields)
        self.assertFalse(serializer.is_valid())
        self.assertIn("status", serializer.errors)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.DRAFT)
        self.assertEqual(event.title, "Campus Music Night")

    def test_protected_fields_cannot_be_modified(self):
        event = self.create_saved_event()
        original_id = event.id
        original_created_at = event.created_at
        original_updated_at = event.updated_at
        serializer = EventUpdateSerializer(
            event,
            data={
                "id": 999999,
                "created_at": "2000-01-01T00:00:00Z",
                "updated_at": "2000-01-01T00:00:00Z",
                "title": "Updated Title",
            },
            partial=True,
        )
        for field_name in ("id", "created_at", "updated_at"):
            with self.subTest(field=field_name):
                self.assertNotIn(field_name, serializer.fields)
        self.assertFalse(serializer.is_valid())
        for field_name in ("id", "created_at", "updated_at"):
            with self.subTest(field=field_name):
                self.assertIn(field_name, serializer.errors)
        event.refresh_from_db()

        self.assertEqual(event.id, original_id)
        self.assertEqual(event.created_at, original_created_at)
        self.assertEqual(event.updated_at, original_updated_at)
        self.assertEqual(event.title, "Campus Music Night")

    def test_all_protected_fields_are_rejected_with_field_errors(self):
        event = self.create_saved_event()
        original_values = {
            "organizer_id": event.organizer_id,
            "status": event.status,
            "id": event.id,
            "created_at": event.created_at,
            "updated_at": event.updated_at,
            "title": event.title,
        }
        serializer = EventUpdateSerializer(
            event,
            data={
                "organizer": self.other_organizer.id,
                "status": Event.Status.PUBLISHED,
                "id": 999999,
                "created_at": "2000-01-01T00:00:00Z",
                "updated_at": "2000-01-01T00:00:00Z",
                "title": "Updated Title",
            },
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        for field_name in (
            "organizer",
            "status",
            "id",
            "created_at",
            "updated_at",
        ):
            with self.subTest(field=field_name):
                self.assertIn(field_name, serializer.errors)
                self.assertEqual(
                    serializer.errors[field_name],
                    ["This field is read-only."],
                )
        event.refresh_from_db()
        for field_name, expected in original_values.items():
            with self.subTest(field=field_name):
                self.assertEqual(getattr(event, field_name), expected)


class EventAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="api-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="api-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="api-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)
        cls.list_url = reverse("event-list")

        cls.published_own = cls.create_event(
            cls.organizer,
            "Published Own",
            Event.Status.PUBLISHED,
        )
        cls.draft_own = cls.create_event(
            cls.organizer,
            "Draft Own",
            Event.Status.DRAFT,
        )
        cls.cancelled_own = cls.create_event(
            cls.organizer,
            "Cancelled Own",
            Event.Status.CANCELLED,
        )
        cls.completed_own = cls.create_event(
            cls.organizer,
            "Completed Own",
            Event.Status.COMPLETED,
        )
        cls.published_other = cls.create_event(
            cls.other_organizer,
            "Published Other",
            Event.Status.PUBLISHED,
        )
        cls.draft_other = cls.create_event(
            cls.other_organizer,
            "Draft Other",
            Event.Status.DRAFT,
        )
        cls.cancelled_other = cls.create_event(
            cls.other_organizer,
            "Cancelled Other",
            Event.Status.CANCELLED,
        )

    @classmethod
    def create_event(cls, organizer, title, status_value, **overrides):
        data = {
            "organizer": organizer,
            "title": title,
            "location": "Main Hall",
            "start_date": cls.start,
            "end_date": cls.end,
            "status": status_value,
        }
        data.update(overrides)
        event = Event(**data)
        event.full_clean()
        event.save()
        return event

    def client_for(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def event_payload(self, **overrides):
        data = {
            "title": "Created Event",
            "location": "Main Hall",
            "start_date": self.start.isoformat(),
            "end_date": self.end.isoformat(),
        }
        data.update(overrides)
        return data

    def detail_url(self, event_or_pk):
        pk = (
            event_or_pk.pk
            if hasattr(event_or_pk, "pk")
            else event_or_pk
        )
        return reverse("event-detail", kwargs={"pk": pk})

    def test_anonymous_user_cannot_access_event_endpoints(self):
        client = self.client_for()
        event = self.published_own
        detail_url = self.detail_url(event)
        initial_count = Event.objects.count()
        requests = [
            ("get", self.list_url, None),
            ("get", detail_url, None),
            ("post", self.list_url, self.event_payload()),
            ("put", detail_url, self.event_payload()),
            ("patch", detail_url, {"title": "Changed"}),
        ]
        for method, url, data in requests:
            with self.subTest(method=method, url=url):
                if data is None:
                    response = getattr(client, method)(url)
                else:
                    response = getattr(client, method)(
                        url,
                        data,
                        format="json",
                    )
                self.assertEqual(response.status_code, 401)
        self.assertEqual(Event.objects.count(), initial_count)
        event.refresh_from_db()
        self.assertEqual(event.title, "Published Own")
        self.assertEqual(event.status, Event.Status.PUBLISHED)

    def test_student_sees_only_published_events(self):
        response = self.client_for(self.student).get(self.list_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(response.data.keys()),
            {"count", "next", "previous", "results"},
        )
        ids = {item["id"] for item in response.data["results"]}
        self.assertEqual(
            ids,
            {self.published_own.id, self.published_other.id},
        )

    def test_organizer_sees_published_and_own_events(self):
        response = self.client_for(self.organizer).get(self.list_url)
        self.assertEqual(response.status_code, 200)
        ids = {item["id"] for item in response.data["results"]}
        self.assertEqual(
            ids,
            {
                self.published_own.id,
                self.draft_own.id,
                self.cancelled_own.id,
                self.completed_own.id,
                self.published_other.id,
            },
        )

    def test_organizer_does_not_see_another_organizers_unpublished_events(self):
        response = self.client_for(self.organizer).get(self.list_url)
        self.assertEqual(response.status_code, 200)
        ids = {item["id"] for item in response.data["results"]}
        self.assertNotIn(self.draft_other.id, ids)
        self.assertNotIn(self.cancelled_other.id, ids)
        self.assertIn(self.published_other.id, ids)

    def test_organizer_can_create_event(self):
        deadline = self.start - timedelta(days=1)
        payload = self.event_payload(
            title="Created Event",
            description="Created description",
            address="12 University Road",
            city="Algiers",
            country="Algeria",
            latitude="36.753800",
            longitude="3.058800",
            image_url="https://example.com/created.jpg",
            registration_deadline=deadline.isoformat(),
            is_outdoor=True,
        )
        response = self.client_for(self.organizer).post(
            self.list_url,
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        event = Event.objects.get(pk=response.data["id"])
        self.assertEqual(event.organizer, self.organizer)
        self.assertEqual(event.status, Event.Status.DRAFT)
        self.assertEqual(event.title, "Created Event")
        self.assertEqual(event.description, "Created description")
        self.assertEqual(event.address, "12 University Road")
        self.assertEqual(event.city, "Algiers")
        self.assertEqual(event.country, "Algeria")
        self.assertEqual(event.latitude, Decimal("36.753800"))
        self.assertEqual(event.longitude, Decimal("3.058800"))
        self.assertEqual(event.image_url, "https://example.com/created.jpg")
        self.assertEqual(event.registration_deadline, deadline)
        self.assertTrue(event.is_outdoor)
        self.assertEqual(response.data["organizer"], self.organizer.id)
        self.assertEqual(response.data["status"], Event.Status.DRAFT)

    def test_student_cannot_create_event(self):
        initial_count = Event.objects.count()
        response = self.client_for(self.student).post(
            self.list_url,
            self.event_payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Event.objects.count(), initial_count)

    def test_organizer_is_assigned_from_authenticated_request(self):
        response = self.client_for(self.organizer).post(
            self.list_url,
            self.event_payload(),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        event = Event.objects.get(pk=response.data["id"])
        self.assertEqual(event.organizer, self.organizer)

    def test_client_cannot_choose_another_organizer(self):
        initial_count = Event.objects.count()
        response = self.client_for(self.organizer).post(
            self.list_url,
            self.event_payload(organizer=self.other_organizer.id),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("organizer", response.data)
        self.assertEqual(Event.objects.count(), initial_count)

    def test_client_cannot_set_event_status(self):
        initial_count = Event.objects.count()
        response = self.client_for(self.organizer).post(
            self.list_url,
            self.event_payload(status=Event.Status.PUBLISHED),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("status", response.data)
        self.assertEqual(Event.objects.count(), initial_count)

    def test_create_rejects_invalid_dates(self):
        initial_count = Event.objects.count()
        invalid_end_dates = [
            self.start.isoformat(),
            (self.start - timedelta(seconds=1)).isoformat(),
        ]
        for end_date in invalid_end_dates:
            with self.subTest(end_date=end_date):
                response = self.client_for(self.organizer).post(
                    self.list_url,
                    self.event_payload(end_date=end_date),
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("end_date", response.data)
        self.assertEqual(Event.objects.count(), initial_count)

    def test_create_rejects_invalid_registration_deadline(self):
        initial_count = Event.objects.count()
        response = self.client_for(self.organizer).post(
            self.list_url,
            self.event_payload(
                registration_deadline=(
                    self.start + timedelta(seconds=1)
                ).isoformat()
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("registration_deadline", response.data)
        self.assertEqual(Event.objects.count(), initial_count)

    def test_authorized_users_can_retrieve_visible_events(self):
        student_client = self.client_for(self.student)
        organizer_client = self.client_for(self.organizer)
        cases = [
            (student_client, self.published_own),
            (student_client, self.published_other),
            (organizer_client, self.published_other),
            (organizer_client, self.draft_own),
            (organizer_client, self.cancelled_own),
            (organizer_client, self.published_own),
        ]
        for client, event in cases:
            with self.subTest(event=event.title):
                response = client.get(self.detail_url(event))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["id"], event.id)
                self.assertEqual(response.data["title"], event.title)

    def test_student_gets_404_for_unpublished_events(self):
        client = self.client_for(self.student)
        for event in (
            self.draft_own,
            self.cancelled_own,
            self.completed_own,
            self.draft_other,
            self.cancelled_other,
        ):
            with self.subTest(event=event.title):
                response = client.get(self.detail_url(event))
                self.assertEqual(response.status_code, 404)

    def test_organizer_gets_404_for_another_organizers_unpublished_events(self):
        client = self.client_for(self.organizer)
        for event in (self.draft_other, self.cancelled_other):
            with self.subTest(event=event.title):
                response = client.get(self.detail_url(event))
                self.assertEqual(response.status_code, 404)

    def test_nonexistent_event_returns_404(self):
        url = reverse("event-detail", kwargs={"pk": 999999})
        for user in (self.student, self.organizer):
            with self.subTest(user=user.email):
                response = self.client_for(user).get(url)
                self.assertEqual(response.status_code, 404)

    def test_owner_can_update_event_with_put(self):
        event = self.create_event(
            self.organizer,
            "Original Title",
            Event.Status.DRAFT,
        )
        new_start = self.start + timedelta(days=1)
        new_end = self.end + timedelta(days=1)
        response = self.client_for(self.organizer).put(
            self.detail_url(event),
            self.event_payload(
                title="Updated Title",
                location="New Hall",
                description="Updated description",
                start_date=new_start.isoformat(),
                end_date=new_end.isoformat(),
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        event.refresh_from_db()
        self.assertEqual(event.title, "Updated Title")
        self.assertEqual(event.location, "New Hall")
        self.assertEqual(event.description, "Updated description")
        self.assertEqual(event.start_date, new_start)
        self.assertEqual(event.end_date, new_end)
        self.assertEqual(event.organizer, self.organizer)
        self.assertEqual(event.status, Event.Status.DRAFT)
        self.assertEqual(response.data["id"], event.id)
        self.assertEqual(response.data["title"], "Updated Title")

    def test_owner_can_partially_update_event_with_patch(self):
        deadline = self.start - timedelta(days=1)
        event = self.create_event(
            self.organizer,
            "Original Title",
            Event.Status.DRAFT,
            description="Original description",
            address="Original address",
            city="Algiers",
            country="Algeria",
            latitude=Decimal("36.753800"),
            longitude=Decimal("3.058800"),
            image_url="https://example.com/original.jpg",
            registration_deadline=deadline,
            is_outdoor=True,
        )
        original_values = {
            "description": event.description,
            "location": event.location,
            "address": event.address,
            "city": event.city,
            "country": event.country,
            "latitude": event.latitude,
            "longitude": event.longitude,
            "image_url": event.image_url,
            "start_date": event.start_date,
            "end_date": event.end_date,
            "registration_deadline": event.registration_deadline,
            "is_outdoor": event.is_outdoor,
            "status": event.status,
            "organizer_id": event.organizer_id,
        }
        response = self.client_for(self.organizer).patch(
            self.detail_url(event),
            {"title": "Patched Title"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        event.refresh_from_db()
        self.assertEqual(event.title, "Patched Title")
        for field_name, expected in original_values.items():
            with self.subTest(field=field_name):
                self.assertEqual(getattr(event, field_name), expected)

    def test_student_cannot_update_published_event(self):
        event = self.published_own
        original_title = event.title
        client = self.client_for(self.student)
        requests = [
            (
                "put",
                self.event_payload(title="Student Updated"),
            ),
            (
                "patch",
                {"title": "Student Updated"},
            ),
        ]
        for method, payload in requests:
            with self.subTest(method=method):
                response = getattr(client, method)(
                    self.detail_url(event),
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, 403)
        event.refresh_from_db()
        self.assertEqual(event.title, original_title)

    def test_student_gets_404_when_updating_unpublished_event(self):
        event = self.draft_own
        original_title = event.title
        response = self.client_for(self.student).patch(
            self.detail_url(event),
            {"title": "Student Updated"},
            format="json",
        )
        self.assertEqual(response.status_code, 404)
        event.refresh_from_db()
        self.assertEqual(event.title, original_title)

    def test_another_organizer_cannot_update_event(self):
        published_event = self.published_own
        original_title = published_event.title
        client = self.client_for(self.other_organizer)
        requests = [
            (
                "put",
                self.event_payload(title="Other Organizer Updated"),
            ),
            (
                "patch",
                {"title": "Other Organizer Updated"},
            ),
        ]
        for method, payload in requests:
            with self.subTest(method=method, status="published"):
                response = getattr(client, method)(
                    self.detail_url(published_event),
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, 403)

        draft_event = self.draft_own
        original_draft_title = draft_event.title
        response = client.patch(
            self.detail_url(draft_event),
            {"title": "Other Organizer Updated"},
            format="json",
        )
        self.assertEqual(response.status_code, 404)

        published_event.refresh_from_db()
        self.assertEqual(published_event.title, original_title)
        draft_event.refresh_from_db()
        self.assertEqual(draft_event.title, original_draft_title)

    def test_invalid_updates_are_rejected_and_not_persisted(self):
        event = self.create_event(
            self.organizer,
            "Original Title",
            Event.Status.DRAFT,
        )
        original_start = event.start_date
        original_end = event.end_date
        client = self.client_for(self.organizer)
        cases = [
            (
                "patch",
                "end_date",
                {"end_date": self.start.isoformat()},
            ),
            (
                "patch",
                "end_date",
                {"start_date": (self.end + timedelta(hours=1)).isoformat()},
            ),
            (
                "patch",
                "registration_deadline",
                {
                    "registration_deadline": (
                        self.start + timedelta(seconds=1)
                    ).isoformat()
                },
            ),
            (
                "put",
                "end_date",
                self.event_payload(end_date=self.start.isoformat()),
            ),
        ]
        for method, error_field, payload in cases:
            with self.subTest(method=method, error_field=error_field):
                response = getattr(client, method)(
                    self.detail_url(event),
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(error_field, response.data)
                event.refresh_from_db()
                self.assertEqual(event.title, "Original Title")
                self.assertEqual(event.start_date, original_start)
                self.assertEqual(event.end_date, original_end)
                self.assertIsNone(event.registration_deadline)

    def test_protected_fields_remain_rejected_on_update(self):
        event = self.create_event(
            self.organizer,
            "Original Title",
            Event.Status.DRAFT,
        )
        original_values = {
            "organizer_id": event.organizer_id,
            "status": event.status,
            "id": event.id,
            "created_at": event.created_at,
            "updated_at": event.updated_at,
            "title": event.title,
        }
        protected_payload = {
            "organizer": self.other_organizer.id,
            "status": Event.Status.PUBLISHED,
            "id": 999999,
            "created_at": "2000-01-01T00:00:00Z",
            "updated_at": "2000-01-01T00:00:00Z",
        }
        client = self.client_for(self.organizer)
        requests = [
            (
                "patch",
                {"title": "Updated Title", **protected_payload},
            ),
            (
                "put",
                self.event_payload(
                    title="Updated Title",
                    **protected_payload,
                ),
            ),
        ]
        for method, payload in requests:
            with self.subTest(method=method):
                response = getattr(client, method)(
                    self.detail_url(event),
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                for field_name in (
                    "organizer",
                    "status",
                    "id",
                    "created_at",
                    "updated_at",
                ):
                    with self.subTest(field=field_name):
                        self.assertIn(field_name, response.data)
                        self.assertEqual(
                            response.data[field_name],
                            ["This field is read-only."],
                        )
                event.refresh_from_db()
                for field_name, expected in original_values.items():
                    self.assertEqual(getattr(event, field_name), expected)

    def test_update_nonexistent_event_returns_404(self):
        url = reverse("event-detail", kwargs={"pk": 999999})
        client = self.client_for(self.organizer)
        for method, payload in (
            ("put", self.event_payload()),
            ("patch", {"title": "Updated Title"}),
        ):
            with self.subTest(method=method):
                response = getattr(client, method)(
                    url,
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, 404)


class EventListFilteringTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="filter-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="filter-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="filter-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.day1 = timezone.localdate() + timedelta(days=30)
        cls.day2 = cls.day1 + timedelta(days=1)
        cls.day3 = cls.day1 + timedelta(days=2)
        cls.day4 = cls.day1 + timedelta(days=3)
        cls.day5 = cls.day1 + timedelta(days=4)
        cls.day6 = cls.day1 + timedelta(days=5)
        cls.day7 = cls.day1 + timedelta(days=6)
        cls.list_url = reverse("event-list")

        cls.published_hackathon = cls.create_event(
            cls.organizer,
            "Hackathon Bejaia",
            Event.Status.PUBLISHED,
            city="Bejaia",
            day=cls.day1,
        )
        cls.draft_hackathon = cls.create_event(
            cls.organizer,
            "Hackathon Draft",
            Event.Status.DRAFT,
            city="Bejaia",
            day=cls.day2,
        )
        cls.published_music = cls.create_event(
            cls.organizer,
            "Campus Music Night",
            Event.Status.PUBLISHED,
            city="Algiers",
            day=cls.day3,
        )
        cls.published_other = cls.create_event(
            cls.other_organizer,
            "City Marathon",
            Event.Status.PUBLISHED,
            city="Bejaia",
            day=cls.day4,
        )
        cls.cancelled_workshop = cls.create_event(
            cls.organizer,
            "Hackathon Workshop",
            Event.Status.CANCELLED,
            city="Algiers",
            day=cls.day5,
        )
        cls.draft_other = cls.create_event(
            cls.other_organizer,
            "Hackathon Secret",
            Event.Status.DRAFT,
            city="Bejaia",
            day=cls.day6,
        )
        cls.completed_other = cls.create_event(
            cls.other_organizer,
            "Hackathon Archive",
            Event.Status.COMPLETED,
            city="Bejaia",
            day=cls.day7,
        )

    @classmethod
    def make_datetime(cls, day):
        return timezone.make_aware(
            datetime.combine(day, time(12, 0)),
            timezone.get_current_timezone(),
        )

    @classmethod
    def create_event(
        cls,
        organizer,
        title,
        status_value,
        *,
        city,
        day,
        **overrides,
    ):
        start = cls.make_datetime(day)
        data = {
            "organizer": organizer,
            "title": title,
            "location": "Main Hall",
            "city": city,
            "start_date": start,
            "end_date": start + timedelta(hours=3),
            "status": status_value,
        }
        data.update(overrides)
        event = Event(**data)
        event.full_clean()
        event.save()
        return event

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def result_ids(self, response):
        return [item["id"] for item in response.data["results"]]

    def test_student_list_only_contains_published_events(self):
        response = self.client_for(self.student).get(self.list_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.result_ids(response),
            [
                self.published_hackathon.id,
                self.published_music.id,
                self.published_other.id,
            ],
        )
        self.assertEqual(response.data["count"], 3)

    def test_search_matches_title_case_insensitively(self):
        client = self.client_for(self.student)
        for query in ("hackathon", "HACKATHON", "HaCkAtHoN"):
            with self.subTest(query=query):
                response = client.get(self.list_url, {"search": query})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    self.result_ids(response),
                    [self.published_hackathon.id],
                )
                self.assertEqual(response.data["count"], 1)

    def test_search_does_not_expose_unpublished_events(self):
        response = self.client_for(self.organizer).get(
            self.list_url,
            {"search": "hackathon"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.result_ids(response),
            [
                self.published_hackathon.id,
                self.draft_hackathon.id,
                self.cancelled_workshop.id,
            ],
        )

    def test_search_with_no_matching_title_returns_empty_results(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"search": "no-such-title"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])
        self.assertIsNone(response.data["next"])
        self.assertIsNone(response.data["previous"])

    def test_city_filter_is_case_insensitive(self):
        client = self.client_for(self.student)
        for city in ("Bejaia", "bejaia", "BEJAIA"):
            with self.subTest(city=city):
                response = client.get(self.list_url, {"city": city})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    self.result_ids(response),
                    [
                        self.published_hackathon.id,
                        self.published_other.id,
                    ],
                )

    def test_city_filter_preserves_organizer_visibility(self):
        response = self.client_for(self.organizer).get(
            self.list_url,
            {"city": "Bejaia"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.result_ids(response),
            [
                self.published_hackathon.id,
                self.draft_hackathon.id,
                self.published_other.id,
            ],
        )

    def test_date_from_filters_start_date_inclusively(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"date_from": self.day3.isoformat()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.result_ids(response),
            [self.published_music.id, self.published_other.id],
        )

    def test_date_to_filters_start_date_inclusively(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"date_to": self.day4.isoformat()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.result_ids(response),
            [
                self.published_hackathon.id,
                self.published_music.id,
                self.published_other.id,
            ],
        )

    def test_combined_date_range_filters_start_date(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {
                "date_from": self.day1.isoformat(),
                "date_to": self.day2.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.result_ids(response),
            [self.published_hackathon.id],
        )

    def test_invalid_date_formats_return_400(self):
        client = self.client_for(self.student)
        cases = [
            ("date_from", "not-a-date"),
            ("date_to", "2027-13-40"),
            ("date_from", "2027-1-1"),
        ]
        for field_name, value in cases:
            with self.subTest(field=field_name, value=value):
                response = client.get(self.list_url, {field_name: value})
                self.assertEqual(response.status_code, 400)
                self.assertIn(field_name, response.data)

    def test_reversed_date_range_returns_400(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {
                "date_from": self.day5.isoformat(),
                "date_to": self.day1.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("date_to", response.data)

    def test_organizer_can_filter_by_own_status(self):
        client = self.client_for(self.organizer)
        cases = [
            (Event.Status.PUBLISHED, [
                self.published_hackathon.id,
                self.published_music.id,
                self.published_other.id,
            ]),
            (Event.Status.DRAFT, [self.draft_hackathon.id]),
            (Event.Status.CANCELLED, [self.cancelled_workshop.id]),
            (Event.Status.COMPLETED, []),
        ]
        for status_value, expected_ids in cases:
            with self.subTest(status=status_value):
                response = client.get(
                    self.list_url,
                    {"status": status_value},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.result_ids(response), expected_ids)

    def test_organizer_status_filter_does_not_reveal_other_unpublished(self):
        response = self.client_for(self.organizer).get(
            self.list_url,
            {"status": Event.Status.DRAFT},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.result_ids(response),
            [self.draft_hackathon.id],
        )
        self.assertNotIn(self.draft_other.id, self.result_ids(response))
        self.assertNotIn(
            self.completed_other.id,
            self.result_ids(response),
        )

    def test_student_requesting_draft_gets_no_unpublished_events(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"status": Event.Status.DRAFT},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])

    def test_student_requesting_cancelled_gets_no_unpublished_events(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"status": Event.Status.CANCELLED},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])

    def test_invalid_status_returns_400(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"status": "INVALID"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("status", response.data)

    def test_empty_filter_values_are_ignored(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {
                "search": "",
                "city": "",
                "date_from": "",
                "date_to": "",
                "status": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 3)

    def test_combined_filters_return_matching_visible_events(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {
                "search": "hackathon",
                "city": "BEJAIA",
                "date_from": self.day1.isoformat(),
                "date_to": self.day2.isoformat(),
                "status": Event.Status.PUBLISHED,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(
            self.result_ids(response),
            [self.published_hackathon.id],
        )

    def test_combined_filters_preserve_organizer_permissions(self):
        response = self.client_for(self.organizer).get(
            self.list_url,
            {
                "search": "hackathon",
                "city": "bejaia",
                "status": Event.Status.DRAFT,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.result_ids(response),
            [self.draft_hackathon.id],
        )

    def test_filters_combine_with_pagination(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {
                "city": "Bejaia",
                "page_size": 1,
                "page": 2,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(
            self.result_ids(response),
            [self.published_other.id],
        )
        self.assertIsNotNone(response.data["previous"])
        self.assertIsNone(response.data["next"])


class EventListPaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="pagination-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="pagination-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="pagination-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.list_url = reverse("event-list")
        base_start = timezone.now() + timedelta(days=30)
        base_end = base_start + timedelta(hours=3)

        cls.published_events = []
        for index in range(55):
            event = Event.objects.create(
                organizer=cls.organizer,
                title=f"Published Event {index:02d}",
                location="Main Hall",
                start_date=base_start + timedelta(minutes=index),
                end_date=base_end + timedelta(minutes=index),
                status=Event.Status.PUBLISHED,
            )
            cls.published_events.append(event)
        cls.draft_other = Event.objects.create(
            organizer=cls.other_organizer,
            title="Hidden Draft Event",
            location="Main Hall",
            start_date=base_start,
            end_date=base_end,
            status=Event.Status.DRAFT,
        )

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def result_ids(self, response):
        return [item["id"] for item in response.data["results"]]

    def test_default_page_size_is_10(self):
        response = self.client_for(self.student).get(self.list_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(response.data.keys()),
            {"count", "next", "previous", "results"},
        )
        self.assertEqual(response.data["count"], 55)
        self.assertEqual(len(response.data["results"]), 10)
        self.assertEqual(
            self.result_ids(response),
            [event.id for event in self.published_events[:10]],
        )
        self.assertIsNotNone(response.data["next"])
        self.assertIsNone(response.data["previous"])

    def test_custom_page_size_is_supported(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"page_size": 5},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 5)
        self.assertEqual(response.data["count"], 55)
        self.assertEqual(
            self.result_ids(response),
            [event.id for event in self.published_events[:5]],
        )
        self.assertIsNotNone(response.data["next"])

    def test_page_size_is_capped_at_50(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"page_size": 100},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 50)
        self.assertEqual(response.data["count"], 55)
        self.assertEqual(
            self.result_ids(response),
            [event.id for event in self.published_events[:50]],
        )
        self.assertIsNotNone(response.data["next"])

    def test_multiple_pages_return_deterministic_slices(self):
        client = self.client_for(self.student)
        response = client.get(
            self.list_url,
            {"page": 2, "page_size": 10},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.result_ids(response),
            [event.id for event in self.published_events[10:20]],
        )
        self.assertIsNotNone(response.data["previous"])
        self.assertIsNotNone(response.data["next"])

        last_page = client.get(
            self.list_url,
            {"page": 6, "page_size": 10},
        )
        self.assertEqual(last_page.status_code, 200)
        self.assertEqual(
            self.result_ids(last_page),
            [event.id for event in self.published_events[50:55]],
        )
        self.assertIsNotNone(last_page.data["previous"])
        self.assertIsNone(last_page.data["next"])

    def test_empty_results_return_empty_page_metadata(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"search": "no-matching-event"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                "count": 0,
                "next": None,
                "previous": None,
                "results": [],
            },
        )

    def test_invalid_page_numbers_return_400(self):
        client = self.client_for(self.student)
        for page in ("abc", "0", "-1", "999"):
            with self.subTest(page=page):
                response = client.get(self.list_url, {"page": page})
                self.assertEqual(response.status_code, 400)
                self.assertIn("page", response.data)

    def test_invalid_page_sizes_return_400(self):
        client = self.client_for(self.student)
        for page_size in ("abc", "0", "-5"):
            with self.subTest(page_size=page_size):
                response = client.get(
                    self.list_url,
                    {"page_size": page_size},
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("page_size", response.data)

    def test_pagination_applies_after_permission_filtering(self):
        response = self.client_for(self.student).get(
            self.list_url,
            {"page_size": 50},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 55)
        self.assertNotIn(self.draft_other.id, self.result_ids(response))

        organizer_draft_response = self.client_for(
            self.other_organizer
        ).get(self.list_url, {"status": Event.Status.DRAFT})
        self.assertEqual(organizer_draft_response.status_code, 200)
        self.assertEqual(
            self.result_ids(organizer_draft_response),
            [self.draft_other.id],
        )


class EventStatusLifecycleAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="lifecycle-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="lifecycle-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="lifecycle-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)
        cls.list_url = reverse("event-list")

    def create_event(self, status_value, organizer=None, **overrides):
        data = {
            "organizer": organizer or self.organizer,
            "title": "Lifecycle Event",
            "location": "Main Hall",
            "start_date": self.start,
            "end_date": self.end,
            "status": status_value,
        }
        data.update(overrides)
        event = Event(**data)
        event.full_clean()
        event.save()
        return event

    def client_for(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def lifecycle_url(self, event_or_pk, action):
        pk = event_or_pk.pk if hasattr(event_or_pk, "pk") else event_or_pk
        return reverse(f"event-{action}", kwargs={"pk": pk})

    def event_payload(self, **overrides):
        data = {
            "title": "Updated Title",
            "location": "New Hall",
            "start_date": self.start.isoformat(),
            "end_date": self.end.isoformat(),
        }
        data.update(overrides)
        return data

    def create_category(
        self,
        event,
        total_quota=10,
        category_type=TicketCategory.CategoryType.STANDARD,
    ):
        category = TicketCategory(
            event=event,
            category_type=category_type,
            total_quota=total_quota,
        )
        category.full_clean()
        category.save()
        return category

    def create_student(self, suffix):
        return User.objects.create_user(
            email=f"lifecycle-{suffix}@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )

    def test_owner_can_publish_draft_event(self):
        event = self.create_event(Event.Status.DRAFT)
        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "publish")
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], event.id)
        self.assertEqual(response.data["status"], Event.Status.PUBLISHED)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.PUBLISHED)

    def test_owner_can_cancel_draft_event(self):
        event = self.create_event(Event.Status.DRAFT)
        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "cancel")
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Event.Status.CANCELLED)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.CANCELLED)

    def test_owner_can_cancel_published_event(self):
        event = self.create_event(Event.Status.PUBLISHED)
        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "cancel")
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Event.Status.CANCELLED)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.CANCELLED)

    def test_cancelling_published_event_cascades_to_reservations_and_tickets(
        self,
    ):
        event = self.create_event(Event.Status.PUBLISHED)
        category = self.create_category(event)
        second_student = self.create_student("cancel-cascade-second")
        first = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        second = create_reservation(
            second_student,
            event.pk,
            category.pk,
        )
        fixed_now = timezone.now()

        with patch(
            "events.services.timezone.now",
            return_value=fixed_now,
        ):
            response = self.client_for(self.organizer).post(
                self.lifecycle_url(event, "cancel")
            )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Event.Status.CANCELLED)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.CANCELLED)
        for reservation in (first, second):
            reservation.refresh_from_db()
            self.assertEqual(
                reservation.status,
                Reservation.Status.CANCELLED,
            )
            self.assertEqual(reservation.cancelled_at, fixed_now)
            ticket = Ticket.objects.get(reservation=reservation)
            self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
            self.assertIsNone(ticket.used_at)
        self.assertEqual(
            Reservation.objects.filter(event=event).count(),
            2,
        )
        self.assertEqual(
            Ticket.objects.filter(reservation__event=event).count(),
            2,
        )

    def test_event_cancellation_cascades_across_categories(self):
        event = self.create_event(Event.Status.PUBLISHED)
        standard = self.create_category(event, total_quota=5)
        student_category = self.create_category(
            event,
            total_quota=5,
            category_type=TicketCategory.CategoryType.STUDENT,
        )
        second_student = self.create_student("cancel-multi-category")
        reservations = (
            create_reservation(self.student, event.pk, standard.pk),
            create_reservation(
                second_student,
                event.pk,
                student_category.pk,
            ),
        )

        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "cancel")
        )

        self.assertEqual(response.status_code, 200, response.data)
        for reservation in reservations:
            reservation.refresh_from_db()
            self.assertEqual(
                reservation.status,
                Reservation.Status.CANCELLED,
            )
            self.assertIsNotNone(reservation.cancelled_at)
            ticket = Ticket.objects.get(reservation=reservation)
            self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
            self.assertIsNone(ticket.used_at)

    def test_event_cancellation_does_not_affect_other_events(self):
        event = self.create_event(Event.Status.PUBLISHED)
        other_event = self.create_event(
            Event.Status.PUBLISHED,
            title="Unaffected Event",
        )
        category = self.create_category(event)
        other_category = self.create_category(other_event)
        create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        other_reservation = create_reservation(
            self.student,
            other_event.pk,
            other_category.pk,
        )
        other_ticket = Ticket.objects.get(reservation=other_reservation)

        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "cancel")
        )

        self.assertEqual(response.status_code, 200, response.data)
        other_event.refresh_from_db()
        other_reservation.refresh_from_db()
        other_ticket.refresh_from_db()
        self.assertEqual(other_event.status, Event.Status.PUBLISHED)
        self.assertEqual(
            other_reservation.status,
            Reservation.Status.CONFIRMED,
        )
        self.assertIsNone(other_reservation.cancelled_at)
        self.assertEqual(other_ticket.status, Ticket.Status.VALID)
        self.assertIsNone(other_ticket.used_at)

    def test_event_cancellation_preserves_used_tickets_and_timestamps(self):
        event = self.create_event(Event.Status.PUBLISHED)
        category = self.create_category(event)
        second_student = self.create_student("cancel-used-ticket")
        valid_reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        used_reservation = create_reservation(
            second_student,
            event.pk,
            category.pk,
        )
        used_ticket = used_reservation.ticket
        result = scan_ticket(
            self.organizer,
            generate_ticket_qr_payload(used_ticket),
        )
        self.assertEqual(result, TicketScanResult.ACCEPTED)
        used_ticket.refresh_from_db()
        original_used_at = used_ticket.used_at
        original_updated_at = used_ticket.updated_at
        self.assertEqual(used_ticket.status, Ticket.Status.USED)
        self.assertIsNotNone(original_used_at)

        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "cancel")
        )

        self.assertEqual(response.status_code, 200, response.data)
        used_reservation.refresh_from_db()
        self.assertEqual(
            used_reservation.status,
            Reservation.Status.CANCELLED,
        )
        self.assertIsNotNone(used_reservation.cancelled_at)
        used_ticket.refresh_from_db()
        self.assertEqual(used_ticket.status, Ticket.Status.USED)
        self.assertEqual(used_ticket.used_at, original_used_at)
        self.assertEqual(used_ticket.updated_at, original_updated_at)
        valid_ticket = Ticket.objects.get(reservation=valid_reservation)
        self.assertEqual(valid_ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(valid_ticket.used_at)

    def test_event_cancellation_preserves_previously_cancelled_reservation(
        self,
    ):
        event = self.create_event(Event.Status.PUBLISHED)
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        cancel_reservation(self.student, reservation.pk)
        reservation.refresh_from_db()
        ticket = Ticket.objects.get(reservation=reservation)
        original_cancelled_at = reservation.cancelled_at
        original_reservation_updated_at = reservation.updated_at
        original_ticket_updated_at = ticket.updated_at
        self.assertEqual(
            reservation.status,
            Reservation.Status.CANCELLED,
        )
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)

        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "cancel")
        )

        self.assertEqual(response.status_code, 200, response.data)
        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(
            reservation.status,
            Reservation.Status.CANCELLED,
        )
        self.assertEqual(
            reservation.cancelled_at,
            original_cancelled_at,
        )
        self.assertEqual(
            reservation.updated_at,
            original_reservation_updated_at,
        )
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)
        self.assertEqual(ticket.updated_at, original_ticket_updated_at)

    def test_event_cancellation_preserves_already_cancelled_ticket(self):
        event = self.create_event(Event.Status.PUBLISHED)
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        ticket = reservation.ticket
        ticket.status = Ticket.Status.CANCELLED
        ticket.used_at = None
        ticket.full_clean()
        ticket.save()
        ticket.refresh_from_db()
        original_ticket_updated_at = ticket.updated_at

        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "cancel")
        )

        self.assertEqual(response.status_code, 200, response.data)
        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(
            reservation.status,
            Reservation.Status.CANCELLED,
        )
        self.assertIsNotNone(reservation.cancelled_at)
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)
        self.assertEqual(ticket.updated_at, original_ticket_updated_at)

    def test_event_cancellation_failure_rolls_back_all_changes(self):
        event = self.create_event(Event.Status.PUBLISHED)
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        ticket = reservation.ticket

        with patch.object(
            Ticket,
            "save",
            side_effect=RuntimeError("ticket update failed"),
        ):
            with self.assertRaises(RuntimeError):
                self.client_for(self.organizer).post(
                    self.lifecycle_url(event, "cancel")
                )

        event.refresh_from_db()
        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(event.status, Event.Status.PUBLISHED)
        self.assertEqual(
            reservation.status,
            Reservation.Status.CONFIRMED,
        )
        self.assertIsNone(reservation.cancelled_at)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_unauthorized_event_cancellation_does_not_cascade(self):
        event = self.create_event(Event.Status.PUBLISHED)
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        ticket = reservation.ticket
        cases = (
            (self.student, 403),
            (self.other_organizer, 404),
        )
        for actor, expected_status in cases:
            with self.subTest(actor=actor.email):
                response = self.client_for(actor).post(
                    self.lifecycle_url(event, "cancel")
                )
                self.assertEqual(response.status_code, expected_status)
                event.refresh_from_db()
                reservation.refresh_from_db()
                ticket.refresh_from_db()
                self.assertEqual(event.status, Event.Status.PUBLISHED)
                self.assertEqual(
                    reservation.status,
                    Reservation.Status.CONFIRMED,
                )
                self.assertIsNone(reservation.cancelled_at)
                self.assertEqual(ticket.status, Ticket.Status.VALID)
                self.assertIsNone(ticket.used_at)

    def test_repeated_event_cancellation_preserves_cascade_state(self):
        event = self.create_event(Event.Status.PUBLISHED)
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        client = self.client_for(self.organizer)
        first_response = client.post(self.lifecycle_url(event, "cancel"))
        self.assertEqual(first_response.status_code, 200, first_response.data)
        reservation.refresh_from_db()
        ticket = Ticket.objects.get(reservation=reservation)
        original_cancelled_at = reservation.cancelled_at
        original_ticket_updated_at = ticket.updated_at

        second_response = client.post(self.lifecycle_url(event, "cancel"))

        self.assertEqual(second_response.status_code, 400)
        self.assertEqual(
            second_response.data["detail"],
            "Event is already CANCELLED.",
        )
        event.refresh_from_db()
        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(event.status, Event.Status.CANCELLED)
        self.assertEqual(
            reservation.status,
            Reservation.Status.CANCELLED,
        )
        self.assertEqual(
            reservation.cancelled_at,
            original_cancelled_at,
        )
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)
        self.assertEqual(ticket.updated_at, original_ticket_updated_at)

    def test_owner_can_complete_published_event(self):
        event = self.create_event(Event.Status.PUBLISHED)
        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "complete")
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Event.Status.COMPLETED)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.COMPLETED)

    def test_student_cannot_perform_lifecycle_actions(self):
        event = self.create_event(Event.Status.PUBLISHED)
        client = self.client_for(self.student)
        for action in ("publish", "cancel", "complete"):
            with self.subTest(action=action):
                response = client.post(self.lifecycle_url(event, action))
                self.assertEqual(response.status_code, 403)
                self.assertIn("detail", response.data)
                event.refresh_from_db()
                self.assertEqual(event.status, Event.Status.PUBLISHED)

    def test_another_organizer_cannot_perform_lifecycle_actions(self):
        client = self.client_for(self.other_organizer)
        for status_value in (
            Event.Status.DRAFT,
            Event.Status.PUBLISHED,
            Event.Status.CANCELLED,
            Event.Status.COMPLETED,
        ):
            event = self.create_event(status_value)
            for action in ("publish", "cancel", "complete"):
                with self.subTest(
                    status=status_value,
                    action=action,
                ):
                    response = client.post(self.lifecycle_url(event, action))
                    self.assertEqual(response.status_code, 404)
                    event.refresh_from_db()
                    self.assertEqual(event.status, status_value)

    def test_anonymous_user_cannot_perform_lifecycle_actions(self):
        event = self.create_event(Event.Status.PUBLISHED)
        client = self.client_for()
        for action in ("publish", "cancel", "complete"):
            with self.subTest(action=action):
                response = client.post(self.lifecycle_url(event, action))
                self.assertEqual(response.status_code, 401)
                event.refresh_from_db()
                self.assertEqual(event.status, Event.Status.PUBLISHED)

    def test_nonexistent_event_returns_404(self):
        client = self.client_for(self.organizer)
        for action in ("publish", "cancel", "complete"):
            with self.subTest(action=action):
                response = client.post(self.lifecycle_url(999999, action))
                self.assertEqual(response.status_code, 404)

    def test_already_published_event_cannot_be_published_again(self):
        event = self.create_event(Event.Status.PUBLISHED)
        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "publish")
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["detail"],
            "Event is already PUBLISHED.",
        )
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.PUBLISHED)

    def test_publish_rejects_cancelled_and_completed_events(self):
        client = self.client_for(self.organizer)
        for status_value in (
            Event.Status.CANCELLED,
            Event.Status.COMPLETED,
        ):
            event = self.create_event(status_value)
            with self.subTest(status=status_value):
                response = client.post(self.lifecycle_url(event, "publish"))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.data["detail"],
                    f"Cannot publish an event in {status_value} status.",
                )
                event.refresh_from_db()
                self.assertEqual(event.status, status_value)

    def test_already_cancelled_event_cannot_be_cancelled_again(self):
        event = self.create_event(Event.Status.CANCELLED)
        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "cancel")
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["detail"],
            "Event is already CANCELLED.",
        )
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.CANCELLED)

    def test_cancel_rejects_completed_event(self):
        event = self.create_event(Event.Status.COMPLETED)
        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "cancel")
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["detail"],
            "Cannot cancel an event in COMPLETED status.",
        )
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.COMPLETED)

    def test_already_completed_event_cannot_be_completed_again(self):
        event = self.create_event(Event.Status.COMPLETED)
        response = self.client_for(self.organizer).post(
            self.lifecycle_url(event, "complete")
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["detail"],
            "Event is already COMPLETED.",
        )
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.COMPLETED)

    def test_complete_rejects_draft_and_cancelled_events(self):
        client = self.client_for(self.organizer)
        for status_value in (
            Event.Status.DRAFT,
            Event.Status.CANCELLED,
        ):
            event = self.create_event(status_value)
            with self.subTest(status=status_value):
                response = client.post(self.lifecycle_url(event, "complete"))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.data["detail"],
                    f"Cannot complete an event in {status_value} status.",
                )
                event.refresh_from_db()
                self.assertEqual(event.status, status_value)

    def test_terminal_statuses_reject_all_transitions(self):
        client = self.client_for(self.organizer)
        for status_value in (
            Event.Status.CANCELLED,
            Event.Status.COMPLETED,
        ):
            event = self.create_event(status_value)
            for action in ("publish", "cancel", "complete"):
                with self.subTest(
                    status=status_value,
                    action=action,
                ):
                    response = client.post(self.lifecycle_url(event, action))
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("detail", response.data)
                    event.refresh_from_db()
                    self.assertEqual(event.status, status_value)

    def test_put_and_patch_still_reject_status_changes(self):
        event = self.create_event(Event.Status.DRAFT)
        client = self.client_for(self.organizer)
        requests = [
            (
                "patch",
                {"status": Event.Status.PUBLISHED},
            ),
            (
                "put",
                self.event_payload(status=Event.Status.PUBLISHED),
            ),
        ]
        detail_url = reverse("event-detail", kwargs={"pk": event.pk})
        for method, payload in requests:
            with self.subTest(method=method):
                response = getattr(client, method)(
                    detail_url,
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("status", response.data)
                self.assertEqual(
                    response.data["status"],
                    ["This field is read-only."],
                )
                event.refresh_from_db()
                self.assertEqual(event.status, Event.Status.DRAFT)


class EventDeleteAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="delete-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="delete-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="delete-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def create_event(self, status_value, organizer=None, **overrides):
        data = {
            "organizer": organizer or self.organizer,
            "title": "Delete Test Event",
            "location": "Main Hall",
            "start_date": self.start,
            "end_date": self.end,
            "status": status_value,
        }
        data.update(overrides)
        event = Event(**data)
        event.full_clean()
        event.save()
        return event

    def client_for(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def delete_url(self, event_or_pk):
        pk = event_or_pk.pk if hasattr(event_or_pk, "pk") else event_or_pk
        return reverse("event-delete", kwargs={"pk": pk})

    def test_owner_can_delete_draft_event(self):
        event = self.create_event(Event.Status.DRAFT)
        response = self.client_for(self.organizer).delete(
            self.delete_url(event)
        )
        self.assertEqual(response.status_code, 204)
        self.assertIsNone(response.data)
        self.assertEqual(response.content, b"")
        self.assertFalse(Event.objects.filter(pk=event.pk).exists())

    def test_deleted_event_cannot_be_retrieved(self):
        event = self.create_event(Event.Status.DRAFT)
        client = self.client_for(self.organizer)
        delete_response = client.delete(self.delete_url(event))
        self.assertEqual(delete_response.status_code, 204)

        detail_url = reverse("event-detail", kwargs={"pk": event.pk})
        detail_response = client.get(detail_url)
        self.assertEqual(detail_response.status_code, 404)

    def test_deleted_event_no_longer_appears_in_owner_list(self):
        event = self.create_event(Event.Status.DRAFT)
        client = self.client_for(self.organizer)
        list_url = reverse("event-list")
        before = client.get(list_url)
        self.assertEqual(before.status_code, 200)
        self.assertIn(
            event.id,
            [item["id"] for item in before.data["results"]],
        )

        delete_response = client.delete(self.delete_url(event))
        self.assertEqual(delete_response.status_code, 204)

        after = client.get(list_url)
        self.assertEqual(after.status_code, 200)
        self.assertNotIn(
            event.id,
            [item["id"] for item in after.data["results"]],
        )

    def test_student_cannot_delete_event(self):
        event = self.create_event(Event.Status.DRAFT)
        response = self.client_for(self.student).delete(
            self.delete_url(event)
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.data)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.DRAFT)

    def test_anonymous_user_cannot_delete_event(self):
        event = self.create_event(Event.Status.DRAFT)
        response = self.client_for().delete(self.delete_url(event))
        self.assertEqual(response.status_code, 401)
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())

    def test_another_organizer_cannot_delete_event(self):
        client = self.client_for(self.other_organizer)
        for status_value in (
            Event.Status.DRAFT,
            Event.Status.PUBLISHED,
            Event.Status.CANCELLED,
            Event.Status.COMPLETED,
        ):
            event = self.create_event(status_value)
            with self.subTest(status=status_value):
                response = client.delete(self.delete_url(event))
                self.assertEqual(response.status_code, 404)
                event.refresh_from_db()
                self.assertEqual(event.status, status_value)

    def test_owner_cannot_delete_published_event(self):
        self.assert_owner_cannot_delete_status(Event.Status.PUBLISHED)

    def test_owner_cannot_delete_cancelled_event(self):
        self.assert_owner_cannot_delete_status(Event.Status.CANCELLED)

    def test_owner_cannot_delete_completed_event(self):
        self.assert_owner_cannot_delete_status(Event.Status.COMPLETED)

    def assert_owner_cannot_delete_status(self, status_value):
        event = self.create_event(status_value)
        response = self.client_for(self.organizer).delete(
            self.delete_url(event)
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["detail"],
            (
                f"Cannot delete an event in {status_value} status. "
                "Only DRAFT events can be deleted."
            ),
        )
        event.refresh_from_db()
        self.assertEqual(event.status, status_value)

    def test_nonexistent_event_returns_404(self):
        response = self.client_for(self.organizer).delete(
            self.delete_url(999999)
        )
        self.assertEqual(response.status_code, 404)

    def test_delete_endpoint_rejects_non_delete_methods(self):
        event = self.create_event(Event.Status.DRAFT)
        client = self.client_for(self.organizer)
        url = self.delete_url(event)
        for method in ("get", "post", "put", "patch"):
            with self.subTest(method=method):
                response = getattr(client, method)(url)
                self.assertEqual(response.status_code, 405)
                self.assertTrue(Event.objects.filter(pk=event.pk).exists())


class TicketCategoryModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="ticket-category-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def create_event(self, title="Ticket Category Event"):
        event = Event(
            organizer=self.organizer,
            title=title,
            location="Main Hall",
            start_date=self.start,
            end_date=self.end,
        )
        event.full_clean()
        event.save()
        return event

    def create_category(
        self,
        event,
        category_type=TicketCategory.CategoryType.STANDARD,
        total_quota=10,
    ):
        category = TicketCategory(
            event=event,
            category_type=category_type,
            total_quota=total_quota,
        )
        category.full_clean()
        category.save()
        return category

    def assert_category_created(self, category_type):
        event = self.create_event(title=f"{category_type} Event")
        category = self.create_category(event, category_type, total_quota=25)
        category.refresh_from_db()

        self.assertIsNotNone(category.pk)
        self.assertEqual(category.event, event)
        self.assertEqual(category.category_type, category_type)
        self.assertEqual(category.total_quota, 25)
        self.assertIsNotNone(category.created_at)
        self.assertIsNotNone(category.updated_at)

    def test_create_standard_category(self):
        self.assert_category_created(
            TicketCategory.CategoryType.STANDARD
        )

    def test_create_student_category(self):
        self.assert_category_created(
            TicketCategory.CategoryType.STUDENT
        )

    def test_create_staff_category(self):
        self.assert_category_created(TicketCategory.CategoryType.STAFF)

    def test_supported_category_types_are_defined(self):
        self.assertEqual(
            list(TicketCategory.CategoryType.values),
            ["STANDARD", "STUDENT", "STAFF"],
        )
        self.assertNotEqual(
            set(TicketCategory.CategoryType.values),
            set(User.Role.values),
        )

    def test_expected_fields_and_field_types(self):
        id_field = TicketCategory._meta.get_field("id")
        self.assertIsInstance(id_field, models.BigAutoField)
        self.assertTrue(id_field.primary_key)

        event_field = TicketCategory._meta.get_field("event")
        self.assertIsInstance(event_field, models.ForeignKey)
        self.assertIs(event_field.related_model, Event)
        self.assertIs(event_field.remote_field.on_delete, models.CASCADE)
        self.assertEqual(event_field.remote_field.related_name, "ticket_categories")

        category_type_field = TicketCategory._meta.get_field("category_type")
        self.assertIsInstance(category_type_field, models.CharField)
        self.assertEqual(category_type_field.max_length, 20)
        self.assertEqual(
            list(category_type_field.choices),
            list(TicketCategory.CategoryType.choices),
        )

        quota_field = TicketCategory._meta.get_field("total_quota")
        self.assertIsInstance(quota_field, models.PositiveIntegerField)

        created_at_field = TicketCategory._meta.get_field("created_at")
        self.assertIsInstance(created_at_field, models.DateTimeField)
        self.assertTrue(created_at_field.auto_now_add)

        updated_at_field = TicketCategory._meta.get_field("updated_at")
        self.assertIsInstance(updated_at_field, models.DateTimeField)
        self.assertTrue(updated_at_field.auto_now)

        with self.assertRaises(FieldDoesNotExist):
            TicketCategory._meta.get_field("remaining_quantity")

    def test_category_associated_with_event_and_related_name(self):
        event = self.create_event()
        category = self.create_category(event)

        self.assertEqual(category.event, event)
        self.assertEqual(list(event.ticket_categories.all()), [category])
        self.assertEqual(event.ticket_categories.get(pk=category.pk), category)

    def test_invalid_category_type_rejected_by_validation(self):
        event = self.create_event()
        category = TicketCategory(
            event=event,
            category_type="INVALID",
            total_quota=10,
        )
        with self.assertRaises(ValidationError) as context:
            category.full_clean()
        self.assertIn("category_type", context.exception.message_dict)

    def test_invalid_category_type_rejected_by_database_constraint(self):
        event = self.create_event()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                TicketCategory.objects.create(
                    event=event,
                    category_type="INVALID",
                    total_quota=10,
                )

    def test_zero_or_negative_quota_rejected_by_validation(self):
        event = self.create_event()
        for quota in (0, -1):
            with self.subTest(quota=quota):
                category = TicketCategory(
                    event=event,
                    category_type=TicketCategory.CategoryType.STANDARD,
                    total_quota=quota,
                )
                with self.assertRaises(ValidationError) as context:
                    category.full_clean()
                self.assertIn("total_quota", context.exception.message_dict)

    def test_zero_or_negative_quota_rejected_by_database_constraint(self):
        event = self.create_event()
        for quota in (0, -1):
            with self.subTest(quota=quota):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        TicketCategory.objects.create(
                            event=event,
                            category_type=(
                                TicketCategory.CategoryType.STANDARD
                            ),
                            total_quota=quota,
                        )

    def test_duplicate_category_type_for_same_event_rejected_by_validation(self):
        event = self.create_event()
        self.create_category(
            event,
            TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        duplicate = TicketCategory(
            event=event,
            category_type=TicketCategory.CategoryType.STANDARD,
            total_quota=20,
        )
        with self.assertRaises(ValidationError):
            duplicate.full_clean()

    def test_duplicate_category_type_rejected_by_database_constraint(self):
        event = self.create_event()
        self.create_category(
            event,
            TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                TicketCategory.objects.create(
                    event=event,
                    category_type=TicketCategory.CategoryType.STANDARD,
                    total_quota=20,
                )

    def test_different_category_types_allowed_for_same_event(self):
        event = self.create_event()
        for category_type in TicketCategory.CategoryType.values:
            with self.subTest(category_type=category_type):
                self.create_category(event, category_type, total_quota=10)

        stored_types = set(
            event.ticket_categories.values_list(
                "category_type",
                flat=True,
            )
        )
        self.assertEqual(
            stored_types,
            set(TicketCategory.CategoryType.values),
        )

    def test_same_category_type_allowed_for_different_events(self):
        first_event = self.create_event(title="First Event")
        second_event = self.create_event(title="Second Event")
        first = self.create_category(first_event)
        second = self.create_category(second_event)

        self.assertNotEqual(first.event_id, second.event_id)
        self.assertEqual(first.category_type, second.category_type)
        self.assertEqual(
            TicketCategory.objects.filter(
                category_type=TicketCategory.CategoryType.STANDARD
            ).count(),
            2,
        )

    def test_database_constraints_are_defined(self):
        constraints = TicketCategory._meta.constraints
        unique_constraints = [
            constraint
            for constraint in constraints
            if isinstance(constraint, models.UniqueConstraint)
        ]
        check_constraints = [
            constraint
            for constraint in constraints
            if isinstance(constraint, models.CheckConstraint)
        ]
        self.assertEqual(len(unique_constraints), 1)
        self.assertEqual(unique_constraints[0].fields, ("event", "category_type"))
        self.assertEqual(
            unique_constraints[0].name,
            "uniq_ticketcat_event_type",
        )
        self.assertEqual(
            {constraint.name for constraint in check_constraints},
            {
                "ticketcat_quota_positive",
                "ticketcat_category_valid",
            },
        )

    def test_deleting_event_cascades_to_its_ticket_categories(self):
        event = self.create_event(title="Event To Delete")
        other_event = self.create_event(title="Other Event")
        category = self.create_category(event)
        other_category = self.create_category(other_event)

        event.delete()

        self.assertFalse(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        self.assertTrue(
            TicketCategory.objects.filter(pk=other_category.pk).exists()
        )
        self.assertTrue(
            Event.objects.filter(pk=other_event.pk).exists()
        )

    def test_deleting_category_does_not_delete_event(self):
        event = self.create_event()
        category = self.create_category(event)
        category.delete()
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())

    def test_missing_required_fields_are_rejected(self):
        category = TicketCategory()
        with self.assertRaises(ValidationError) as context:
            category.full_clean()
        message_dict = context.exception.message_dict
        for field_name in ("event", "category_type", "total_quota"):
            with self.subTest(field=field_name):
                self.assertIn(field_name, message_dict)

    def test_string_representation(self):
        event = self.create_event(title="Graduation Ceremony")
        category = self.create_category(
            event,
            TicketCategory.CategoryType.STAFF,
        )
        self.assertEqual(
            str(category),
            "Graduation Ceremony - STAFF",
        )


class TicketCategoryAdminTests(TestCase):
    def test_ticket_category_is_registered_with_expected_configuration(self):
        model_admin = admin.site._registry[TicketCategory]
        self.assertIsInstance(model_admin, TicketCategoryAdmin)
        self.assertEqual(
            model_admin.list_display,
            (
                "id",
                "event",
                "category_type",
                "total_quota",
                "created_at",
                "updated_at",
            ),
        )
        self.assertEqual(model_admin.list_filter, ("category_type",))
        self.assertEqual(
            model_admin.search_fields,
            ("event__title", "event__organizer__email"),
        )
        self.assertEqual(model_admin.list_select_related, ("event",))

    def test_event_admin_exposes_ticket_category_inline(self):
        model_admin = admin.site._registry[Event]
        self.assertIsInstance(model_admin, EventAdmin)
        self.assertIn(TicketCategoryInline, model_admin.inlines)
        inline = model_admin.inlines[0]
        self.assertIs(inline.model, TicketCategory)


class TicketCategoryAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="category-api-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="category-api-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="category-api-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

        cls.published_own = cls.create_event(
            cls.organizer,
            "Published Own Event",
            Event.Status.PUBLISHED,
        )
        cls.draft_own = cls.create_event(
            cls.organizer,
            "Draft Own Event",
            Event.Status.DRAFT,
        )
        cls.cancelled_own = cls.create_event(
            cls.organizer,
            "Cancelled Own Event",
            Event.Status.CANCELLED,
        )
        cls.completed_own = cls.create_event(
            cls.organizer,
            "Completed Own Event",
            Event.Status.COMPLETED,
        )
        cls.published_other = cls.create_event(
            cls.other_organizer,
            "Published Other Event",
            Event.Status.PUBLISHED,
        )
        cls.draft_other = cls.create_event(
            cls.other_organizer,
            "Draft Other Event",
            Event.Status.DRAFT,
        )
        cls.cancelled_other = cls.create_event(
            cls.other_organizer,
            "Cancelled Other Event",
            Event.Status.CANCELLED,
        )

    @classmethod
    def create_event(cls, organizer, title, status_value):
        event = Event(
            organizer=organizer,
            title=title,
            location="Main Hall",
            start_date=cls.start,
            end_date=cls.end,
            status=status_value,
        )
        event.full_clean()
        event.save()
        return event

    def create_category(
        self,
        event,
        category_type=TicketCategory.CategoryType.STANDARD,
        total_quota=10,
    ):
        category = TicketCategory(
            event=event,
            category_type=category_type,
            total_quota=total_quota,
        )
        category.full_clean()
        category.save()
        return category

    def create_student(self, suffix):
        return User.objects.create_user(
            email=f"category-api-{suffix}@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )

    def create_confirmed_reservations(self, event, category, count):
        reservations = []
        for index in range(count):
            student = (
                self.student
                if index == 0
                else self.create_student(
                    f"{self._testMethodName}-{index}"
                )
            )
            reservations.append(
                create_reservation(student, event.pk, category.pk)
            )
        return reservations

    def client_for(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def categories_url(self, event_or_pk):
        pk = event_or_pk.pk if hasattr(event_or_pk, "pk") else event_or_pk
        return reverse(
            "ticket-category-list-create",
            kwargs={"event_id": pk},
        )

    def category_url(self, event_or_pk, category_or_pk):
        event_pk = (
            event_or_pk.pk
            if hasattr(event_or_pk, "pk")
            else event_or_pk
        )
        category_pk = (
            category_or_pk.pk
            if hasattr(category_or_pk, "pk")
            else category_or_pk
        )
        return reverse(
            "ticket-category-detail",
            kwargs={"event_id": event_pk, "category_id": category_pk},
        )

    def test_anonymous_user_cannot_access_ticket_category_endpoints(self):
        event = self.published_own
        category = self.create_category(event)
        client = self.client_for()
        requests = [
            ("get", self.categories_url(event), None),
            (
                "post",
                self.categories_url(event),
                {"category_type": "STAFF", "total_quota": 5},
            ),
            ("get", self.category_url(event, category), None),
            (
                "patch",
                self.category_url(event, category),
                {"total_quota": 20},
            ),
            ("delete", self.category_url(event, category), None),
        ]
        for method, url, payload in requests:
            with self.subTest(method=method, url=url):
                if payload is None:
                    response = getattr(client, method)(url)
                else:
                    response = getattr(client, method)(
                        url,
                        payload,
                        format="json",
                    )
                self.assertEqual(response.status_code, 401)
        category.refresh_from_db()
        self.assertEqual(category.total_quota, 10)

    def test_student_can_list_categories_of_published_event(self):
        staff = self.create_category(
            self.published_other,
            TicketCategory.CategoryType.STAFF,
            total_quota=5,
        )
        standard = self.create_category(
            self.published_other,
            TicketCategory.CategoryType.STANDARD,
            total_quota=20,
        )
        response = self.client_for(self.student).get(
            self.categories_url(self.published_other)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.data],
            [staff.id, standard.id],
        )
        self.assertEqual(
            [item["category_type"] for item in response.data],
            ["STAFF", "STANDARD"],
        )

    def test_student_can_retrieve_category_of_published_event(self):
        category = self.create_category(
            self.published_own,
            TicketCategory.CategoryType.STUDENT,
            total_quota=15,
        )
        response = self.client_for(self.student).get(
            self.category_url(self.published_own, category)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], category.id)
        self.assertEqual(response.data["event"], self.published_own.id)
        self.assertEqual(response.data["category_type"], "STUDENT")
        self.assertEqual(response.data["total_quota"], 15)
        self.assertEqual(
            set(response.data.keys()),
            {
                "id",
                "event",
                "category_type",
                "total_quota",
                "created_at",
                "updated_at",
            },
        )

    def test_student_cannot_access_categories_of_unpublished_events(self):
        client = self.client_for(self.student)
        unpublished_events = (
            self.draft_own,
            self.cancelled_own,
            self.completed_own,
            self.draft_other,
            self.cancelled_other,
        )
        for event in unpublished_events:
            category = self.create_category(event)
            with self.subTest(event=event.title):
                list_response = client.get(self.categories_url(event))
                self.assertEqual(list_response.status_code, 404)

                detail_response = client.get(
                    self.category_url(event, category)
                )
                self.assertEqual(detail_response.status_code, 404)

    def test_student_cannot_create_category(self):
        initial_count = TicketCategory.objects.count()
        response = self.client_for(self.student).post(
            self.categories_url(self.published_own),
            {"category_type": "STANDARD", "total_quota": 10},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.data)
        self.assertEqual(TicketCategory.objects.count(), initial_count)

    def test_student_cannot_update_category(self):
        category = self.create_category(self.published_own, total_quota=10)
        response = self.client_for(self.student).patch(
            self.category_url(self.published_own, category),
            {"total_quota": 99},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.data)
        category.refresh_from_db()
        self.assertEqual(category.total_quota, 10)

    def test_student_cannot_delete_category(self):
        category = self.create_category(self.published_own, total_quota=10)
        response = self.client_for(self.student).delete(
            self.category_url(self.published_own, category)
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.data)
        self.assertTrue(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )

    def test_organizer_can_list_categories_of_own_events(self):
        client = self.client_for(self.organizer)
        category_standard = self.create_category(
            self.draft_own,
            TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        category_student = self.create_category(
            self.draft_own,
            TicketCategory.CategoryType.STUDENT,
            total_quota=5,
        )
        cancelled_category = self.create_category(self.cancelled_own)
        for event, expected_ids in (
            (self.draft_own, [category_standard.id, category_student.id]),
            (self.cancelled_own, [cancelled_category.id]),
        ):
            with self.subTest(event=event.title):
                response = client.get(self.categories_url(event))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [item["id"] for item in response.data],
                    expected_ids,
                )

    def test_organizer_can_list_published_event_from_another_organizer(self):
        category = self.create_category(self.published_other)
        response = self.client_for(self.organizer).get(
            self.categories_url(self.published_other)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.data],
            [category.id],
        )

    def test_organizer_can_create_category_for_own_event(self):
        response = self.client_for(self.organizer).post(
            self.categories_url(self.draft_own),
            {"category_type": "STANDARD", "total_quota": 100},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["event"], self.draft_own.id)
        self.assertEqual(response.data["category_type"], "STANDARD")
        self.assertEqual(response.data["total_quota"], 100)
        category = TicketCategory.objects.get(pk=response.data["id"])
        self.assertEqual(category.event, self.draft_own)
        self.assertEqual(category.category_type, "STANDARD")
        self.assertEqual(category.total_quota, 100)

    def test_organizer_can_retrieve_own_draft_category(self):
        category = self.create_category(self.draft_own)
        response = self.client_for(self.organizer).get(
            self.category_url(self.draft_own, category)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], category.id)
        self.assertEqual(response.data["event"], self.draft_own.id)

    def test_organizer_can_partially_update_own_category(self):
        category = self.create_category(
            self.draft_own,
            TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        original_created_at = category.created_at
        response = self.client_for(self.organizer).patch(
            self.category_url(self.draft_own, category),
            {"total_quota": 25},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["category_type"], "STANDARD")
        self.assertEqual(response.data["total_quota"], 25)
        category.refresh_from_db()
        self.assertEqual(category.category_type, "STANDARD")
        self.assertEqual(category.total_quota, 25)
        self.assertEqual(category.event, self.draft_own)
        self.assertEqual(category.created_at, original_created_at)

    def test_organizer_can_update_category_type_and_quota(self):
        category = self.create_category(
            self.draft_own,
            TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        response = self.client_for(self.organizer).patch(
            self.category_url(self.draft_own, category),
            {"category_type": "STAFF", "total_quota": 50},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["event"], self.draft_own.id)
        self.assertEqual(response.data["category_type"], "STAFF")
        self.assertEqual(response.data["total_quota"], 50)
        category.refresh_from_db()
        self.assertEqual(category.category_type, "STAFF")
        self.assertEqual(category.total_quota, 50)
        self.assertEqual(category.event, self.draft_own)

    def test_organizer_can_delete_own_category(self):
        category = self.create_category(self.draft_own)
        response = self.client_for(self.organizer).delete(
            self.category_url(self.draft_own, category)
        )
        self.assertEqual(response.status_code, 204)
        self.assertIsNone(response.data)
        self.assertEqual(response.content, b"")
        self.assertFalse(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )

    def test_organizer_can_delete_category_without_reservations(self):
        event = self.published_own
        referenced = self.create_category(
            event,
            TicketCategory.CategoryType.STANDARD,
            total_quota=5,
        )
        unreferenced = self.create_category(
            event,
            TicketCategory.CategoryType.STAFF,
            total_quota=5,
        )
        reservation = self.create_confirmed_reservations(
            event,
            referenced,
            1,
        )[0]
        ticket = Ticket.objects.get(reservation=reservation)

        response = self.client_for(self.organizer).delete(
            self.category_url(event, unreferenced)
        )

        self.assertEqual(response.status_code, 204)
        self.assertIsNone(response.data)
        self.assertEqual(response.content, b"")
        self.assertFalse(
            TicketCategory.objects.filter(pk=unreferenced.pk).exists()
        )
        self.assertTrue(
            TicketCategory.objects.filter(pk=referenced.pk).exists()
        )
        self.assertTrue(Reservation.objects.filter(pk=reservation.pk).exists())
        self.assertTrue(Ticket.objects.filter(pk=ticket.pk).exists())

    def test_organizer_cannot_delete_category_referenced_by_reservation(self):
        event = self.published_own
        category = self.create_category(event, total_quota=5)
        reservation = self.create_confirmed_reservations(
            event,
            category,
            1,
        )[0]
        ticket = Ticket.objects.get(reservation=reservation)

        response = self.client_for(self.organizer).delete(
            self.category_url(event, category)
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.data,
            {
                "detail": (
                    "This ticket category cannot be deleted because it is "
                    "referenced by existing reservations."
                )
            },
        )
        self.assertTrue(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertEqual(reservation.category_id, category.pk)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertEqual(ticket.reservation_id, reservation.pk)
        self.assertIsNone(ticket.used_at)
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())

    def test_organizer_cannot_delete_category_of_cancelled_reservation(self):
        event = self.published_own
        category = self.create_category(event, total_quota=5)
        reservation = self.create_confirmed_reservations(
            event,
            category,
            1,
        )[0]
        ticket = Ticket.objects.get(reservation=reservation)
        cancel_reservation(self.student, reservation.pk)
        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CANCELLED)
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)

        response = self.client_for(self.organizer).delete(
            self.category_url(event, category)
        )

        self.assertEqual(response.status_code, 409)
        self.assertTrue(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CANCELLED)
        self.assertIsNotNone(reservation.cancelled_at)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)

    def test_protected_category_deletion_preserves_role_and_ownership(self):
        event = self.published_own
        category = self.create_category(event, total_quota=5)
        reservation = self.create_confirmed_reservations(
            event,
            category,
            1,
        )[0]
        ticket = Ticket.objects.get(reservation=reservation)
        url = self.category_url(event, category)

        anonymous_response = self.client_for().delete(url)
        student_response = self.client_for(self.student).delete(url)
        other_organizer_response = self.client_for(
            self.other_organizer
        ).delete(url)

        self.assertEqual(anonymous_response.status_code, 401)
        self.assertEqual(student_response.status_code, 403)
        self.assertIn("detail", student_response.data)
        self.assertEqual(other_organizer_response.status_code, 404)
        self.assertIn("detail", other_organizer_response.data)
        self.assertTrue(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        self.assertTrue(Reservation.objects.filter(pk=reservation.pk).exists())
        self.assertTrue(Ticket.objects.filter(pk=ticket.pk).exists())

    def test_organizer_cannot_access_another_organizers_unpublished_event(self):
        category = self.create_category(
            self.draft_other,
            TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        client = self.client_for(self.organizer)
        self.assertEqual(
            client.get(self.categories_url(self.draft_other)).status_code,
            404,
        )
        self.assertEqual(
            client.get(
                self.category_url(self.draft_other, category)
            ).status_code,
            404,
        )
        create_response = client.post(
            self.categories_url(self.draft_other),
            {"category_type": "STAFF", "total_quota": 5},
            format="json",
        )
        self.assertEqual(create_response.status_code, 404)
        update_response = client.patch(
            self.category_url(self.draft_other, category),
            {"total_quota": 99},
            format="json",
        )
        self.assertEqual(update_response.status_code, 404)
        delete_response = client.delete(
            self.category_url(self.draft_other, category)
        )
        self.assertEqual(delete_response.status_code, 404)
        category.refresh_from_db()
        self.assertEqual(category.total_quota, 10)
        self.assertEqual(TicketCategory.objects.filter(event=self.draft_other).count(), 1)

    def test_organizer_cannot_manage_another_organizers_published_event(self):
        category = self.create_category(self.published_other)
        client = self.client_for(self.organizer)
        create_response = client.post(
            self.categories_url(self.published_other),
            {"category_type": "STAFF", "total_quota": 5},
            format="json",
        )
        self.assertEqual(create_response.status_code, 404)
        update_response = client.patch(
            self.category_url(self.published_other, category),
            {"total_quota": 99},
            format="json",
        )
        self.assertEqual(update_response.status_code, 404)
        delete_response = client.delete(
            self.category_url(self.published_other, category)
        )
        self.assertEqual(delete_response.status_code, 404)
        category.refresh_from_db()
        self.assertEqual(category.total_quota, 10)
        self.assertEqual(TicketCategory.objects.filter(event=self.published_other).count(), 1)

    def test_nonexistent_event_returns_404(self):
        event_pk = 999999
        category_pk = 999999
        client = self.client_for(self.organizer)
        requests = [
            ("get", self.categories_url(event_pk), None),
            (
                "post",
                self.categories_url(event_pk),
                {"category_type": "STANDARD", "total_quota": 10},
            ),
            ("get", self.category_url(event_pk, category_pk), None),
            (
                "patch",
                self.category_url(event_pk, category_pk),
                {"total_quota": 20},
            ),
            ("delete", self.category_url(event_pk, category_pk), None),
        ]
        for method, url, payload in requests:
            with self.subTest(method=method, url=url):
                if payload is None:
                    response = getattr(client, method)(url)
                else:
                    response = getattr(client, method)(
                        url,
                        payload,
                        format="json",
                    )
                self.assertEqual(response.status_code, 404)

    def test_nonexistent_category_returns_404(self):
        client = self.client_for(self.organizer)
        requests = [
            ("get", self.category_url(self.draft_own, 999999), None),
            (
                "patch",
                self.category_url(self.draft_own, 999999),
                {"total_quota": 20},
            ),
            ("delete", self.category_url(self.draft_own, 999999), None),
        ]
        for method, url, payload in requests:
            with self.subTest(method=method):
                if payload is None:
                    response = getattr(client, method)(url)
                else:
                    response = getattr(client, method)(
                        url,
                        payload,
                        format="json",
                    )
                self.assertEqual(response.status_code, 404)

    def test_category_from_another_event_returns_404(self):
        category = self.create_category(self.draft_own)
        client = self.client_for(self.organizer)
        url = self.category_url(self.published_own, category)
        self.assertEqual(client.get(url).status_code, 404)
        self.assertEqual(
            client.patch(url, {"total_quota": 50}, format="json").status_code,
            404,
        )
        self.assertEqual(client.delete(url).status_code, 404)
        category.refresh_from_db()
        self.assertEqual(category.event, self.draft_own)
        self.assertEqual(category.total_quota, 10)

    def test_create_rejects_invalid_category_type(self):
        response = self.client_for(self.organizer).post(
            self.categories_url(self.draft_own),
            {"category_type": "INVALID", "total_quota": 10},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("category_type", response.data)
        self.assertEqual(
            TicketCategory.objects.filter(event=self.draft_own).count(),
            0,
        )

    def test_create_rejects_zero_and_negative_quota(self):
        client = self.client_for(self.organizer)
        for quota in (0, -1):
            with self.subTest(quota=quota):
                response = client.post(
                    self.categories_url(self.draft_own),
                    {"category_type": "STANDARD", "total_quota": quota},
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("total_quota", response.data)
        self.assertEqual(
            TicketCategory.objects.filter(event=self.draft_own).count(),
            0,
        )

    def test_create_rejects_missing_required_fields(self):
        client = self.client_for(self.organizer)
        cases = [
            ("category_type", {"total_quota": 10}),
            ("total_quota", {"category_type": "STANDARD"}),
        ]
        for missing_field, payload in cases:
            with self.subTest(missing_field=missing_field):
                response = client.post(
                    self.categories_url(self.draft_own),
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(missing_field, response.data)
        self.assertEqual(
            TicketCategory.objects.filter(event=self.draft_own).count(),
            0,
        )

    def test_create_rejects_duplicate_category_type(self):
        self.create_category(
            self.draft_own,
            TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        response = self.client_for(self.organizer).post(
            self.categories_url(self.draft_own),
            {"category_type": "STANDARD", "total_quota": 20},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("category_type", response.data)
        self.assertEqual(
            response.data["category_type"],
            ["A ticket category of this type already exists for this event."],
        )
        self.assertEqual(
            TicketCategory.objects.filter(event=self.draft_own).count(),
            1,
        )

    def test_update_rejects_duplicate_category_type(self):
        standard = self.create_category(
            self.draft_own,
            TicketCategory.CategoryType.STANDARD,
        )
        self.create_category(
            self.draft_own,
            TicketCategory.CategoryType.STUDENT,
        )
        response = self.client_for(self.organizer).patch(
            self.category_url(self.draft_own, standard),
            {"category_type": "STUDENT"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("category_type", response.data)
        standard.refresh_from_db()
        self.assertEqual(standard.category_type, "STANDARD")

    def test_update_rejects_invalid_values(self):
        category = self.create_category(
            self.draft_own,
            TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        client = self.client_for(self.organizer)
        cases = [
            ("category_type", {"category_type": "INVALID"}),
            ("total_quota", {"total_quota": 0}),
            ("total_quota", {"total_quota": -5}),
        ]
        for field_name, payload in cases:
            with self.subTest(field=field_name, payload=payload):
                response = client.patch(
                    self.category_url(self.draft_own, category),
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(field_name, response.data)
                category.refresh_from_db()
                self.assertEqual(category.category_type, "STANDARD")
                self.assertEqual(category.total_quota, 10)

    def test_different_category_types_allowed_for_same_event(self):
        client = self.client_for(self.organizer)
        created_ids = []
        for category_type in ("STANDARD", "STUDENT", "STAFF"):
            with self.subTest(category_type=category_type):
                response = client.post(
                    self.categories_url(self.draft_own),
                    {"category_type": category_type, "total_quota": 10},
                    format="json",
                )
                self.assertEqual(response.status_code, 201, response.data)
                created_ids.append(response.data["id"])
        self.assertEqual(len(set(created_ids)), 3)
        self.assertEqual(
            TicketCategory.objects.filter(event=self.draft_own).count(),
            3,
        )

    def test_same_category_type_allowed_for_different_events(self):
        client = self.client_for(self.organizer)
        first_response = client.post(
            self.categories_url(self.published_own),
            {"category_type": "STANDARD", "total_quota": 10},
            format="json",
        )
        second_response = client.post(
            self.categories_url(self.draft_own),
            {"category_type": "STANDARD", "total_quota": 20},
            format="json",
        )
        self.assertEqual(first_response.status_code, 201, first_response.data)
        self.assertEqual(second_response.status_code, 201, second_response.data)
        self.assertNotEqual(
            first_response.data["event"],
            second_response.data["event"],
        )

    def test_protected_fields_rejected_on_create(self):
        invalid_payload = {
            "category_type": "STANDARD",
            "total_quota": 10,
            "id": 999999,
            "event": self.published_other.id,
            "created_at": "2000-01-01T00:00:00Z",
            "updated_at": "2000-01-01T00:00:00Z",
        }
        response = self.client_for(self.organizer).post(
            self.categories_url(self.draft_own),
            invalid_payload,
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        for field_name in ("id", "event", "created_at", "updated_at"):
            with self.subTest(field=field_name):
                self.assertIn(field_name, response.data)
                self.assertEqual(
                    response.data[field_name],
                    ["This field is read-only."],
                )
        self.assertEqual(
            TicketCategory.objects.filter(event=self.draft_own).count(),
            0,
        )

    def test_protected_fields_rejected_even_with_missing_required_fields(self):
        response = self.client_for(self.organizer).post(
            self.categories_url(self.draft_own),
            {"event": self.published_other.id},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("event", response.data)
        self.assertEqual(
            response.data["event"],
            ["This field is read-only."],
        )

    def test_protected_fields_rejected_on_update(self):
        category = self.create_category(
            self.draft_own,
            TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        original_created_at = category.created_at
        original_updated_at = category.updated_at
        payload = {
            "category_type": "STAFF",
            "total_quota": 50,
            "id": 999999,
            "event": self.published_other.id,
            "created_at": "2000-01-01T00:00:00Z",
            "updated_at": "2000-01-01T00:00:00Z",
        }
        response = self.client_for(self.organizer).patch(
            self.category_url(self.draft_own, category),
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        for field_name in ("id", "event", "created_at", "updated_at"):
            with self.subTest(field=field_name):
                self.assertIn(field_name, response.data)
                self.assertEqual(
                    response.data[field_name],
                    ["This field is read-only."],
                )
        category.refresh_from_db()
        self.assertEqual(category.id, category.pk)
        self.assertEqual(category.event, self.draft_own)
        self.assertEqual(category.category_type, "STANDARD")
        self.assertEqual(category.total_quota, 10)
        self.assertEqual(category.created_at, original_created_at)
        self.assertEqual(category.updated_at, original_updated_at)

    def test_event_id_cannot_be_changed_through_update_data(self):
        category = self.create_category(self.draft_own)
        response = self.client_for(self.organizer).patch(
            self.category_url(self.draft_own, category),
            {"event": self.published_other.id, "total_quota": 20},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("event", response.data)
        category.refresh_from_db()
        self.assertEqual(category.event, self.draft_own)
        self.assertEqual(category.total_quota, 10)

    def test_list_returns_empty_list_when_event_has_no_categories(self):
        response = self.client_for(self.student).get(
            self.categories_url(self.published_own)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_category_response_has_no_price_or_remaining_quota_fields(self):
        category = self.create_category(self.published_own)
        response = self.client_for(self.student).get(
            self.category_url(self.published_own, category)
        )
        self.assertEqual(response.status_code, 200)
        for forbidden_field in (
            "price",
            "payment",
            "remaining_quantity",
            "remaining_quota",
        ):
            with self.subTest(field=forbidden_field):
                self.assertNotIn(forbidden_field, response.data)

    def test_update_rejects_quota_below_confirmed_reservations(self):
        event = self.create_event(
            self.organizer,
            "Quota Reduction Reject Event",
            Event.Status.PUBLISHED,
        )
        category = self.create_category(event, total_quota=10)
        self.create_confirmed_reservations(event, category, 2)

        response = self.client_for(self.organizer).patch(
            self.category_url(event, category),
            {"total_quota": 1},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["total_quota"],
            [
                "Total quota cannot be lower than the number of confirmed "
                "reservations."
            ],
        )
        category.refresh_from_db()
        self.assertEqual(category.total_quota, 10)

    def test_update_accepts_quota_equal_to_confirmed_reservations(self):
        event = self.create_event(
            self.organizer,
            "Quota Reduction Equal Event",
            Event.Status.PUBLISHED,
        )
        category = self.create_category(event, total_quota=10)
        self.create_confirmed_reservations(event, category, 2)

        response = self.client_for(self.organizer).patch(
            self.category_url(event, category),
            {"total_quota": 2},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["total_quota"], 2)
        category.refresh_from_db()
        self.assertEqual(category.total_quota, 2)

    def test_update_accepts_quota_above_confirmed_reservations(self):
        event = self.create_event(
            self.organizer,
            "Quota Reduction Above Event",
            Event.Status.PUBLISHED,
        )
        category = self.create_category(event, total_quota=10)
        self.create_confirmed_reservations(event, category, 2)

        response = self.client_for(self.organizer).patch(
            self.category_url(event, category),
            {"total_quota": 3},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["total_quota"], 3)
        category.refresh_from_db()
        self.assertEqual(category.total_quota, 3)

    def test_cancelled_reservations_do_not_count_toward_quota_floor(self):
        event = self.create_event(
            self.organizer,
            "Quota Reduction Cancelled Event",
            Event.Status.PUBLISHED,
        )
        category = self.create_category(event, total_quota=10)
        reservations = self.create_confirmed_reservations(
            event,
            category,
            2,
        )
        cancel_reservation(
            reservations[0].student,
            reservations[0].pk,
        )

        response = self.client_for(self.organizer).patch(
            self.category_url(event, category),
            {"total_quota": 1},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["total_quota"], 1)
        category.refresh_from_db()
        self.assertEqual(category.total_quota, 1)
        reservations[0].refresh_from_db()
        self.assertEqual(
            reservations[0].status,
            Reservation.Status.CANCELLED,
        )

    def test_used_tickets_on_confirmed_reservations_count_toward_quota_floor(
        self,
    ):
        event = self.create_event(
            self.organizer,
            "Quota Reduction Used Ticket Event",
            Event.Status.PUBLISHED,
        )
        category = self.create_category(event, total_quota=10)
        reservations = self.create_confirmed_reservations(
            event,
            category,
            2,
        )
        ticket = reservations[0].ticket
        result = scan_ticket(
            self.organizer,
            generate_ticket_qr_payload(ticket),
        )
        self.assertEqual(result, TicketScanResult.ACCEPTED)
        ticket.refresh_from_db()
        reservations[0].refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.USED)
        self.assertEqual(
            reservations[0].status,
            Reservation.Status.CONFIRMED,
        )

        rejected = self.client_for(self.organizer).patch(
            self.category_url(event, category),
            {"total_quota": 1},
            format="json",
        )
        accepted = self.client_for(self.organizer).patch(
            self.category_url(event, category),
            {"total_quota": 2},
            format="json",
        )

        self.assertEqual(rejected.status_code, 400)
        self.assertIn("total_quota", rejected.data)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(accepted.data["total_quota"], 2)

    def test_other_organizer_cannot_reduce_quota_below_confirmed_count(self):
        event = self.create_event(
            self.other_organizer,
            "Quota Reduction Other Event",
            Event.Status.PUBLISHED,
        )
        category = self.create_category(event, total_quota=10)
        self.create_confirmed_reservations(event, category, 2)

        response = self.client_for(self.organizer).patch(
            self.category_url(event, category),
            {"total_quota": 1},
            format="json",
        )

        self.assertEqual(response.status_code, 404)
        category.refresh_from_db()
        self.assertEqual(category.total_quota, 10)


class ReservationModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="reservation-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="reservation-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.other_student = User.objects.create_user(
            email="reservation-other-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def create_event(self, title="Reservation Event", organizer=None):
        event = Event(
            organizer=organizer or self.organizer,
            title=title,
            location="Main Hall",
            start_date=self.start,
            end_date=self.end,
        )
        event.full_clean()
        event.save()
        return event

    def create_category(
        self,
        event,
        category_type=TicketCategory.CategoryType.STANDARD,
        total_quota=10,
    ):
        category = TicketCategory(
            event=event,
            category_type=category_type,
            total_quota=total_quota,
        )
        category.full_clean()
        category.save()
        return category

    def make_reservation(
        self,
        *,
        student=None,
        event=None,
        category=None,
        **overrides,
    ):
        if event is None:
            event = self.create_event()
        if category is None:
            category = self.create_category(event)
        data = {
            "student": student or self.student,
            "event": event,
            "category": category,
        }
        data.update(overrides)
        return Reservation(**data)

    def create_reservation(
        self,
        *,
        student=None,
        event=None,
        category=None,
        **overrides,
    ):
        reservation = self.make_reservation(
            student=student,
            event=event,
            category=category,
            **overrides,
        )
        reservation.full_clean()
        reservation.save()
        return reservation

    def test_create_confirmed_reservation_with_defaults(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = Reservation(
            student=self.student,
            event=event,
            category=category,
        )
        reservation.full_clean()
        reservation.save()
        reservation.refresh_from_db()

        self.assertIsNotNone(reservation.pk)
        self.assertEqual(reservation.student, self.student)
        self.assertEqual(reservation.event, event)
        self.assertEqual(reservation.category, category)
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)
        self.assertIsNotNone(reservation.created_at)
        self.assertIsNotNone(reservation.updated_at)

    def test_reservation_related_names(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = self.create_reservation(event=event, category=category)

        self.assertEqual(list(self.student.reservations.all()), [reservation])
        self.assertEqual(list(event.reservations.all()), [reservation])
        self.assertEqual(list(category.reservations.all()), [reservation])
        self.assertEqual(
            self.student.reservations.get(pk=reservation.pk),
            reservation,
        )

    def test_expected_fields_and_field_types(self):
        self.assertEqual(
            {field.name for field in Reservation._meta.concrete_fields},
            {
                "id",
                "student",
                "event",
                "category",
                "status",
                "created_at",
                "updated_at",
                "cancelled_at",
            },
        )

        id_field = Reservation._meta.get_field("id")
        self.assertIsInstance(id_field, models.BigAutoField)
        self.assertTrue(id_field.primary_key)

        student_field = Reservation._meta.get_field("student")
        self.assertIsInstance(student_field, models.ForeignKey)
        self.assertIs(student_field.related_model, User)
        self.assertIs(student_field.remote_field.on_delete, models.PROTECT)
        self.assertEqual(student_field.remote_field.related_name, "reservations")

        event_field = Reservation._meta.get_field("event")
        self.assertIsInstance(event_field, models.ForeignKey)
        self.assertIs(event_field.related_model, Event)
        self.assertIs(event_field.remote_field.on_delete, models.CASCADE)
        self.assertEqual(event_field.remote_field.related_name, "reservations")

        category_field = Reservation._meta.get_field("category")
        self.assertIsInstance(category_field, models.ForeignKey)
        self.assertIs(category_field.related_model, TicketCategory)
        self.assertIs(category_field.remote_field.on_delete, models.PROTECT)
        self.assertEqual(category_field.remote_field.related_name, "reservations")

        status_field = Reservation._meta.get_field("status")
        self.assertIsInstance(status_field, models.CharField)
        self.assertEqual(status_field.max_length, 20)
        self.assertEqual(list(status_field.choices), list(Reservation.Status.choices))
        self.assertEqual(status_field.default, Reservation.Status.CONFIRMED)

        created_at_field = Reservation._meta.get_field("created_at")
        self.assertIsInstance(created_at_field, models.DateTimeField)
        self.assertTrue(created_at_field.auto_now_add)

        updated_at_field = Reservation._meta.get_field("updated_at")
        self.assertIsInstance(updated_at_field, models.DateTimeField)
        self.assertTrue(updated_at_field.auto_now)

        cancelled_at_field = Reservation._meta.get_field("cancelled_at")
        self.assertIsInstance(cancelled_at_field, models.DateTimeField)
        self.assertTrue(cancelled_at_field.null)
        self.assertTrue(cancelled_at_field.blank)
        self.assertIsNone(Reservation().cancelled_at)

        for forbidden_field in (
            "price",
            "payment",
            "remaining_quantity",
            "reserved_quantity",
            "available_quantity",
        ):
            with self.subTest(field=forbidden_field):
                with self.assertRaises(FieldDoesNotExist):
                    Reservation._meta.get_field(forbidden_field)

    def test_status_choices_are_defined(self):
        self.assertEqual(
            list(Reservation.Status.values),
            ["CONFIRMED", "CANCELLED"],
        )
        self.assertNotEqual(
            set(Reservation.Status.values),
            set(User.Role.values),
        )

    def test_missing_required_relationships_are_rejected(self):
        reservation = Reservation()
        with self.assertRaises(ValidationError) as context:
            reservation.full_clean()
        message_dict = context.exception.message_dict
        for field_name in ("student", "event", "category"):
            with self.subTest(field=field_name):
                self.assertIn(field_name, message_dict)

    def test_nonexistent_relationship_ids_are_rejected(self):
        reservation = Reservation(
            student_id=999991,
            event_id=999992,
            category_id=999993,
        )
        with self.assertRaises(ValidationError) as context:
            reservation.full_clean()
        message_dict = context.exception.message_dict
        for field_name in ("student", "event", "category"):
            with self.subTest(field=field_name):
                self.assertIn(field_name, message_dict)

    def test_organizer_cannot_own_reservation(self):
        reservation = self.make_reservation(student=self.organizer)
        with self.assertRaises(ValidationError) as context:
            reservation.full_clean()
        message_dict = context.exception.message_dict
        self.assertIn("student", message_dict)
        self.assertIn(
            "Student must have the STUDENT role.",
            message_dict["student"],
        )

    def test_category_from_same_event_is_accepted(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = self.create_reservation(event=event, category=category)
        self.assertEqual(reservation.category.event_id, reservation.event_id)

    def test_category_from_another_event_is_rejected(self):
        event = self.create_event(title="Event A")
        other_event = self.create_event(title="Event B")
        other_category = self.create_category(other_event)
        reservation = self.make_reservation(
            event=event,
            category=other_category,
        )
        with self.assertRaises(ValidationError) as context:
            reservation.full_clean()
        message_dict = context.exception.message_dict
        self.assertIn("category", message_dict)
        self.assertIn(
            "Selected category must belong to the selected event.",
            message_dict["category"],
        )

    def test_confirmed_reservation_without_cancelled_at_is_valid(self):
        reservation = self.create_reservation(
            status=Reservation.Status.CONFIRMED,
            cancelled_at=None,
        )
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)

    def test_confirmed_reservation_with_cancelled_at_is_rejected(self):
        reservation = self.make_reservation(
            status=Reservation.Status.CONFIRMED,
            cancelled_at=timezone.now(),
        )
        with self.assertRaises(ValidationError) as context:
            reservation.full_clean()
        message_dict = context.exception.message_dict
        self.assertIn("cancelled_at", message_dict)
        self.assertIn(
            "Confirmed reservations must not have a cancellation timestamp.",
            message_dict["cancelled_at"],
        )

    def test_cancelled_reservation_with_cancelled_at_is_valid(self):
        cancelled_at = timezone.now()
        reservation = self.create_reservation(
            status=Reservation.Status.CANCELLED,
            cancelled_at=cancelled_at,
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CANCELLED)
        self.assertEqual(reservation.cancelled_at, cancelled_at)

    def test_cancelled_reservation_without_cancelled_at_is_rejected(self):
        reservation = self.make_reservation(
            status=Reservation.Status.CANCELLED,
            cancelled_at=None,
        )
        with self.assertRaises(ValidationError) as context:
            reservation.full_clean()
        message_dict = context.exception.message_dict
        self.assertIn("cancelled_at", message_dict)
        self.assertIn(
            "Cancelled reservations must have a cancellation timestamp.",
            message_dict["cancelled_at"],
        )

    def test_invalid_status_rejected_by_validation(self):
        reservation = self.make_reservation(status="INVALID")
        with self.assertRaises(ValidationError) as context:
            reservation.full_clean()
        self.assertIn("status", context.exception.message_dict)

    def test_invalid_status_rejected_by_database_constraint(self):
        event = self.create_event()
        category = self.create_category(event)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Reservation.objects.create(
                    student=self.student,
                    event=event,
                    category=category,
                    status="INVALID",
                    cancelled_at=None,
                )

    def test_confirmed_with_cancelled_at_rejected_by_database_constraint(self):
        event = self.create_event()
        category = self.create_category(event)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Reservation.objects.create(
                    student=self.student,
                    event=event,
                    category=category,
                    status=Reservation.Status.CONFIRMED,
                    cancelled_at=timezone.now(),
                )

    def test_cancelled_without_cancelled_at_rejected_by_database_constraint(self):
        event = self.create_event()
        category = self.create_category(event)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Reservation.objects.create(
                    student=self.student,
                    event=event,
                    category=category,
                    status=Reservation.Status.CANCELLED,
                    cancelled_at=None,
                )

    def test_second_confirmed_reservation_rejected_by_validation(self):
        event = self.create_event()
        category = self.create_category(event)
        self.create_reservation(event=event, category=category)
        duplicate = self.make_reservation(event=event, category=category)
        with self.assertRaises(ValidationError) as context:
            duplicate.full_clean()
        self.assertIn(
            "uniq_active_reservation_student_event",
            str(context.exception),
        )
        self.assertEqual(
            Reservation.objects.filter(
                student=self.student,
                event=event,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )

    def test_second_confirmed_reservation_rejected_by_database_constraint(self):
        event = self.create_event()
        category = self.create_category(event)
        self.create_reservation(event=event, category=category)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Reservation.objects.create(
                    student=self.student,
                    event=event,
                    category=category,
                    status=Reservation.Status.CONFIRMED,
                )
        self.assertEqual(
            Reservation.objects.filter(
                student=self.student,
                event=event,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )

    def test_student_can_reserve_again_after_cancellation(self):
        event = self.create_event()
        category = self.create_category(event)
        first = self.create_reservation(event=event, category=category)
        first.status = Reservation.Status.CANCELLED
        first.cancelled_at = timezone.now()
        first.full_clean()
        first.save()

        second = self.create_reservation(event=event, category=category)
        first.refresh_from_db()
        self.assertEqual(first.status, Reservation.Status.CANCELLED)
        self.assertIsNotNone(first.cancelled_at)
        self.assertEqual(second.status, Reservation.Status.CONFIRMED)
        self.assertNotEqual(first.pk, second.pk)

    def test_multiple_cancelled_reservations_are_allowed(self):
        event = self.create_event()
        category = self.create_category(event)
        first = self.create_reservation(
            event=event,
            category=category,
            status=Reservation.Status.CANCELLED,
            cancelled_at=timezone.now() - timedelta(hours=2),
        )
        second = self.create_reservation(
            event=event,
            category=category,
            status=Reservation.Status.CANCELLED,
            cancelled_at=timezone.now() - timedelta(hours=1),
        )
        self.assertEqual(first.status, Reservation.Status.CANCELLED)
        self.assertEqual(second.status, Reservation.Status.CANCELLED)
        self.assertEqual(
            Reservation.objects.filter(
                student=self.student,
                event=event,
                status=Reservation.Status.CANCELLED,
            ).count(),
            2,
        )

    def test_different_students_can_reserve_same_event(self):
        event = self.create_event()
        category = self.create_category(event)
        first = self.create_reservation(
            student=self.student,
            event=event,
            category=category,
        )
        second = self.create_reservation(
            student=self.other_student,
            event=event,
            category=category,
        )
        self.assertNotEqual(first.student, second.student)
        self.assertEqual(
            Reservation.objects.filter(event=event).count(),
            2,
        )

    def test_student_can_reserve_different_events(self):
        first_event = self.create_event(title="First Event")
        first_category = self.create_category(first_event)
        second_event = self.create_event(title="Second Event")
        second_category = self.create_category(second_event)

        first = self.create_reservation(
            event=first_event,
            category=first_category,
        )
        second = self.create_reservation(
            event=second_event,
            category=second_category,
        )
        self.assertNotEqual(first.event, second.event)
        self.assertEqual(
            Reservation.objects.filter(student=self.student).count(),
            2,
        )

    def test_different_categories_same_event_reject_duplicate_active(self):
        event = self.create_event()
        standard = self.create_category(
            event,
            TicketCategory.CategoryType.STANDARD,
        )
        student_category = self.create_category(
            event,
            TicketCategory.CategoryType.STUDENT,
        )
        self.create_reservation(event=event, category=standard)

        duplicate = self.make_reservation(event=event, category=student_category)
        with self.assertRaises(ValidationError):
            duplicate.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Reservation.objects.create(
                    student=self.student,
                    event=event,
                    category=student_category,
                    status=Reservation.Status.CONFIRMED,
                )
        self.assertEqual(
            Reservation.objects.filter(
                student=self.student,
                event=event,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )

    def test_database_constraints_are_defined(self):
        constraints = Reservation._meta.constraints
        unique_constraints = [
            constraint
            for constraint in constraints
            if isinstance(constraint, models.UniqueConstraint)
        ]
        check_constraints = [
            constraint
            for constraint in constraints
            if isinstance(constraint, models.CheckConstraint)
        ]
        self.assertEqual(len(unique_constraints), 1)
        unique_constraint = unique_constraints[0]
        self.assertEqual(
            unique_constraint.name,
            "uniq_active_reservation_student_event",
        )
        self.assertEqual(unique_constraint.fields, ("student", "event"))
        self.assertEqual(
            unique_constraint.condition,
            models.Q(status="CONFIRMED"),
        )
        self.assertEqual(
            {constraint.name for constraint in check_constraints},
            {
                "reservation_status_valid",
                "reservation_cancelled_at_consistent",
            },
        )

    def test_deleting_student_with_reservations_is_protected(self):
        reservation = self.create_reservation()
        with self.assertRaises(ProtectedError):
            self.student.delete()
        self.assertTrue(User.objects.filter(pk=self.student.pk).exists())
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )

    def test_deleting_category_with_reservations_is_protected(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = self.create_reservation(event=event, category=category)
        with self.assertRaises(ProtectedError):
            category.delete()
        self.assertTrue(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())

    def test_deleting_event_cascades_to_its_reservations(self):
        event = self.create_event(title="Event To Delete")
        category = self.create_category(event)
        reservation = self.create_reservation(event=event, category=category)

        other_event = self.create_event(title="Other Event")
        other_category = self.create_category(other_event)
        other_reservation = self.create_reservation(
            student=self.other_student,
            event=other_event,
            category=other_category,
        )

        event.delete()

        self.assertFalse(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertFalse(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        self.assertTrue(
            Reservation.objects.filter(pk=other_reservation.pk).exists()
        )
        self.assertTrue(
            TicketCategory.objects.filter(pk=other_category.pk).exists()
        )
        self.assertTrue(Event.objects.filter(pk=other_event.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.student.pk).exists())

    def test_event_queryset_delete_cascades_to_reservations(self):
        event = self.create_event(title="Queryset Delete Event")
        category = self.create_category(event)
        reservation = self.create_reservation(event=event, category=category)

        other_event = self.create_event(title="Other Queryset Event")
        other_category = self.create_category(other_event)
        other_reservation = self.create_reservation(
            student=self.other_student,
            event=other_event,
            category=other_category,
        )

        Event.objects.filter(pk=event.pk).delete()

        self.assertFalse(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertFalse(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        self.assertTrue(
            Reservation.objects.filter(pk=other_reservation.pk).exists()
        )
        self.assertTrue(
            TicketCategory.objects.filter(pk=other_category.pk).exists()
        )
        self.assertTrue(Event.objects.filter(pk=other_event.pk).exists())

    def test_deleting_unrelated_category_and_event_behaves_correctly(self):
        event = self.create_event(title="Reserved Event")
        reserved_category = self.create_category(event)
        unused_category = self.create_category(
            event,
            TicketCategory.CategoryType.STUDENT,
        )
        reservation = self.create_reservation(
            event=event,
            category=reserved_category,
        )

        unused_category.delete()
        self.assertFalse(
            TicketCategory.objects.filter(pk=unused_category.pk).exists()
        )
        self.assertTrue(
            TicketCategory.objects.filter(pk=reserved_category.pk).exists()
        )
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())

        unrelated_event = self.create_event(title="Unrelated Event")
        unrelated_category = self.create_category(unrelated_event)
        unrelated_event.delete()
        self.assertFalse(
            Event.objects.filter(pk=unrelated_event.pk).exists()
        )
        self.assertFalse(
            TicketCategory.objects.filter(pk=unrelated_category.pk).exists()
        )
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )


class ReservationAdminTests(TestCase):
    def test_reservation_is_registered_with_expected_configuration(self):
        model_admin = admin.site._registry[Reservation]
        self.assertIsInstance(model_admin, ReservationAdmin)
        self.assertEqual(
            model_admin.list_display,
            (
                "id",
                "student",
                "event",
                "category",
                "status",
                "created_at",
                "cancelled_at",
            ),
        )
        self.assertEqual(
            model_admin.list_filter,
            ("status", "created_at"),
        )
        self.assertEqual(
            model_admin.search_fields,
            ("student__email", "event__title"),
        )
        self.assertEqual(
            model_admin.list_select_related,
            ("student", "event", "category"),
        )
        self.assertEqual(model_admin.date_hierarchy, "created_at")
        self.assertEqual(
            model_admin.readonly_fields,
            ("id", "created_at", "updated_at"),
        )


class ReservationServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="service-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="service-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.other_student = User.objects.create_user(
            email="service-other-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.inactive_student = User.objects.create_user(
            email="service-inactive-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
            is_active=False,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def create_event(
        self,
        *,
        title="Service Event",
        status=Event.Status.PUBLISHED,
        start_date=None,
        end_date=None,
        registration_deadline=None,
        organizer=None,
    ):
        start_date = start_date or self.start
        end_date = end_date or (start_date + timedelta(hours=3))
        event = Event(
            organizer=organizer or self.organizer,
            title=title,
            location="Main Hall",
            start_date=start_date,
            end_date=end_date,
            registration_deadline=registration_deadline,
            status=status,
        )
        event.full_clean()
        event.save()
        return event

    def create_category(
        self,
        event,
        category_type=TicketCategory.CategoryType.STANDARD,
        total_quota=10,
    ):
        category = TicketCategory(
            event=event,
            category_type=category_type,
            total_quota=total_quota,
        )
        category.full_clean()
        category.save()
        return category

    def create_extra_student(self, email="service-extra-student@example.com"):
        return User.objects.create_user(
            email=email,
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )

    def test_student_can_create_reservation(self):
        event = self.create_event()
        category = self.create_category(event)

        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )

        self.assertIsNotNone(reservation.pk)
        self.assertEqual(reservation.student_id, self.student.pk)
        self.assertEqual(reservation.event_id, event.pk)
        self.assertEqual(reservation.category_id, category.pk)
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)
        self.assertIsNotNone(reservation.created_at)
        self.assertIsNotNone(reservation.updated_at)

        stored = Reservation.objects.get(pk=reservation.pk)
        self.assertEqual(stored.student, self.student)
        self.assertEqual(stored.event, event)
        self.assertEqual(stored.category, category)
        self.assertEqual(stored.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(stored.cancelled_at)

    def test_organizer_cannot_create_reservation(self):
        event = self.create_event()
        category = self.create_category(event)

        with self.assertRaises(ReservationPermissionError):
            create_reservation(self.organizer, event.pk, category.pk)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_inactive_student_cannot_create_reservation(self):
        event = self.create_event()
        category = self.create_category(event)

        with self.assertRaises(ReservationPermissionError):
            create_reservation(self.inactive_student, event.pk, category.pk)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_anonymous_user_cannot_create_reservation(self):
        event = self.create_event()
        category = self.create_category(event)

        with self.assertRaises(ReservationPermissionError):
            create_reservation(AnonymousUser(), event.pk, category.pk)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_non_published_events_are_rejected(self):
        for status_value in (
            Event.Status.DRAFT,
            Event.Status.CANCELLED,
            Event.Status.COMPLETED,
        ):
            with self.subTest(status=status_value):
                event = self.create_event(
                    title=f"{status_value} Event",
                    status=status_value,
                )
                category = self.create_category(event)

                with self.assertRaises(ReservationValidationError):
                    create_reservation(
                        self.student,
                        event.pk,
                        category.pk,
                    )

        self.assertEqual(Reservation.objects.count(), 0)

    def test_reservation_after_registration_deadline_is_rejected(self):
        fixed_now = timezone.now()
        event = self.create_event(
            start_date=fixed_now + timedelta(days=2),
            end_date=fixed_now + timedelta(days=3),
            registration_deadline=fixed_now,
        )
        category = self.create_category(event)

        with patch(
            "events.services.timezone.now",
            return_value=fixed_now + timedelta(seconds=1),
        ):
            with self.assertRaises(ReservationValidationError):
                create_reservation(self.student, event.pk, category.pk)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_reservation_exactly_at_registration_deadline_is_allowed(self):
        fixed_now = timezone.now()
        event = self.create_event(
            start_date=fixed_now + timedelta(days=2),
            end_date=fixed_now + timedelta(days=3),
            registration_deadline=fixed_now,
        )
        category = self.create_category(event)

        with patch(
            "events.services.timezone.now",
            return_value=fixed_now,
        ):
            reservation = create_reservation(
                self.student,
                event.pk,
                category.pk,
            )

        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )

    def test_reservation_after_event_start_without_deadline_is_rejected(self):
        fixed_now = timezone.now()
        event = self.create_event(
            start_date=fixed_now,
            end_date=fixed_now + timedelta(hours=2),
            registration_deadline=None,
        )
        category = self.create_category(event)

        with patch(
            "events.services.timezone.now",
            return_value=fixed_now + timedelta(seconds=1),
        ):
            with self.assertRaises(ReservationValidationError):
                create_reservation(self.student, event.pk, category.pk)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_reservation_exactly_at_event_start_without_deadline_is_allowed(self):
        fixed_now = timezone.now()
        event = self.create_event(
            start_date=fixed_now,
            end_date=fixed_now + timedelta(hours=2),
            registration_deadline=None,
        )
        category = self.create_category(event)

        with patch(
            "events.services.timezone.now",
            return_value=fixed_now,
        ):
            reservation = create_reservation(
                self.student,
                event.pk,
                category.pk,
            )

        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )

    def test_category_from_another_event_is_rejected(self):
        event = self.create_event(title="Selected Event")
        other_event = self.create_event(title="Other Event")
        other_category = self.create_category(other_event)

        with self.assertRaises(ReservationValidationError):
            create_reservation(
                self.student,
                event.pk,
                other_category.pk,
            )

        self.assertEqual(Reservation.objects.count(), 0)

    def test_nonexistent_event_and_category_raise_not_found(self):
        event = self.create_event()
        category = self.create_category(event)

        with self.assertRaises(ReservationNotFoundError):
            create_reservation(self.student, 999999, category.pk)
        with self.assertRaises(ReservationNotFoundError):
            create_reservation(self.student, event.pk, 999999)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_category_with_full_quota_rejects_reservation(self):
        event = self.create_event()
        category = self.create_category(event, total_quota=1)
        create_reservation(self.student, event.pk, category.pk)

        with self.assertRaises(ReservationConflictError):
            create_reservation(self.other_student, event.pk, category.pk)

        self.assertEqual(
            Reservation.objects.filter(
                category=category,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )

    def test_quota_boundary_never_exceeds_total_quota(self):
        event = self.create_event()
        category = self.create_category(event, total_quota=2)
        third_student = self.create_extra_student()

        create_reservation(self.student, event.pk, category.pk)
        create_reservation(self.other_student, event.pk, category.pk)

        with self.assertRaises(ReservationConflictError):
            create_reservation(third_student, event.pk, category.pk)

        self.assertEqual(
            Reservation.objects.filter(
                category=category,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            2,
        )
        self.assertEqual(
            Reservation.objects.filter(category=category).count(),
            2,
        )

    def test_duplicate_active_reservation_across_categories_is_rejected(self):
        event = self.create_event()
        standard = self.create_category(
            event,
            TicketCategory.CategoryType.STANDARD,
            total_quota=5,
        )
        student_category = self.create_category(
            event,
            TicketCategory.CategoryType.STUDENT,
            total_quota=5,
        )
        create_reservation(self.student, event.pk, standard.pk)

        with self.assertRaises(ReservationConflictError):
            create_reservation(
                self.student,
                event.pk,
                student_category.pk,
            )

        self.assertEqual(
            Reservation.objects.filter(
                student=self.student,
                event=event,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )

    def test_student_can_reserve_again_after_cancellation(self):
        event = self.create_event()
        category = self.create_category(event)
        first = create_reservation(self.student, event.pk, category.pk)
        cancel_reservation(self.student, first.pk)

        second = create_reservation(self.student, event.pk, category.pk)

        first.refresh_from_db()
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(first.status, Reservation.Status.CANCELLED)
        self.assertEqual(second.status, Reservation.Status.CONFIRMED)
        first_ticket = Ticket.objects.get(reservation=first)
        second_ticket = Ticket.objects.get(reservation=second)
        self.assertEqual(first_ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(first_ticket.used_at)
        self.assertEqual(second_ticket.status, Ticket.Status.VALID)
        self.assertIsNone(second_ticket.used_at)
        self.assertNotEqual(first_ticket.pk, second_ticket.pk)
        self.assertEqual(Ticket.objects.count(), 2)
        self.assertEqual(
            Reservation.objects.filter(
                student=self.student,
                event=event,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )
        self.assertEqual(
            Reservation.objects.filter(
                student=self.student,
                event=event,
            ).count(),
            2,
        )

    def test_expected_unique_conflict_integrity_error_becomes_conflict(self):
        event = self.create_event()
        category = self.create_category(event)
        messages = [
            (
                "duplicate key value violates unique constraint "
                '"uniq_active_reservation_student_event"'
            ),
            (
                "UNIQUE constraint failed: "
                "events_reservation.student_id, "
                "events_reservation.event_id"
            ),
        ]

        for message in messages:
            with self.subTest(message=message):
                with patch.object(
                    Reservation,
                    "save",
                    side_effect=IntegrityError(message),
                ):
                    with self.assertRaises(ReservationConflictError):
                        create_reservation(
                            self.student,
                            event.pk,
                            category.pk,
                        )
                self.assertEqual(Reservation.objects.count(), 0)

    def test_unexpected_integrity_error_is_not_swallowed(self):
        event = self.create_event()
        category = self.create_category(event)

        with patch.object(
            Reservation,
            "save",
            side_effect=IntegrityError("unexpected database failure"),
        ):
            with self.assertRaises(IntegrityError):
                create_reservation(self.student, event.pk, category.pk)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_confirmed_reservations_consume_and_cancelled_release_quota(self):
        event = self.create_event()
        category = self.create_category(event, total_quota=1)
        first = create_reservation(self.student, event.pk, category.pk)

        with self.assertRaises(ReservationConflictError):
            create_reservation(self.other_student, event.pk, category.pk)

        cancel_reservation(self.student, first.pk)
        second = create_reservation(
            self.other_student,
            event.pk,
            category.pk,
        )

        self.assertEqual(second.status, Reservation.Status.CONFIRMED)
        self.assertEqual(
            Reservation.objects.filter(
                category=category,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )
        self.assertEqual(
            Reservation.objects.filter(
                category=category,
                status=Reservation.Status.CANCELLED,
            ).count(),
            1,
        )

    def test_owner_can_cancel_confirmed_reservation(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        fixed_now = timezone.now()

        with patch(
            "events.services.timezone.now",
            return_value=fixed_now,
        ):
            cancelled = cancel_reservation(self.student, reservation.pk)

        self.assertEqual(cancelled.pk, reservation.pk)
        self.assertEqual(cancelled.status, Reservation.Status.CANCELLED)
        self.assertIsNotNone(cancelled.cancelled_at)
        self.assertTrue(timezone.is_aware(cancelled.cancelled_at))
        self.assertEqual(cancelled.cancelled_at, fixed_now)
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )

        stored = Reservation.objects.get(pk=reservation.pk)
        self.assertEqual(stored.status, Reservation.Status.CANCELLED)
        self.assertEqual(stored.cancelled_at, fixed_now)
        self.assertEqual(stored.student, self.student)
        self.assertEqual(stored.event, event)
        self.assertEqual(stored.category, category)

    def test_owner_cancel_invalidates_valid_ticket_without_deleting_records(
        self,
    ):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        ticket = Ticket.objects.get(reservation=reservation)
        ticket_id = ticket.pk

        cancel_reservation(self.student, reservation.pk)

        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)
        self.assertTrue(Ticket.objects.filter(pk=ticket_id).exists())
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertEqual(Reservation.objects.count(), 1)

    def test_cancel_reservation_preserves_used_ticket_and_timestamp(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        ticket = Ticket.objects.get(reservation=reservation)
        result = scan_ticket(
            self.organizer,
            generate_ticket_qr_payload(ticket),
        )
        self.assertEqual(result, TicketScanResult.ACCEPTED)
        ticket.refresh_from_db()
        original_used_at = ticket.used_at
        original_updated_at = ticket.updated_at
        self.assertEqual(ticket.status, Ticket.Status.USED)
        self.assertIsNotNone(original_used_at)

        cancel_reservation(self.student, reservation.pk)

        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CANCELLED)
        self.assertIsNotNone(reservation.cancelled_at)
        self.assertEqual(ticket.status, Ticket.Status.USED)
        self.assertEqual(ticket.used_at, original_used_at)
        self.assertEqual(ticket.updated_at, original_updated_at)

    def test_cancel_reservation_ticket_failure_rolls_back_all_changes(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        ticket = Ticket.objects.get(reservation=reservation)

        with patch.object(
            Ticket,
            "save",
            side_effect=RuntimeError("ticket invalidation failed"),
        ):
            with self.assertRaises(RuntimeError):
                cancel_reservation(self.student, reservation.pk)

        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_other_student_cannot_cancel_reservation(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        ticket = Ticket.objects.get(reservation=reservation)

        with self.assertRaises(ReservationPermissionError):
            cancel_reservation(self.other_student, reservation.pk)

        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_organizer_cannot_cancel_reservation(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        ticket = Ticket.objects.get(reservation=reservation)

        with self.assertRaises(ReservationPermissionError):
            cancel_reservation(self.organizer, reservation.pk)

        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_inactive_student_cannot_cancel_reservation(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        ticket = Ticket.objects.get(reservation=reservation)

        with self.assertRaises(ReservationPermissionError):
            cancel_reservation(self.inactive_student, reservation.pk)

        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_already_cancelled_reservation_cannot_be_cancelled_again(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        first = cancel_reservation(self.student, reservation.pk)
        first_cancelled_at = first.cancelled_at
        later = first_cancelled_at + timedelta(minutes=5)

        with patch(
            "events.services.timezone.now",
            return_value=later,
        ):
            with self.assertRaises(ReservationConflictError):
                cancel_reservation(self.student, reservation.pk)

        stored = Reservation.objects.get(pk=reservation.pk)
        self.assertEqual(stored.status, Reservation.Status.CANCELLED)
        self.assertEqual(stored.cancelled_at, first_cancelled_at)

    def test_cancelling_nonexistent_reservation_raises_not_found(self):
        with self.assertRaises(ReservationNotFoundError):
            cancel_reservation(self.student, 999999)

    def test_cancellation_unexpected_database_error_is_not_swallowed(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )

        with patch.object(
            Reservation,
            "save",
            side_effect=IntegrityError("unexpected cancellation failure"),
        ):
            with self.assertRaises(IntegrityError):
                cancel_reservation(self.student, reservation.pk)

        stored = Reservation.objects.get(pk=reservation.pk)
        self.assertEqual(stored.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(stored.cancelled_at)


class ReservationSerializerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="serializer-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="serializer-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        start = timezone.now() + timedelta(days=10)
        cls.event = Event(
            organizer=cls.organizer,
            title="Serializer Event",
            location="Main Hall",
            start_date=start,
            end_date=start + timedelta(hours=3),
            status=Event.Status.PUBLISHED,
        )
        cls.event.full_clean()
        cls.event.save()
        cls.category = TicketCategory(
            event=cls.event,
            category_type=TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        cls.category.full_clean()
        cls.category.save()
        cls.reservation = create_reservation(
            cls.student,
            cls.event.pk,
            cls.category.pk,
        )

    def test_reservation_serializer_exposes_only_safe_fields(self):
        data = ReservationSerializer(self.reservation).data
        self.assertEqual(
            set(data.keys()),
            {
                "id",
                "event",
                "category",
                "status",
                "created_at",
                "updated_at",
                "cancelled_at",
            },
        )
        self.assertNotIn("student", data)
        self.assertEqual(
            set(data["event"].keys()),
            {
                "id",
                "title",
                "location",
                "start_date",
                "end_date",
                "status",
            },
        )
        self.assertEqual(
            set(data["category"].keys()),
            {"id", "category_type", "total_quota"},
        )
        self.assertEqual(data["event"]["id"], self.event.pk)
        self.assertEqual(data["category"]["id"], self.category.pk)
        for forbidden in (
            "price",
            "payment",
            "checkout",
            "payment_status",
            "remaining_quantity",
            "reserved_quantity",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, data)

    def test_create_serializer_accepts_category_id_only(self):
        serializer = ReservationCreateSerializer(
            data={"category_id": self.category.pk}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data,
            {"category_id": self.category.pk},
        )

    def test_create_serializer_rejects_protected_and_unknown_fields(self):
        payload = {
            "category_id": self.category.pk,
            "id": 99,
            "student": self.student.pk,
            "student_id": self.student.pk,
            "event": self.event.pk,
            "event_id": self.event.pk,
            "category": self.category.pk,
            "status": Reservation.Status.CANCELLED,
            "created_at": timezone.now().isoformat(),
            "updated_at": timezone.now().isoformat(),
            "cancelled_at": timezone.now().isoformat(),
            "unexpected": "value",
        }
        serializer = ReservationCreateSerializer(data=payload)
        self.assertFalse(serializer.is_valid())
        for field in (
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
        ):
            with self.subTest(field=field):
                self.assertEqual(
                    serializer.errors[field],
                    ["This field is read-only."],
                )
        self.assertEqual(serializer.errors["unexpected"], ["Unknown field."])

    def test_create_serializer_rejects_missing_and_invalid_category_ids(self):
        missing = ReservationCreateSerializer(data={})
        self.assertFalse(missing.is_valid())
        self.assertIn("category_id", missing.errors)

        for invalid_value in (0, -1, "not-an-id", 999999):
            with self.subTest(category_id=invalid_value):
                serializer = ReservationCreateSerializer(
                    data={"category_id": invalid_value}
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn("category_id", serializer.errors)


class ReservationAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="reservation-api-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="reservation-api-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.other_student = User.objects.create_user(
            email="reservation-api-other-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.third_student = User.objects.create_user(
            email="reservation-api-third-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

        cls.published_event = cls.create_event(
            "Published Reservation Event",
            Event.Status.PUBLISHED,
        )
        cls.draft_event = cls.create_event(
            "Draft Reservation Event",
            Event.Status.DRAFT,
        )
        cls.cancelled_event = cls.create_event(
            "Cancelled Reservation Event",
            Event.Status.CANCELLED,
        )
        cls.completed_event = cls.create_event(
            "Completed Reservation Event",
            Event.Status.COMPLETED,
        )
        cls.published_category = cls.create_category(cls.published_event)
        cls.draft_category = cls.create_category(cls.draft_event)
        cls.cancelled_category = cls.create_category(cls.cancelled_event)
        cls.completed_category = cls.create_category(cls.completed_event)

    @classmethod
    def create_event(
        cls,
        title,
        status_value=Event.Status.PUBLISHED,
        *,
        start_date=None,
        end_date=None,
        registration_deadline=None,
    ):
        start_date = start_date or cls.start
        end_date = end_date or (start_date + timedelta(hours=3))
        event = Event(
            organizer=cls.organizer,
            title=title,
            location="Main Hall",
            start_date=start_date,
            end_date=end_date,
            registration_deadline=registration_deadline,
            status=status_value,
        )
        event.full_clean()
        event.save()
        return event

    @classmethod
    def create_category(
        cls,
        event,
        category_type=TicketCategory.CategoryType.STANDARD,
        total_quota=10,
    ):
        category = TicketCategory(
            event=event,
            category_type=category_type,
            total_quota=total_quota,
        )
        category.full_clean()
        category.save()
        return category

    def client_for(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def create_url(self, event_or_pk):
        pk = (
            event_or_pk.pk
            if hasattr(event_or_pk, "pk")
            else event_or_pk
        )
        return reverse(
            "reservation-create",
            kwargs={"event_id": pk},
        )

    def list_url(self):
        return reverse("reservation-list")

    def detail_url(self, reservation_or_pk):
        pk = (
            reservation_or_pk.pk
            if hasattr(reservation_or_pk, "pk")
            else reservation_or_pk
        )
        return reverse(
            "reservation-detail",
            kwargs={"reservation_id": pk},
        )

    def cancel_url(self, reservation_or_pk):
        pk = (
            reservation_or_pk.pk
            if hasattr(reservation_or_pk, "pk")
            else reservation_or_pk
        )
        return reverse(
            "reservation-cancel",
            kwargs={"reservation_id": pk},
        )

    def test_student_can_create_reservation(self):
        response = self.client_for(self.student).post(
            self.create_url(self.published_event),
            {"category_id": self.published_category.pk},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(
            set(response.data.keys()),
            {
                "id",
                "event",
                "category",
                "status",
                "created_at",
                "updated_at",
                "cancelled_at",
            },
        )
        self.assertEqual(response.data["event"]["id"], self.published_event.pk)
        self.assertEqual(
            response.data["event"]["title"],
            self.published_event.title,
        )
        self.assertEqual(
            response.data["category"]["id"],
            self.published_category.pk,
        )
        self.assertEqual(
            response.data["category"]["category_type"],
            TicketCategory.CategoryType.STANDARD,
        )
        self.assertEqual(
            response.data["category"]["total_quota"],
            self.published_category.total_quota,
        )
        self.assertEqual(
            response.data["status"],
            Reservation.Status.CONFIRMED,
        )
        self.assertIsNone(response.data["cancelled_at"])
        self.assertIsNotNone(response.data["created_at"])
        self.assertIsNotNone(response.data["updated_at"])
        self.assertNotIn("student", response.data)

        reservation = Reservation.objects.get(pk=response.data["id"])
        self.assertEqual(reservation.student, self.student)
        self.assertEqual(reservation.event, self.published_event)
        self.assertEqual(reservation.category, self.published_category)
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)

    def test_anonymous_user_cannot_access_reservation_endpoints(self):
        reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )
        client = self.client_for()
        requests = [
            (
                "post",
                self.create_url(self.published_event),
                {"category_id": self.published_category.pk},
            ),
            ("get", self.list_url(), None),
            ("get", self.detail_url(reservation), None),
            ("post", self.cancel_url(reservation), None),
        ]
        for method, url, payload in requests:
            with self.subTest(method=method, url=url):
                if payload is None:
                    response = getattr(client, method)(url)
                else:
                    response = getattr(client, method)(
                        url,
                        payload,
                        format="json",
                    )
                self.assertEqual(response.status_code, 401)

        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertEqual(Reservation.objects.count(), 1)

    def test_organizer_cannot_access_reservation_endpoints(self):
        reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )
        client = self.client_for(self.organizer)
        requests = [
            (
                "post",
                self.create_url(self.published_event),
                {"category_id": self.published_category.pk},
            ),
            ("get", self.list_url(), None),
            ("get", self.detail_url(reservation), None),
            ("post", self.cancel_url(reservation), None),
        ]
        for method, url, payload in requests:
            with self.subTest(method=method, url=url):
                if payload is None:
                    response = getattr(client, method)(url)
                else:
                    response = getattr(client, method)(
                        url,
                        payload,
                        format="json",
                    )
                self.assertEqual(response.status_code, 403)
                self.assertIn("detail", response.data)

        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertEqual(Reservation.objects.count(), 1)

    def test_invalid_category_id_returns_400(self):
        for invalid_category_id in (999999, "not-an-id", 0):
            with self.subTest(category_id=invalid_category_id):
                response = self.client_for(self.student).post(
                    self.create_url(self.published_event),
                    {"category_id": invalid_category_id},
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("category_id", response.data)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_missing_category_id_returns_400(self):
        response = self.client_for(self.student).post(
            self.create_url(self.published_event),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("category_id", response.data)
        self.assertEqual(Reservation.objects.count(), 0)

    def test_protected_fields_are_rejected_on_reservation_creation(self):
        protected_values = {
            "id": 999,
            "student": self.other_student.pk,
            "student_id": self.other_student.pk,
            "event": self.draft_event.pk,
            "event_id": self.draft_event.pk,
            "category": self.published_category.pk,
            "status": Reservation.Status.CANCELLED,
            "created_at": timezone.now().isoformat(),
            "updated_at": timezone.now().isoformat(),
            "cancelled_at": timezone.now().isoformat(),
            "unexpected": "value",
        }
        for field, value in protected_values.items():
            with self.subTest(field=field):
                payload = {
                    "category_id": self.published_category.pk,
                    field: value,
                }
                response = self.client_for(self.student).post(
                    self.create_url(self.published_event),
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.data)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_malformed_reservation_request_bodies_return_400(self):
        client = self.client_for(self.student)
        url = self.create_url(self.published_event)
        responses = [
            client.post(url, [], format="json"),
            client.post(url, data="{bad", content_type="application/json"),
            client.post(url),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 400)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_unpublished_events_cannot_be_reserved(self):
        cases = (
            (self.draft_event, self.draft_category),
            (self.cancelled_event, self.cancelled_category),
            (self.completed_event, self.completed_category),
        )
        for event, category in cases:
            with self.subTest(status=event.status):
                response = self.client_for(self.student).post(
                    self.create_url(event),
                    {"category_id": category.pk},
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("detail", response.data)

        self.assertEqual(Reservation.objects.count(), 0)

    def test_category_from_another_event_returns_400(self):
        other_event = self.create_event("Other Published Event")
        other_category = self.create_category(other_event)

        response = self.client_for(self.student).post(
            self.create_url(self.published_event),
            {"category_id": other_category.pk},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.data)
        self.assertEqual(Reservation.objects.count(), 0)

    def test_nonexistent_event_returns_404(self):
        response = self.client_for(self.student).post(
            self.create_url(999999),
            {"category_id": self.published_category.pk},
            format="json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertIn("detail", response.data)
        self.assertEqual(Reservation.objects.count(), 0)

    def test_full_quota_returns_409(self):
        event = self.create_event("Full Quota Event")
        category = self.create_category(event, total_quota=1)
        create_reservation(self.other_student, event.pk, category.pk)

        response = self.client_for(self.student).post(
            self.create_url(event),
            {"category_id": category.pk},
            format="json",
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("detail", response.data)
        self.assertEqual(
            Reservation.objects.filter(
                category=category,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )

    def test_duplicate_active_reservation_returns_409(self):
        create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )

        response = self.client_for(self.student).post(
            self.create_url(self.published_event),
            {"category_id": self.published_category.pk},
            format="json",
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("detail", response.data)
        self.assertEqual(
            Reservation.objects.filter(
                student=self.student,
                event=self.published_event,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )

    def test_student_can_reserve_again_after_cancellation(self):
        client = self.client_for(self.student)
        first_response = client.post(
            self.create_url(self.published_event),
            {"category_id": self.published_category.pk},
            format="json",
        )
        self.assertEqual(first_response.status_code, 201)
        first_id = first_response.data["id"]

        cancel_response = client.post(self.cancel_url(first_id))
        self.assertEqual(cancel_response.status_code, 200)

        second_response = client.post(
            self.create_url(self.published_event),
            {"category_id": self.published_category.pk},
            format="json",
        )
        self.assertEqual(second_response.status_code, 201)
        self.assertNotEqual(second_response.data["id"], first_id)
        self.assertEqual(
            second_response.data["status"],
            Reservation.Status.CONFIRMED,
        )

        first = Reservation.objects.get(pk=first_id)
        self.assertEqual(first.status, Reservation.Status.CANCELLED)
        self.assertEqual(Reservation.objects.count(), 2)
        first_ticket = Ticket.objects.get(reservation=first)
        second = Reservation.objects.get(pk=second_response.data["id"])
        second_ticket = Ticket.objects.get(reservation=second)
        self.assertEqual(first_ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(first_ticket.used_at)
        self.assertEqual(second_ticket.status, Ticket.Status.VALID)
        self.assertIsNone(second_ticket.used_at)
        self.assertEqual(Ticket.objects.count(), 2)

    def test_student_sees_only_own_reservations(self):
        own_reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )
        other_reservation = create_reservation(
            self.other_student,
            self.published_event.pk,
            self.published_category.pk,
        )

        response = self.client_for(self.student).get(self.list_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.data],
            [own_reservation.pk],
        )
        self.assertNotIn(other_reservation.pk, [item["id"] for item in response.data])

    def test_list_returns_empty_list_for_student_without_reservations(self):
        response = self.client_for(self.third_student).get(self.list_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_list_orders_reservations_newest_first_deterministically(self):
        event_two = self.create_event("Second Ordering Event")
        event_three = self.create_event("Third Ordering Event")
        category_two = self.create_category(event_two)
        category_three = self.create_category(event_three)
        first = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )
        second = create_reservation(
            self.student,
            event_two.pk,
            category_two.pk,
        )
        third = create_reservation(
            self.student,
            event_three.pk,
            category_three.pk,
        )
        earlier = timezone.now() - timedelta(hours=1)
        same_time = timezone.now()
        Reservation.objects.filter(pk=first.pk).update(created_at=earlier)
        Reservation.objects.filter(pk=second.pk).update(created_at=same_time)
        Reservation.objects.filter(pk=third.pk).update(created_at=same_time)

        response = self.client_for(self.student).get(self.list_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.data],
            [third.pk, second.pk, first.pk],
        )

    def test_list_exposes_nested_event_and_category_representation(self):
        reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )

        response = self.client_for(self.student).get(self.list_url())

        self.assertEqual(response.status_code, 200)
        item = response.data[0]
        self.assertEqual(item["id"], reservation.pk)
        self.assertEqual(
            item["event"],
            {
                "id": self.published_event.pk,
                "title": self.published_event.title,
                "location": self.published_event.location,
                "start_date": item["event"]["start_date"],
                "end_date": item["event"]["end_date"],
                "status": self.published_event.status,
            },
        )
        self.assertEqual(
            item["category"],
            {
                "id": self.published_category.pk,
                "category_type": self.published_category.category_type,
                "total_quota": self.published_category.total_quota,
            },
        )
        self.assertNotIn("student", item)

    def test_owner_can_retrieve_reservation(self):
        reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )

        response = self.client_for(self.student).get(
            self.detail_url(reservation)
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], reservation.pk)
        self.assertEqual(response.data["event"]["id"], self.published_event.pk)
        self.assertEqual(
            response.data["category"]["id"],
            self.published_category.pk,
        )
        self.assertEqual(response.data["status"], Reservation.Status.CONFIRMED)

    def test_other_student_cannot_retrieve_reservation(self):
        reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )

        response = self.client_for(self.other_student).get(
            self.detail_url(reservation)
        )

        self.assertEqual(response.status_code, 404)

    def test_nonexistent_reservation_returns_404(self):
        response = self.client_for(self.student).get(
            self.detail_url(999999)
        )
        self.assertEqual(response.status_code, 404)

    def test_owner_can_cancel_reservation(self):
        reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )
        fixed_now = timezone.now()

        with patch(
            "events.services.timezone.now",
            return_value=fixed_now,
        ):
            response = self.client_for(self.student).post(
                self.cancel_url(reservation)
            )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], reservation.pk)
        self.assertEqual(
            response.data["status"],
            Reservation.Status.CANCELLED,
        )
        self.assertIsNotNone(response.data["cancelled_at"])
        self.assertEqual(
            response.data["event"]["id"],
            self.published_event.pk,
        )
        self.assertEqual(
            response.data["category"]["id"],
            self.published_category.pk,
        )

        stored = Reservation.objects.get(pk=reservation.pk)
        self.assertEqual(stored.status, Reservation.Status.CANCELLED)
        self.assertIsNotNone(stored.cancelled_at)
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        ticket = Ticket.objects.get(reservation=reservation)
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)

    def test_other_student_cannot_cancel_reservation(self):
        reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )
        ticket = Ticket.objects.get(reservation=reservation)

        response = self.client_for(self.other_student).post(
            self.cancel_url(reservation)
        )

        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.data)
        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_organizer_cannot_cancel_reservation(self):
        reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )
        ticket = Ticket.objects.get(reservation=reservation)

        response = self.client_for(self.organizer).post(
            self.cancel_url(reservation)
        )

        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.data)
        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_second_cancellation_returns_409(self):
        reservation = create_reservation(
            self.student,
            self.published_event.pk,
            self.published_category.pk,
        )
        client = self.client_for(self.student)
        first_response = client.post(self.cancel_url(reservation))
        self.assertEqual(first_response.status_code, 200)
        first_cancelled_at = first_response.data["cancelled_at"]
        ticket = Ticket.objects.get(reservation=reservation)
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        original_ticket_updated_at = ticket.updated_at

        second_response = client.post(self.cancel_url(reservation))

        self.assertEqual(second_response.status_code, 409)
        self.assertIn("detail", second_response.data)
        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CANCELLED)
        self.assertIsNotNone(first_cancelled_at)
        self.assertEqual(
            reservation.cancelled_at,
            datetime.fromisoformat(
                first_cancelled_at.replace("Z", "+00:00")
            ),
        )
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)
        self.assertEqual(ticket.updated_at, original_ticket_updated_at)

    def test_cancelling_nonexistent_reservation_returns_404(self):
        response = self.client_for(self.student).post(
            self.cancel_url(999999)
        )
        self.assertEqual(response.status_code, 404)
        self.assertIn("detail", response.data)

    def test_released_quota_can_be_reserved_again(self):
        event = self.create_event("Released Quota Event")
        category = self.create_category(event, total_quota=1)
        client = self.client_for(self.student)
        first_response = client.post(
            self.create_url(event),
            {"category_id": category.pk},
            format="json",
        )
        self.assertEqual(first_response.status_code, 201)

        cancel_response = client.post(
            self.cancel_url(first_response.data["id"])
        )
        self.assertEqual(cancel_response.status_code, 200)

        second_response = self.client_for(self.other_student).post(
            self.create_url(event),
            {"category_id": category.pk},
            format="json",
        )
        self.assertEqual(second_response.status_code, 201)
        first_reservation = Reservation.objects.get(
            pk=first_response.data["id"]
        )
        second_reservation = Reservation.objects.get(
            pk=second_response.data["id"]
        )
        first_ticket = Ticket.objects.get(reservation=first_reservation)
        second_ticket = Ticket.objects.get(reservation=second_reservation)
        self.assertEqual(first_ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(first_ticket.used_at)
        self.assertEqual(second_ticket.status, Ticket.Status.VALID)
        self.assertIsNone(second_ticket.used_at)
        self.assertEqual(
            Reservation.objects.filter(
                category=category,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )

    def test_create_reservation_service_errors_map_to_http_statuses(self):
        cases = (
            (ReservationPermissionError("permission denied"), 403),
            (ReservationNotFoundError("missing resource"), 404),
            (ReservationValidationError("validation failed"), 400),
            (ReservationConflictError("conflict occurred"), 409),
        )
        for exc, expected_status in cases:
            with self.subTest(error=type(exc).__name__):
                with patch(
                    "events.views.create_reservation",
                    side_effect=exc,
                ):
                    response = self.client_for(self.student).post(
                        self.create_url(self.published_event),
                        {"category_id": self.published_category.pk},
                        format="json",
                    )
                self.assertEqual(response.status_code, expected_status)
                self.assertEqual(response.data["detail"], str(exc))

    def test_cancel_reservation_service_errors_map_to_http_statuses(self):
        cases = (
            (ReservationPermissionError("permission denied"), 403),
            (ReservationNotFoundError("missing resource"), 404),
            (ReservationValidationError("validation failed"), 400),
            (ReservationConflictError("conflict occurred"), 409),
        )
        for exc, expected_status in cases:
            with self.subTest(error=type(exc).__name__):
                with patch(
                    "events.views.cancel_reservation",
                    side_effect=exc,
                ):
                    response = self.client_for(self.student).post(
                        self.cancel_url(123)
                    )
                self.assertEqual(response.status_code, expected_status)
                self.assertEqual(response.data["detail"], str(exc))

    def test_unexpected_service_errors_are_not_swallowed(self):
        with patch(
            "events.views.create_reservation",
            side_effect=RuntimeError("unexpected create failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.client_for(self.student).post(
                    self.create_url(self.published_event),
                    {"category_id": self.published_category.pk},
                    format="json",
                )

        with patch(
            "events.views.cancel_reservation",
            side_effect=RuntimeError("unexpected cancel failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.client_for(self.student).post(
                    self.cancel_url(123)
                )


class TicketModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="ticket-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="ticket-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.other_student = User.objects.create_user(
            email="ticket-other-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def create_event(self, title="Ticket Event", organizer=None):
        event = Event(
            organizer=organizer or self.organizer,
            title=title,
            location="Main Hall",
            start_date=self.start,
            end_date=self.end,
        )
        event.full_clean()
        event.save()
        return event

    def create_category(
        self,
        event,
        category_type=TicketCategory.CategoryType.STANDARD,
        total_quota=10,
    ):
        category = TicketCategory(
            event=event,
            category_type=category_type,
            total_quota=total_quota,
        )
        category.full_clean()
        category.save()
        return category

    def create_reservation(
        self,
        *,
        student=None,
        event=None,
        category=None,
    ):
        if event is None:
            event = self.create_event()
        if category is None:
            category = self.create_category(event)
        reservation = Reservation(
            student=student or self.student,
            event=event,
            category=category,
        )
        reservation.full_clean()
        reservation.save()
        return reservation

    def make_ticket(self, reservation=None, **overrides):
        if reservation is None:
            reservation = self.create_reservation()
        data = {"reservation": reservation}
        data.update(overrides)
        return Ticket(**data)

    def create_ticket(self, reservation=None, **overrides):
        ticket = self.make_ticket(reservation=reservation, **overrides)
        ticket.full_clean()
        ticket.save()
        return ticket

    def test_create_valid_ticket_with_defaults(self):
        reservation = self.create_reservation()
        ticket = Ticket(reservation=reservation)
        ticket.full_clean()
        ticket.save()
        ticket.refresh_from_db()

        self.assertIsNotNone(ticket.pk)
        self.assertEqual(ticket.reservation, reservation)
        self.assertIsInstance(ticket.public_id, uuid.UUID)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)
        self.assertIsNotNone(ticket.created_at)
        self.assertIsNotNone(ticket.updated_at)

    def test_public_id_is_generated_as_uuid(self):
        first = self.create_ticket()
        second = self.create_ticket()

        self.assertIsInstance(first.public_id, uuid.UUID)
        self.assertIsInstance(second.public_id, uuid.UUID)
        self.assertNotEqual(first.public_id, second.public_id)

        stored_public_id = first.public_id
        first.refresh_from_db()
        self.assertEqual(first.public_id, stored_public_id)

    def test_public_id_is_unique(self):
        first = self.create_ticket()
        another_reservation = self.create_reservation(
            student=self.other_student,
        )
        duplicate = Ticket(
            reservation=another_reservation,
            public_id=first.public_id,
        )
        with self.assertRaises(ValidationError) as context:
            duplicate.full_clean()
        self.assertIn("public_id", context.exception.message_dict)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Ticket.objects.create(
                    reservation=another_reservation,
                    public_id=first.public_id,
                )
        self.assertEqual(
            Ticket.objects.filter(public_id=first.public_id).count(),
            1,
        )

    def test_relationships_and_reverse_accessor(self):
        reservation = self.create_reservation()
        ticket = self.create_ticket(reservation=reservation)

        self.assertEqual(ticket.reservation, reservation)
        reservation.refresh_from_db()
        self.assertEqual(reservation.ticket, ticket)
        self.assertEqual(
            Ticket.objects.get(reservation=reservation),
            ticket,
        )

    def test_expected_fields_and_field_types(self):
        self.assertEqual(
            {field.name for field in Ticket._meta.concrete_fields},
            {
                "id",
                "reservation",
                "public_id",
                "status",
                "created_at",
                "updated_at",
                "used_at",
            },
        )

        id_field = Ticket._meta.get_field("id")
        self.assertIsInstance(id_field, models.BigAutoField)
        self.assertTrue(id_field.primary_key)

        reservation_field = Ticket._meta.get_field("reservation")
        self.assertIsInstance(reservation_field, models.OneToOneField)
        self.assertIs(reservation_field.related_model, Reservation)
        self.assertIs(reservation_field.remote_field.on_delete, models.CASCADE)
        self.assertEqual(
            reservation_field.remote_field.related_name,
            "ticket",
        )

        public_id_field = Ticket._meta.get_field("public_id")
        self.assertIsInstance(public_id_field, models.UUIDField)
        self.assertIs(public_id_field.default, uuid.uuid4)
        self.assertTrue(public_id_field.unique)
        self.assertFalse(public_id_field.editable)

        status_field = Ticket._meta.get_field("status")
        self.assertIsInstance(status_field, models.CharField)
        self.assertEqual(status_field.max_length, 20)
        self.assertEqual(list(status_field.choices), list(Ticket.Status.choices))
        self.assertEqual(status_field.default, Ticket.Status.VALID)

        created_at_field = Ticket._meta.get_field("created_at")
        self.assertIsInstance(created_at_field, models.DateTimeField)
        self.assertTrue(created_at_field.auto_now_add)

        updated_at_field = Ticket._meta.get_field("updated_at")
        self.assertIsInstance(updated_at_field, models.DateTimeField)
        self.assertTrue(updated_at_field.auto_now)

        used_at_field = Ticket._meta.get_field("used_at")
        self.assertIsInstance(used_at_field, models.DateTimeField)
        self.assertTrue(used_at_field.null)
        self.assertTrue(used_at_field.blank)
        self.assertIsNone(used_at_field.default)
        self.assertIsNone(Ticket().used_at)

        for forbidden_field in (
            "price",
            "payment",
            "qr_secret",
            "signing_secret",
        ):
            with self.subTest(field=forbidden_field):
                with self.assertRaises(FieldDoesNotExist):
                    Ticket._meta.get_field(forbidden_field)

    def test_status_choices_are_defined(self):
        self.assertEqual(
            list(Ticket.Status.values),
            ["VALID", "USED", "CANCELLED"],
        )
        self.assertNotEqual(
            set(Ticket.Status.values),
            set(User.Role.values),
        )

    def test_second_ticket_for_same_reservation_rejected_by_validation(self):
        reservation = self.create_reservation()
        self.create_ticket(reservation=reservation)
        duplicate = Ticket(reservation=reservation)

        with self.assertRaises(ValidationError) as context:
            duplicate.full_clean()
        self.assertIn("reservation", context.exception.message_dict)
        self.assertEqual(
            Ticket.objects.filter(reservation=reservation).count(),
            1,
        )

    def test_second_ticket_for_same_reservation_rejected_by_database_constraint(
        self,
    ):
        reservation = self.create_reservation()
        self.create_ticket(reservation=reservation)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Ticket.objects.create(reservation=reservation)
        self.assertEqual(
            Ticket.objects.filter(reservation=reservation).count(),
            1,
        )

    def test_different_reservations_can_each_have_a_ticket(self):
        event = self.create_event()
        category = self.create_category(event)
        first_reservation = self.create_reservation(
            event=event,
            category=category,
        )
        second_reservation = self.create_reservation(
            student=self.other_student,
            event=event,
            category=category,
        )
        first_ticket = self.create_ticket(reservation=first_reservation)
        second_ticket = self.create_ticket(reservation=second_reservation)

        self.assertEqual(
            Ticket.objects.filter(
                reservation__in=[first_reservation, second_reservation]
            ).count(),
            2,
        )
        self.assertNotEqual(first_ticket.pk, second_ticket.pk)
        self.assertNotEqual(first_ticket.public_id, second_ticket.public_id)

    def test_valid_status_and_used_at_combinations_accepted(self):
        used_at = timezone.now()
        cases = (
            (Ticket.Status.VALID, None),
            (Ticket.Status.USED, used_at),
            (Ticket.Status.CANCELLED, None),
        )
        for status, expected_used_at in cases:
            with self.subTest(status=status):
                reservation = self.create_reservation()
                ticket = self.create_ticket(
                    reservation=reservation,
                    status=status,
                    used_at=expected_used_at,
                )
                ticket.refresh_from_db()
                self.assertEqual(ticket.status, status)
                self.assertEqual(ticket.used_at, expected_used_at)

    def test_valid_status_and_used_at_combinations_accepted_by_database_constraint(
        self,
    ):
        used_at = timezone.now()
        cases = (
            (Ticket.Status.VALID, None),
            (Ticket.Status.USED, used_at),
            (Ticket.Status.CANCELLED, None),
        )
        for status, expected_used_at in cases:
            with self.subTest(status=status):
                reservation = self.create_reservation()
                ticket = Ticket.objects.create(
                    reservation=reservation,
                    status=status,
                    used_at=expected_used_at,
                )
                ticket.refresh_from_db()
                self.assertEqual(ticket.status, status)
                self.assertEqual(ticket.used_at, expected_used_at)

    def test_used_ticket_without_used_at_rejected_by_validation(self):
        ticket = self.make_ticket(
            status=Ticket.Status.USED,
            used_at=None,
        )
        with self.assertRaises(ValidationError) as context:
            ticket.full_clean()
        message_dict = context.exception.message_dict
        self.assertIn("used_at", message_dict)
        self.assertIn(
            "Used tickets must have a used timestamp.",
            message_dict["used_at"],
        )

    def test_valid_ticket_with_used_at_rejected_by_validation(self):
        ticket = self.make_ticket(
            status=Ticket.Status.VALID,
            used_at=timezone.now(),
        )
        with self.assertRaises(ValidationError) as context:
            ticket.full_clean()
        message_dict = context.exception.message_dict
        self.assertIn("used_at", message_dict)
        self.assertIn(
            "Valid tickets must not have a used timestamp.",
            message_dict["used_at"],
        )

    def test_cancelled_ticket_with_used_at_rejected_by_validation(self):
        ticket = self.make_ticket(
            status=Ticket.Status.CANCELLED,
            used_at=timezone.now(),
        )
        with self.assertRaises(ValidationError) as context:
            ticket.full_clean()
        message_dict = context.exception.message_dict
        self.assertIn("used_at", message_dict)
        self.assertIn(
            "Cancelled tickets must not have a used timestamp.",
            message_dict["used_at"],
        )

    def test_invalid_status_rejected_by_validation(self):
        ticket = self.make_ticket(status="INVALID")
        with self.assertRaises(ValidationError) as context:
            ticket.full_clean()
        self.assertIn("status", context.exception.message_dict)

    def test_invalid_status_rejected_by_database_constraint(self):
        reservation = self.create_reservation()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Ticket.objects.create(
                    reservation=reservation,
                    status="INVALID",
                    used_at=None,
                )
        self.assertEqual(
            Ticket.objects.filter(reservation=reservation).count(),
            0,
        )

    def test_used_without_used_at_rejected_by_database_constraint(self):
        reservation = self.create_reservation()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Ticket.objects.create(
                    reservation=reservation,
                    status=Ticket.Status.USED,
                    used_at=None,
                )
        self.assertEqual(
            Ticket.objects.filter(reservation=reservation).count(),
            0,
        )

    def test_valid_with_used_at_rejected_by_database_constraint(self):
        reservation = self.create_reservation()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Ticket.objects.create(
                    reservation=reservation,
                    status=Ticket.Status.VALID,
                    used_at=timezone.now(),
                )
        self.assertEqual(
            Ticket.objects.filter(reservation=reservation).count(),
            0,
        )

    def test_cancelled_with_used_at_rejected_by_database_constraint(self):
        reservation = self.create_reservation()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Ticket.objects.create(
                    reservation=reservation,
                    status=Ticket.Status.CANCELLED,
                    used_at=timezone.now(),
                )
        self.assertEqual(
            Ticket.objects.filter(reservation=reservation).count(),
            0,
        )

    def test_database_constraints_are_defined(self):
        constraints = Ticket._meta.constraints
        self.assertEqual(len(constraints), 2)
        for constraint in constraints:
            self.assertIsInstance(constraint, models.CheckConstraint)
        self.assertEqual(
            {constraint.name for constraint in constraints},
            {
                "ticket_status_valid",
                "ticket_used_at_consistent",
            },
        )

    def test_string_representation(self):
        ticket = self.create_ticket()
        self.assertEqual(
            str(ticket),
            f"{ticket.public_id} ({Ticket.Status.VALID})",
        )

    def test_deleting_ticket_does_not_delete_reservation(self):
        reservation = self.create_reservation()
        ticket = self.create_ticket(reservation=reservation)

        ticket.delete()

        self.assertFalse(Ticket.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertTrue(
            Event.objects.filter(pk=reservation.event_id).exists()
        )
        self.assertTrue(
            TicketCategory.objects.filter(pk=reservation.category_id).exists()
        )

    def test_deleting_reservation_cascades_to_ticket(self):
        reservation = self.create_reservation()
        ticket = self.create_ticket(reservation=reservation)

        reservation.delete()

        self.assertFalse(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertFalse(Ticket.objects.filter(pk=ticket.pk).exists())

    def test_deleting_event_cascades_through_reservations_to_tickets(self):
        event = self.create_event(title="Ticket Event To Delete")
        category = self.create_category(event)
        reservation = self.create_reservation(
            event=event,
            category=category,
        )
        ticket = self.create_ticket(reservation=reservation)

        other_event = self.create_event(title="Other Ticket Event")
        other_category = self.create_category(other_event)
        other_reservation = self.create_reservation(
            student=self.other_student,
            event=other_event,
            category=other_category,
        )
        other_ticket = self.create_ticket(reservation=other_reservation)

        event.delete()

        self.assertFalse(Event.objects.filter(pk=event.pk).exists())
        self.assertFalse(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        self.assertFalse(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertFalse(Ticket.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(
            Event.objects.filter(pk=other_event.pk).exists()
        )
        self.assertTrue(
            TicketCategory.objects.filter(pk=other_category.pk).exists()
        )
        self.assertTrue(
            Reservation.objects.filter(pk=other_reservation.pk).exists()
        )
        self.assertTrue(
            Ticket.objects.filter(pk=other_ticket.pk).exists()
        )
        self.assertTrue(User.objects.filter(pk=self.student.pk).exists())

    def test_event_queryset_delete_cascades_through_reservations_to_tickets(
        self,
    ):
        event = self.create_event(title="Queryset Ticket Event")
        category = self.create_category(event)
        reservation = self.create_reservation(
            event=event,
            category=category,
        )
        ticket = self.create_ticket(reservation=reservation)

        other_event = self.create_event(title="Other Queryset Ticket Event")
        other_category = self.create_category(other_event)
        other_reservation = self.create_reservation(
            student=self.other_student,
            event=other_event,
            category=other_category,
        )
        other_ticket = self.create_ticket(reservation=other_reservation)

        Event.objects.filter(pk=event.pk).delete()

        self.assertFalse(Event.objects.filter(pk=event.pk).exists())
        self.assertFalse(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        self.assertFalse(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertFalse(Ticket.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(
            Event.objects.filter(pk=other_event.pk).exists()
        )
        self.assertTrue(
            TicketCategory.objects.filter(pk=other_category.pk).exists()
        )
        self.assertTrue(
            Reservation.objects.filter(pk=other_reservation.pk).exists()
        )
        self.assertTrue(
            Ticket.objects.filter(pk=other_ticket.pk).exists()
        )

    def test_deleting_student_with_tickets_is_protected(self):
        reservation = self.create_reservation()
        ticket = self.create_ticket(reservation=reservation)

        with self.assertRaises(ProtectedError):
            self.student.delete()

        self.assertTrue(User.objects.filter(pk=self.student.pk).exists())
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertTrue(Ticket.objects.filter(pk=ticket.pk).exists())

    def test_deleting_category_with_tickets_is_protected(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = self.create_reservation(
            event=event,
            category=category,
        )
        ticket = self.create_ticket(reservation=reservation)

        with self.assertRaises(ProtectedError):
            category.delete()

        self.assertTrue(
            TicketCategory.objects.filter(pk=category.pk).exists()
        )
        self.assertTrue(
            Reservation.objects.filter(pk=reservation.pk).exists()
        )
        self.assertTrue(Ticket.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())


class TicketAdminTests(TestCase):
    def test_ticket_is_registered_with_expected_configuration(self):
        model_admin = admin.site._registry[Ticket]
        self.assertIsInstance(model_admin, TicketAdmin)
        self.assertEqual(
            model_admin.list_display,
            (
                "id",
                "public_id",
                "reservation",
                "status",
                "created_at",
                "used_at",
            ),
        )
        self.assertEqual(
            model_admin.list_filter,
            ("status", "created_at"),
        )
        self.assertEqual(
            model_admin.search_fields,
            (
                "public_id",
                "reservation__student__email",
                "reservation__event__title",
            ),
        )
        self.assertEqual(
            model_admin.list_select_related,
            ("reservation",),
        )
        self.assertEqual(model_admin.date_hierarchy, "created_at")
        self.assertEqual(
            model_admin.readonly_fields,
            ("id", "public_id", "created_at", "updated_at"),
        )


class TicketIssuanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="issuance-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="issuance-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.other_student = User.objects.create_user(
            email="issuance-other-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.start = timezone.now() + timedelta(days=10)
        cls.end = cls.start + timedelta(hours=3)

    def create_event(self, title="Issuance Event"):
        event = Event(
            organizer=self.organizer,
            title=title,
            location="Main Hall",
            start_date=self.start,
            end_date=self.end,
            status=Event.Status.PUBLISHED,
        )
        event.full_clean()
        event.save()
        return event

    def create_category(
        self,
        event,
        category_type=TicketCategory.CategoryType.STANDARD,
        total_quota=10,
    ):
        category = TicketCategory(
            event=event,
            category_type=category_type,
            total_quota=total_quota,
        )
        category.full_clean()
        category.save()
        return category

    def create_direct_reservation(
        self,
        *,
        student=None,
        status=Reservation.Status.CONFIRMED,
        cancelled_at=None,
    ):
        event = self.create_event()
        category = self.create_category(event)
        reservation = Reservation(
            student=student or self.student,
            event=event,
            category=category,
            status=status,
            cancelled_at=cancelled_at,
        )
        reservation.full_clean()
        reservation.save()
        return reservation

    def test_create_reservation_automatically_issues_ticket(self):
        event = self.create_event()
        category = self.create_category(event)

        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )

        self.assertEqual(Ticket.objects.count(), 1)
        ticket = Ticket.objects.get(reservation=reservation)
        self.assertEqual(ticket.reservation_id, reservation.pk)
        self.assertEqual(reservation.ticket, ticket)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)
        self.assertIsInstance(ticket.public_id, uuid.UUID)
        self.assertIsNotNone(ticket.created_at)
        self.assertIsNotNone(ticket.updated_at)

    def test_automatic_tickets_have_unique_public_ids(self):
        event = self.create_event()
        category = self.create_category(event, total_quota=2)

        first = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        second = create_reservation(
            self.other_student,
            event.pk,
            category.pk,
        )

        first_ticket = first.ticket
        second_ticket = second.ticket
        self.assertNotEqual(first_ticket.pk, second_ticket.pk)
        self.assertNotEqual(
            first_ticket.public_id,
            second_ticket.public_id,
        )
        self.assertEqual(Ticket.objects.count(), 2)

    def test_issue_ticket_is_idempotent_and_returns_existing_ticket(self):
        event = self.create_event()
        category = self.create_category(event)
        reservation = create_reservation(
            self.student,
            event.pk,
            category.pk,
        )
        existing = reservation.ticket
        existing_payload = generate_ticket_qr_payload(existing)

        first_result = issue_ticket(reservation)
        second_result = issue_ticket(reservation)

        self.assertEqual(first_result.pk, existing.pk)
        self.assertEqual(first_result.public_id, existing.public_id)
        self.assertEqual(second_result.pk, existing.pk)
        self.assertEqual(
            generate_ticket_qr_payload(second_result),
            existing_payload,
        )
        self.assertEqual(Ticket.objects.count(), 1)

    def test_duplicate_active_reservation_does_not_create_extra_ticket(self):
        event = self.create_event()
        standard = self.create_category(
            event,
            TicketCategory.CategoryType.STANDARD,
        )
        student_category = self.create_category(
            event,
            TicketCategory.CategoryType.STUDENT,
        )
        create_reservation(self.student, event.pk, standard.pk)

        with self.assertRaises(ReservationConflictError):
            create_reservation(
                self.student,
                event.pk,
                student_category.pk,
            )

        self.assertEqual(Ticket.objects.count(), 1)
        self.assertEqual(
            Reservation.objects.filter(
                student=self.student,
                event=event,
                status=Reservation.Status.CONFIRMED,
            ).count(),
            1,
        )

    def test_manual_issue_ticket_for_confirmed_reservation(self):
        reservation = self.create_direct_reservation()
        self.assertFalse(
            Ticket.objects.filter(reservation=reservation).exists()
        )

        ticket = issue_ticket(reservation)

        self.assertEqual(ticket.reservation_id, reservation.pk)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertEqual(
            Ticket.objects.filter(reservation=reservation).count(),
            1,
        )

    def test_cancelled_reservation_does_not_receive_ticket(self):
        reservation = self.create_direct_reservation(
            status=Reservation.Status.CANCELLED,
            cancelled_at=timezone.now(),
        )

        with self.assertRaises(TicketIssuanceError):
            issue_ticket(reservation)

        self.assertFalse(
            Ticket.objects.filter(reservation=reservation).exists()
        )
        self.assertEqual(Ticket.objects.count(), 0)

    def test_ticket_creation_failure_rolls_back_reservation_creation(self):
        event = self.create_event()
        category = self.create_category(event)

        with patch.object(
            Ticket,
            "save",
            side_effect=RuntimeError("ticket save failed"),
        ):
            with self.assertRaises(RuntimeError):
                create_reservation(
                    self.student,
                    event.pk,
                    category.pk,
                )

        self.assertEqual(Reservation.objects.count(), 0)
        self.assertEqual(Ticket.objects.count(), 0)

    def test_ticket_integrity_failure_rolls_back_reservation_creation(self):
        event = self.create_event()
        category = self.create_category(event)

        with patch.object(
            Ticket,
            "save",
            side_effect=IntegrityError("ticket integrity failure"),
        ):
            with self.assertRaises(IntegrityError):
                create_reservation(
                    self.student,
                    event.pk,
                    category.pk,
                )

        self.assertEqual(Reservation.objects.count(), 0)
        self.assertEqual(Ticket.objects.count(), 0)

    def test_issue_ticket_rejects_unsaved_reservation(self):
        reservation = Reservation()
        with self.assertRaises(TicketIssuanceError):
            issue_ticket(reservation)
        self.assertEqual(Ticket.objects.count(), 0)

    def test_missing_signing_secret_rolls_back_reservation_creation(self):
        event = self.create_event()
        category = self.create_category(event)
        cases = (
            ("empty", ""),
            ("whitespace", "   "),
            ("none", None),
        )
        for label, bad_secret in cases:
            with self.subTest(case=label):
                with override_settings(
                    TICKET_SIGNING_SECRET=bad_secret,
                ):
                    with self.assertRaises(ImproperlyConfigured):
                        create_reservation(
                            self.student,
                            event.pk,
                            category.pk,
                        )
                self.assertEqual(Reservation.objects.count(), 0)
                self.assertEqual(Ticket.objects.count(), 0)


class TicketQrSigningTests(TestCase):
    TEST_SECRET = "phase-3k-test-signing-secret"
    OTHER_TEST_SECRET = "phase-3k-other-test-signing-secret"
    PUBLIC_ID = uuid.UUID("12345678-1234-4abc-8def-1234567890ab")

    def make_ticket(self, public_id=None):
        return Ticket(public_id=public_id or self.PUBLIC_ID)

    def make_payload(self):
        with override_settings(TICKET_SIGNING_SECRET=self.TEST_SECRET):
            return generate_ticket_qr_payload(self.make_ticket())

    def test_generate_payload_matches_hmac_sha256_format(self):
        expected_signature = hmac.new(
            self.TEST_SECRET.encode("utf-8"),
            str(self.PUBLIC_ID).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        payload = self.make_payload()

        self.assertEqual(
            payload,
            f"{self.PUBLIC_ID}.{expected_signature}",
        )
        self.assertFalse(self.TEST_SECRET in payload)

    def test_signature_is_stable_for_same_uuid_and_secret(self):
        ticket = self.make_ticket()
        with override_settings(TICKET_SIGNING_SECRET=self.TEST_SECRET):
            first = generate_ticket_qr_payload(ticket)
            second = generate_ticket_qr_payload(ticket)
            third = generate_ticket_qr_payload(
                self.make_ticket(public_id=self.PUBLIC_ID)
            )

        self.assertEqual(first, second)
        self.assertEqual(first, third)

        with override_settings(TICKET_SIGNING_SECRET=self.OTHER_TEST_SECRET):
            other_signature_payload = generate_ticket_qr_payload(ticket)
        self.assertNotEqual(first, other_signature_payload)

    def test_verify_accepts_valid_payload(self):
        payload = self.make_payload()
        with override_settings(TICKET_SIGNING_SECRET=self.TEST_SECRET):
            self.assertTrue(verify_ticket_qr_payload(payload))

    def test_verify_rejects_invalid_signature(self):
        payload = self.make_payload()
        public_id, signature = payload.rsplit(".", 1)
        replacement = ("0" if signature[0] != "0" else "1") + signature[1:]
        tampered = f"{public_id}.{replacement}"

        with override_settings(TICKET_SIGNING_SECRET=self.TEST_SECRET):
            self.assertFalse(verify_ticket_qr_payload(tampered))
            self.assertFalse(
                verify_ticket_qr_payload(f"{public_id}.{'0' * 64}")
            )

    def test_verify_rejects_signature_from_another_uuid(self):
        payload = self.make_payload()
        signature = payload.rsplit(".", 1)[1]
        other_uuid = uuid.uuid4()

        with override_settings(TICKET_SIGNING_SECRET=self.TEST_SECRET):
            self.assertFalse(
                verify_ticket_qr_payload(f"{other_uuid}.{signature}")
            )

    def test_verify_rejects_malformed_payloads(self):
        payload = self.make_payload()
        public_id, signature = payload.rsplit(".", 1)
        malformed_cases = {
            "none": None,
            "non_string": 123,
            "empty": "",
            "missing_separator": f"{public_id}{signature}",
            "extra_separator": f"{payload}.extra",
            "invalid_uuid": f"not-a-uuid.{signature}",
            "uppercase_uuid": f"{public_id.upper()}.{signature}",
            "short_signature": f"{public_id}.{signature[:-1]}",
            "non_hex_signature": f"{public_id}.{'g' * 64}",
            "empty_signature": f"{public_id}.",
            "missing_uuid": f".{signature}",
        }

        with override_settings(TICKET_SIGNING_SECRET=self.TEST_SECRET):
            for label, malformed in malformed_cases.items():
                with self.subTest(case=label):
                    self.assertFalse(
                        verify_ticket_qr_payload(malformed)
                    )

    def test_verify_uses_compare_digest(self):
        payload = self.make_payload()
        with override_settings(TICKET_SIGNING_SECRET=self.TEST_SECRET):
            with patch(
                "events.ticket_services.hmac.compare_digest",
                wraps=hmac.compare_digest,
            ) as compare_digest_mock:
                self.assertTrue(verify_ticket_qr_payload(payload))
        compare_digest_mock.assert_called_once()

    def test_generate_rejects_non_ticket_and_invalid_public_id(self):
        with override_settings(TICKET_SIGNING_SECRET=self.TEST_SECRET):
            with self.assertRaises(TypeError):
                generate_ticket_qr_payload("not-a-ticket")
            with self.assertRaises(ValueError):
                generate_ticket_qr_payload(
                    Ticket(public_id="not-a-uuid")
                )

    def test_missing_or_empty_secret_fails_closed(self):
        payload = self.make_payload()
        cases = (
            ("empty", ""),
            ("whitespace", "   "),
            ("none", None),
        )
        for label, bad_secret in cases:
            with self.subTest(case=label):
                with override_settings(
                    TICKET_SIGNING_SECRET=bad_secret,
                ):
                    with self.assertRaises(
                        ImproperlyConfigured,
                    ) as generate_context:
                        generate_ticket_qr_payload(self.make_ticket())
                    with self.assertRaises(
                        ImproperlyConfigured,
                    ) as verify_context:
                        verify_ticket_qr_payload(payload)
                self.assertEqual(
                    str(generate_context.exception),
                    "TICKET_SIGNING_SECRET must be configured.",
                )
                self.assertEqual(
                    str(verify_context.exception),
                    "TICKET_SIGNING_SECRET must be configured.",
                )


class TicketScanTestsBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="scan-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="scan-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.inactive_organizer = User.objects.create_user(
            email="scan-inactive-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
            is_active=False,
        )
        cls.student = User.objects.create_user(
            email="scan-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        start = timezone.now() + timedelta(days=10)
        event = Event(
            organizer=cls.organizer,
            title="Secure QR Scan Event",
            location="Main Hall",
            start_date=start,
            end_date=start + timedelta(hours=3),
            status=Event.Status.PUBLISHED,
        )
        event.full_clean()
        event.save()
        cls.event_id = event.pk

        category = TicketCategory(
            event=event,
            category_type=TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        category.full_clean()
        category.save()
        cls.category_id = category.pk

        reservation = create_reservation(
            cls.student,
            event.pk,
            category.pk,
        )
        cls.reservation_id = reservation.pk
        ticket = reservation.ticket
        cls.ticket_id = ticket.pk
        cls.payload = generate_ticket_qr_payload(ticket)

    def get_ticket(self):
        return Ticket.objects.get(pk=self.ticket_id)

    def get_reservation(self):
        return Reservation.objects.get(pk=self.reservation_id)

    def get_event(self):
        return Event.objects.get(pk=self.event_id)

    def cancel_ticket(self):
        ticket = self.get_ticket()
        ticket.status = Ticket.Status.CANCELLED
        ticket.used_at = None
        ticket.full_clean()
        ticket.save()

    def cancel_event(self):
        event = self.get_event()
        event.status = Event.Status.CANCELLED
        event.full_clean()
        event.save()

    def tamper_signature(self, payload):
        public_id, signature = payload.rsplit(".", 1)
        replacement = ("0" if signature[0] != "0" else "1") + signature[1:]
        return f"{public_id}.{replacement}"


class TicketScanServiceTests(TicketScanTestsBase):
    def assert_ticket_untouched(self):
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_scan_ticket_accepts_valid_ticket(self):
        before = timezone.now()
        result = scan_ticket(self.organizer, self.payload)
        after = timezone.now()

        self.assertEqual(result, TicketScanResult.ACCEPTED)
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.USED)
        self.assertIsNotNone(ticket.used_at)
        self.assertGreaterEqual(ticket.used_at, before)
        self.assertLessEqual(ticket.used_at, after)

        reservation = self.get_reservation()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertIsNone(reservation.cancelled_at)

    def test_scan_ticket_repeated_scan_preserves_used_at(self):
        first_result = scan_ticket(self.organizer, self.payload)
        self.assertEqual(first_result, TicketScanResult.ACCEPTED)
        original_used_at = self.get_ticket().used_at

        later = original_used_at + timedelta(minutes=5)
        with patch(
            "events.ticket_services.timezone.now",
            return_value=later,
        ) as now_mock:
            second_result = scan_ticket(self.organizer, self.payload)

        self.assertEqual(second_result, TicketScanResult.ALREADY_USED)
        now_mock.assert_not_called()
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.USED)
        self.assertEqual(ticket.used_at, original_used_at)
        self.assertEqual(Ticket.objects.count(), 1)

    def test_scan_ticket_cancelled_ticket_returns_cancelled(self):
        self.cancel_ticket()

        result = scan_ticket(self.organizer, self.payload)

        self.assertEqual(result, TicketScanResult.CANCELLED)
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)

    def test_scan_ticket_cancelled_reservation_returns_cancelled(self):
        cancel_reservation(self.student, self.reservation_id)
        self.assertEqual(
            self.get_reservation().status,
            Reservation.Status.CANCELLED,
        )
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)

        result = scan_ticket(self.organizer, self.payload)

        self.assertEqual(result, TicketScanResult.CANCELLED)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)

    def test_scan_ticket_cancelled_event_with_valid_ticket(self):
        self.cancel_event()
        self.assert_ticket_untouched()

        result = scan_ticket(self.organizer, self.payload)

        self.assertEqual(result, TicketScanResult.CANCELLED)
        self.assert_ticket_untouched()

    def test_scan_ticket_invalid_signature_returns_invalid(self):
        result = scan_ticket(
            self.organizer,
            self.tamper_signature(self.payload),
        )

        self.assertEqual(result, TicketScanResult.INVALID)
        self.assert_ticket_untouched()

    def test_scan_ticket_malformed_payloads_return_invalid(self):
        ticket = self.get_ticket()
        public_id = str(ticket.public_id)
        _, signature = self.payload.rsplit(".", 1)
        malformed_payloads = {
            "plain_text": "not-a-qr-payload",
            "non_string": 123,
            "none": None,
            "empty": "",
            "whitespace_only": "   ",
            "missing_separator": f"{public_id}{signature}",
            "extra_separator": f"{self.payload}.extra",
            "invalid_uuid": f"not-a-uuid.{signature}",
            "uppercase_uuid": f"{public_id.upper()}.{signature}",
            "short_signature": f"{public_id}.{signature[:-1]}",
            "non_hex_signature": f"{public_id}.{'g' * 64}",
        }
        for label, payload in malformed_payloads.items():
            with self.subTest(case=label):
                self.assertEqual(
                    scan_ticket(self.organizer, payload),
                    TicketScanResult.INVALID,
                )
        self.assert_ticket_untouched()

    def test_scan_ticket_nonexistent_ticket_returns_invalid(self):
        missing_public_id = uuid.uuid4()
        self.assertFalse(
            Ticket.objects.filter(public_id=missing_public_id).exists()
        )
        missing_payload = generate_ticket_qr_payload(
            Ticket(public_id=missing_public_id)
        )

        result = scan_ticket(self.organizer, missing_payload)

        self.assertEqual(result, TicketScanResult.INVALID)
        self.assert_ticket_untouched()
        self.assertEqual(Ticket.objects.count(), 1)

    def test_scan_ticket_another_organizers_ticket_returns_invalid(self):
        result = scan_ticket(self.other_organizer, self.payload)

        self.assertEqual(result, TicketScanResult.INVALID)
        self.assert_ticket_untouched()

    def test_scan_ticket_rejects_unauthorized_actors(self):
        actors = {
            "student": self.student,
            "inactive_organizer": self.inactive_organizer,
            "anonymous": AnonymousUser(),
            "unsaved_organizer": User(
                email="unsaved-scan-organizer@example.com",
                role=User.Role.ORGANIZER,
            ),
            "none": None,
        }
        for label, actor in actors.items():
            with self.subTest(actor=label):
                with self.assertRaises(TicketScanPermissionError):
                    scan_ticket(actor, self.payload)
        self.assert_ticket_untouched()

    def test_scan_ticket_missing_or_invalid_secret_fails_closed(self):
        cases = (
            ("empty", ""),
            ("whitespace", "   "),
            ("none", None),
        )
        for label, bad_secret in cases:
            with self.subTest(case=label):
                with override_settings(
                    TICKET_SIGNING_SECRET=bad_secret,
                ):
                    with self.assertRaises(
                        ImproperlyConfigured,
                    ) as context:
                        scan_ticket(self.organizer, self.payload)
                message = str(context.exception)
                self.assertEqual(
                    message,
                    "TICKET_SIGNING_SECRET must be configured.",
                )
                self.assertNotIn(self.payload, message)
                self.assertNotIn(
                    "test-only-ticket-signing-secret",
                    message,
                )
        self.assert_ticket_untouched()

    def test_scan_ticket_unexpected_save_failure_rolls_back(self):
        cases = (
            ("runtime_error", RuntimeError, RuntimeError("save failed")),
            (
                "integrity_error",
                IntegrityError,
                IntegrityError("save failed"),
            ),
        )
        for label, error_type, error in cases:
            with self.subTest(case=label):
                with patch.object(
                    Ticket,
                    "save",
                    side_effect=error,
                ):
                    with self.assertRaises(error_type):
                        scan_ticket(self.organizer, self.payload)
                self.assert_ticket_untouched()


class TicketScanAPITests(TicketScanTestsBase):
    def scan_url(self):
        return reverse("ticket-scan")

    def client_for(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def post_scan(self, client, payload):
        return client.post(
            self.scan_url(),
            {"qr_payload": payload},
            format="json",
        )

    def assert_ticket_untouched(self):
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_organizer_can_scan_valid_ticket(self):
        response = self.post_scan(
            self.client_for(self.organizer),
            self.payload,
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {"result": "ACCEPTED"})
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.USED)
        self.assertIsNotNone(ticket.used_at)
        self.assertEqual(
            self.get_reservation().status,
            Reservation.Status.CONFIRMED,
        )

    def test_second_scan_returns_already_used_and_preserves_timestamp(self):
        client = self.client_for(self.organizer)
        first_response = self.post_scan(client, self.payload)
        self.assertEqual(first_response.status_code, 200)
        original_used_at = self.get_ticket().used_at

        second_response = self.post_scan(client, self.payload)

        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(
            second_response.data,
            {"result": "ALREADY_USED"},
        )
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.USED)
        self.assertEqual(ticket.used_at, original_used_at)

    def test_cancelled_ticket_returns_cancelled(self):
        self.cancel_ticket()

        response = self.post_scan(
            self.client_for(self.organizer),
            self.payload,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"result": "CANCELLED"})
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)

    def test_cancelled_reservation_returns_cancelled(self):
        cancel_reservation(self.student, self.reservation_id)

        response = self.post_scan(
            self.client_for(self.organizer),
            self.payload,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"result": "CANCELLED"})
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)

    def test_cancelled_event_returns_cancelled(self):
        self.cancel_event()

        response = self.post_scan(
            self.client_for(self.organizer),
            self.payload,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"result": "CANCELLED"})
        self.assert_ticket_untouched()

    def test_invalid_signature_returns_invalid(self):
        response = self.post_scan(
            self.client_for(self.organizer),
            self.tamper_signature(self.payload),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"result": "INVALID"})
        self.assert_ticket_untouched()

    def test_malformed_non_empty_payloads_return_invalid(self):
        ticket = self.get_ticket()
        public_id = str(ticket.public_id)
        _, signature = self.payload.rsplit(".", 1)
        malformed_payloads = (
            "not-a-qr-payload",
            public_id,
            f"{public_id}.short",
            f"{public_id}.{'g' * 64}",
            f"{self.payload}.extra",
            f"not-a-uuid.{signature}",
        )
        client = self.client_for(self.organizer)
        for payload in malformed_payloads:
            with self.subTest(payload=payload):
                response = self.post_scan(client, payload)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, {"result": "INVALID"})
        self.assert_ticket_untouched()

    def test_nonexistent_ticket_returns_invalid(self):
        missing_payload = generate_ticket_qr_payload(
            Ticket(public_id=uuid.uuid4())
        )

        response = self.post_scan(
            self.client_for(self.organizer),
            missing_payload,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"result": "INVALID"})
        self.assert_ticket_untouched()

    def test_another_organizers_ticket_returns_invalid(self):
        response = self.post_scan(
            self.client_for(self.other_organizer),
            self.payload,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"result": "INVALID"})
        self.assert_ticket_untouched()

    def test_anonymous_request_returns_401(self):
        response = self.post_scan(
            self.client_for(),
            self.payload,
        )

        self.assertEqual(response.status_code, 401)
        self.assert_ticket_untouched()

    def test_student_request_returns_403(self):
        response = self.post_scan(
            self.client_for(self.student),
            self.payload,
        )

        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.data)
        self.assert_ticket_untouched()

    def test_missing_qr_payload_returns_400(self):
        response = self.client_for(self.organizer).post(
            self.scan_url(),
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("qr_payload", response.data)
        self.assert_ticket_untouched()

    def test_empty_or_whitespace_qr_payload_returns_400(self):
        client = self.client_for(self.organizer)
        for payload in ("", "   ", "\t\n"):
            with self.subTest(payload=repr(payload)):
                response = self.post_scan(client, payload)
                self.assertEqual(response.status_code, 400)
                self.assertIn("qr_payload", response.data)
        self.assert_ticket_untouched()

    def test_non_string_qr_payloads_return_400(self):
        client = self.client_for(self.organizer)
        invalid_values = (
            None,
            123,
            1.5,
            True,
            False,
            [self.payload],
            {"payload": self.payload},
        )
        for value in invalid_values:
            with self.subTest(value=repr(value)):
                response = self.post_scan(client, value)
                self.assertEqual(response.status_code, 400)
                self.assertIn("qr_payload", response.data)
        self.assert_ticket_untouched()

    def test_malformed_json_returns_400(self):
        response = self.client_for(self.organizer).post(
            self.scan_url(),
            data="{bad",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assert_ticket_untouched()

    def test_non_object_json_body_returns_400(self):
        response = self.client_for(self.organizer).post(
            self.scan_url(),
            [],
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assert_ticket_untouched()

    def test_get_request_returns_405(self):
        response = self.client_for(self.organizer).get(self.scan_url())

        self.assertEqual(response.status_code, 405)
        self.assert_ticket_untouched()

    def test_scan_responses_do_not_leak_sensitive_data(self):
        ticket = self.get_ticket()
        client = self.client_for(self.organizer)
        marker_payload = "malformed-secret-marker-payload"
        responses = [
            self.post_scan(self.client_for(), self.payload),
            self.post_scan(self.client_for(self.student), self.payload),
            self.client_for(self.organizer).post(
                self.scan_url(),
                {},
                format="json",
            ),
            self.post_scan(client, marker_payload),
            self.post_scan(client, self.payload),
            self.post_scan(client, self.payload),
        ]
        self.assertEqual(
            [response.status_code for response in responses],
            [401, 403, 400, 200, 200, 200],
        )
        self.assertEqual(responses[3].data, {"result": "INVALID"})
        self.assertEqual(responses[4].data, {"result": "ACCEPTED"})
        self.assertEqual(responses[5].data, {"result": "ALREADY_USED"})

        sensitive_values = (
            str(ticket.public_id),
            self.payload,
            marker_payload,
            "test-only-ticket-signing-secret",
            "Secure QR Scan Event",
            "scan-student@example.com",
        )
        for index, response in enumerate(responses):
            content = response.content.decode("utf-8")
            for value in sensitive_values:
                with self.subTest(response=index, value=value):
                    self.assertNotIn(value, content)
            if response.status_code == 200:
                self.assertEqual(
                    set(response.data.keys()),
                    {"result"},
                )


class ReservationTicketAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="ticket-api-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="ticket-api-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.other_student = User.objects.create_user(
            email="ticket-api-other-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        cls.inactive_student = User.objects.create_user(
            email="ticket-api-inactive-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
            is_active=False,
        )
        start = timezone.now() + timedelta(days=10)
        event = Event(
            organizer=cls.organizer,
            title="Ticket Retrieval Event",
            location="Main Hall",
            start_date=start,
            end_date=start + timedelta(hours=3),
            status=Event.Status.PUBLISHED,
        )
        event.full_clean()
        event.save()
        cls.event_id = event.pk

        category = TicketCategory(
            event=event,
            category_type=TicketCategory.CategoryType.STANDARD,
            total_quota=10,
        )
        category.full_clean()
        category.save()
        cls.category_id = category.pk

        reservation = create_reservation(
            cls.student,
            event.pk,
            category.pk,
        )
        cls.reservation_id = reservation.pk
        cls.ticket_id = reservation.ticket.pk

        other_reservation = create_reservation(
            cls.other_student,
            event.pk,
            category.pk,
        )
        cls.other_reservation_id = other_reservation.pk
        cls.other_ticket_id = other_reservation.ticket.pk

    def client_for(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def ticket_url(self, reservation_or_pk):
        pk = (
            reservation_or_pk.pk
            if hasattr(reservation_or_pk, "pk")
            else reservation_or_pk
        )
        return reverse(
            "reservation-ticket",
            kwargs={"reservation_id": pk},
        )

    def get_ticket(self):
        return Ticket.objects.get(pk=self.ticket_id)

    def get_reservation(self):
        return Reservation.objects.get(pk=self.reservation_id)

    def get_other_ticket(self):
        return Ticket.objects.get(pk=self.other_ticket_id)

    def test_anonymous_request_returns_401(self):
        response = self.client_for().get(self.ticket_url(self.reservation_id))

        self.assertEqual(response.status_code, 401)
        self.assertEqual(Ticket.objects.count(), 2)

    def test_organizer_request_returns_403(self):
        response = self.client_for(self.organizer).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.data)
        self.assertEqual(Ticket.objects.count(), 2)

    def test_inactive_student_returns_403(self):
        response = self.client_for(self.inactive_student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.data)
        self.assertEqual(Ticket.objects.count(), 2)

    def test_student_can_retrieve_own_valid_ticket(self):
        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            set(response.data.keys()),
            {
                "reservation_id",
                "public_id",
                "status",
                "created_at",
                "used_at",
                "qr_payload",
            },
        )
        ticket = self.get_ticket()
        self.assertEqual(response.data["reservation_id"], self.reservation_id)
        self.assertEqual(response.data["public_id"], str(ticket.public_id))
        self.assertEqual(response.data["status"], Ticket.Status.VALID)
        self.assertIsNotNone(response.data["created_at"])
        self.assertIsNone(response.data["used_at"])
        self.assertIsNotNone(response.data["qr_payload"])

    def test_returned_qr_payload_verifies_with_existing_verifier(self):
        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 200, response.data)
        ticket = self.get_ticket()
        self.assertEqual(
            response.data["qr_payload"],
            generate_ticket_qr_payload(ticket),
        )
        self.assertTrue(verify_ticket_qr_payload(response.data["qr_payload"]))

    def test_returned_payload_is_compatible_with_existing_scanner(self):
        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )
        self.assertEqual(response.status_code, 200, response.data)

        scan_response = self.client_for(self.organizer).post(
            reverse("ticket-scan"),
            {"qr_payload": response.data["qr_payload"]},
            format="json",
        )

        self.assertEqual(scan_response.status_code, 200)
        self.assertEqual(scan_response.data, {"result": "ACCEPTED"})
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.USED)
        self.assertIsNotNone(ticket.used_at)

    def test_student_cannot_retrieve_another_students_ticket(self):
        other_ticket = self.get_other_ticket()
        response = self.client_for(self.student).get(
            self.ticket_url(self.other_reservation_id)
        )

        self.assertEqual(response.status_code, 404)
        content = response.content.decode("utf-8")
        self.assertNotIn(str(other_ticket.public_id), content)
        self.assertNotIn(
            generate_ticket_qr_payload(other_ticket),
            content,
        )

    def test_nonexistent_reservation_returns_privacy_safe_404(self):
        client = self.client_for(self.student)
        nonexistent_response = client.get(self.ticket_url(999999))
        other_response = client.get(self.ticket_url(self.other_reservation_id))

        self.assertEqual(nonexistent_response.status_code, 404)
        self.assertEqual(other_response.status_code, 404)
        self.assertEqual(nonexistent_response.data, other_response.data)
        self.assertEqual(
            nonexistent_response.data,
            {"detail": "Reservation not found."},
        )

    def test_missing_ticket_is_handled_safely(self):
        Ticket.objects.filter(pk=self.ticket_id).delete()
        before_count = Ticket.objects.count()

        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data, {"detail": "Ticket not found."})
        self.assertTrue(
            Reservation.objects.filter(pk=self.reservation_id).exists()
        )
        self.assertEqual(Ticket.objects.count(), before_count)
        self.assertFalse(
            Ticket.objects.filter(reservation_id=self.reservation_id).exists()
        )

    def test_used_ticket_remains_used_and_is_retrievable(self):
        ticket = self.get_ticket()
        payload = generate_ticket_qr_payload(ticket)
        scan_result = scan_ticket(self.organizer, payload)
        self.assertEqual(scan_result, TicketScanResult.ACCEPTED)
        ticket.refresh_from_db()
        original_used_at = ticket.used_at
        self.assertEqual(ticket.status, Ticket.Status.USED)
        before_count = Ticket.objects.count()

        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Ticket.Status.USED)
        self.assertEqual(response.data["public_id"], str(ticket.public_id))
        self.assertEqual(response.data["qr_payload"], payload)
        self.assertEqual(
            datetime.fromisoformat(
                response.data["used_at"].replace("Z", "+00:00")
            ),
            original_used_at,
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.USED)
        self.assertEqual(ticket.used_at, original_used_at)
        self.assertEqual(Ticket.objects.count(), before_count)

    def test_cancelled_ticket_does_not_return_usable_qr_payload(self):
        ticket = self.get_ticket()
        ticket.status = Ticket.Status.CANCELLED
        ticket.used_at = None
        ticket.full_clean()
        ticket.save()
        would_be_payload = generate_ticket_qr_payload(ticket)
        before_count = Ticket.objects.count()

        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Ticket.Status.CANCELLED)
        self.assertIsNone(response.data["qr_payload"])
        self.assertNotIn(
            would_be_payload,
            response.content.decode("utf-8"),
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)
        self.assertEqual(Ticket.objects.count(), before_count)

    def test_cancelled_reservation_does_not_return_usable_qr_payload(self):
        cancel_reservation(self.student, self.reservation_id)
        ticket = self.get_ticket()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        would_be_payload = generate_ticket_qr_payload(ticket)
        before_count = Ticket.objects.count()

        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Ticket.Status.CANCELLED)
        self.assertIsNone(response.data["qr_payload"])
        self.assertNotIn(
            would_be_payload,
            response.content.decode("utf-8"),
        )
        reservation = self.get_reservation()
        self.assertEqual(reservation.status, Reservation.Status.CANCELLED)
        self.assertIsNotNone(reservation.cancelled_at)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.used_at)
        self.assertEqual(Ticket.objects.count(), before_count)

    def test_cancelled_event_does_not_return_usable_qr_payload(self):
        event = Event.objects.get(pk=self.event_id)
        event.status = Event.Status.CANCELLED
        event.full_clean()
        event.save()
        ticket = self.get_ticket()
        would_be_payload = generate_ticket_qr_payload(ticket)

        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Ticket.Status.VALID)
        self.assertIsNone(response.data["qr_payload"])
        self.assertNotIn(
            would_be_payload,
            response.content.decode("utf-8"),
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)

    def test_retrieval_does_not_create_ticket_or_modify_state(self):
        ticket_before = self.get_ticket()
        reservation_before = self.get_reservation()
        ticket_count_before = Ticket.objects.count()
        ticket_snapshot = (
            ticket_before.public_id,
            ticket_before.status,
            ticket_before.created_at,
            ticket_before.updated_at,
            ticket_before.used_at,
        )
        reservation_snapshot = (
            reservation_before.status,
            reservation_before.updated_at,
            reservation_before.cancelled_at,
        )

        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Ticket.objects.count(), ticket_count_before)
        ticket_after = self.get_ticket()
        reservation_after = self.get_reservation()
        self.assertEqual(
            (
                ticket_after.public_id,
                ticket_after.status,
                ticket_after.created_at,
                ticket_after.updated_at,
                ticket_after.used_at,
            ),
            ticket_snapshot,
        )
        self.assertEqual(
            (
                reservation_after.status,
                reservation_after.updated_at,
                reservation_after.cancelled_at,
            ),
            reservation_snapshot,
        )

    def test_non_get_methods_return_405(self):
        ticket = self.get_ticket()
        before_count = Ticket.objects.count()
        client = self.client_for(self.student)
        url = self.ticket_url(self.reservation_id)

        responses = [
            client.post(url, {}, format="json"),
            client.put(url, {}, format="json"),
            client.patch(url, {}, format="json"),
            client.delete(url),
        ]

        for response in responses:
            self.assertEqual(response.status_code, 405)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)
        self.assertEqual(Ticket.objects.count(), before_count)

    def test_response_does_not_leak_sensitive_or_internal_data(self):
        response = self.client_for(self.student).get(
            self.ticket_url(self.reservation_id)
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            set(response.data.keys()),
            {
                "reservation_id",
                "public_id",
                "status",
                "created_at",
                "used_at",
                "qr_payload",
            },
        )
        content = response.content.decode("utf-8")
        forbidden_values = (
            settings.TICKET_SIGNING_SECRET,
            settings.SECRET_KEY,
            self.student.email,
            self.other_student.email,
            self.organizer.email,
        )
        for value in forbidden_values:
            if value:
                self.assertNotIn(value, content)
        for forbidden_field in (
            "id",
            "updated_at",
            "student",
            "event",
            "category",
        ):
            self.assertNotIn(forbidden_field, response.data)


FIXED_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=datetime_timezone.utc)
EXPECTED_FORECAST_DAY_FIELDS = frozenset(
    {
        "date",
        "weather_code",
        "temperature_max_c",
        "temperature_min_c",
        "precipitation_probability_max_percent",
        "precipitation_sum_mm",
        "wind_speed_max_kmh",
        "wind_gusts_max_kmh",
        "uv_index_max",
    }
)


class FakeOpenMeteoResponse:
    def __init__(self, body, status=200):
        if isinstance(body, bytes):
            self.body = body
        else:
            self.body = json.dumps(body).encode("utf-8")
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self, size=-1):
        if size is None or size < 0:
            return self.body
        return self.body[:size]

    def getcode(self):
        return self.status


def forecast_dates(start_date=date(2026, 12, 26), days=16):
    return [start_date + timedelta(days=offset) for offset in range(days)]


def make_provider_payload(
    dates,
    *,
    timezone_name="Europe/Berlin",
    daily_overrides=None,
    omit_variables=(),
):
    date_strings = [
        value.isoformat() if isinstance(value, date) else value
        for value in dates
    ]
    count = len(date_strings)
    daily = {
        "time": date_strings,
        "weather_code": [3] * count,
        "temperature_2m_max": [18.5] * count,
        "temperature_2m_min": [9.2] * count,
        "precipitation_probability_max": [20] * count,
        "precipitation_sum": [0.0] * count,
        "wind_speed_10m_max": [15.0] * count,
        "wind_gusts_10m_max": [23.0] * count,
        "uv_index_max": [3.0] * count,
    }
    if daily_overrides:
        daily.update(daily_overrides)
    for variable in omit_variables:
        daily.pop(variable, None)
    return {
        "latitude": 36.7538,
        "longitude": 3.0588,
        "timezone": timezone_name,
        "utc_offset_seconds": 3600,
        "daily_units": {
            "time": "iso8601",
            "weather_code": "wmo code",
            "temperature_2m_max": "°C",
        },
        "daily": daily,
    }


class WeatherServiceTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="weather-service-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )

    def setUp(self):
        cache.clear()

    def make_event(self, **overrides):
        start = overrides.pop(
            "start_date",
            FIXED_NOW + timedelta(days=1),
        )
        end = overrides.pop(
            "end_date",
            start + timedelta(hours=2),
        )
        data = {
            "organizer": self.organizer,
            "title": "Weather Service Event",
            "location": "Outdoor Field",
            "start_date": start,
            "end_date": end,
            "is_outdoor": True,
            "latitude": Decimal("36.753800"),
            "longitude": Decimal("3.058800"),
            "status": Event.Status.PUBLISHED,
        }
        data.update(overrides)
        return Event(**data)

    def call_without_http(self, event, *, now=FIXED_NOW):
        with (
            patch(
                "events.weather_services.timezone.now",
                return_value=now,
            ),
            patch(
                "urllib.request.urlopen",
                side_effect=AssertionError("Unexpected HTTP request"),
            ) as urlopen,
        ):
            result = get_event_weather(event)
        return result, urlopen

    def fetch_weather(
        self,
        event,
        payload=None,
        *,
        now=FIXED_NOW,
        side_effect=None,
        response=None,
    ):
        if response is None:
            if payload is None:
                payload = make_provider_payload(forecast_dates())
            response = FakeOpenMeteoResponse(payload)
        with patch(
            "events.weather_services.timezone.now",
            return_value=now,
        ):
            if side_effect is not None:
                with patch(
                    "urllib.request.urlopen",
                    side_effect=side_effect,
                ) as urlopen:
                    result = get_event_weather(event)
            else:
                with patch(
                    "urllib.request.urlopen",
                    return_value=response,
                ) as urlopen:
                    result = get_event_weather(event)
        return result, urlopen


class WeatherServiceEligibilityTests(WeatherServiceTestBase):
    def test_outdoor_event_with_valid_coordinates_returns_forecast(self):
        event = self.make_event()

        result, urlopen = self.fetch_weather(event)

        self.assertTrue(result["available"])
        self.assertEqual(result["timezone"], "Europe/Berlin")
        self.assertEqual(len(result["forecast"]), 1)
        self.assertEqual(result["forecast"][0]["date"], "2026-12-27")
        self.assertEqual(result["attribution"], ATTRIBUTION)
        self.assertEqual(urlopen.call_count, 1)

    def test_coordinate_boundary_values_are_accepted(self):
        boundaries = (
            (Decimal("-90"), Decimal("-180")),
            (Decimal("90"), Decimal("180")),
            (Decimal("-90.000000"), Decimal("180.000000")),
        )
        for latitude, longitude in boundaries:
            with self.subTest(latitude=latitude, longitude=longitude):
                cache.clear()
                event = self.make_event(
                    latitude=latitude,
                    longitude=longitude,
                )
                payload = make_provider_payload(
                    forecast_dates(),
                    timezone_name="UTC",
                )
                result, urlopen = self.fetch_weather(event, payload)
                self.assertTrue(result["available"])
                self.assertEqual(urlopen.call_count, 1)

    def test_indoor_event_returns_indoor_event_without_http_request(self):
        event = self.make_event(is_outdoor=False)

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "INDOOR_EVENT"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_missing_latitude_returns_missing_coordinates(self):
        event = self.make_event(latitude=None)

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "MISSING_COORDINATES"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_missing_longitude_returns_missing_coordinates(self):
        event = self.make_event(longitude=None)

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "MISSING_COORDINATES"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_latitude_below_minus_90_is_invalid(self):
        event = self.make_event(latitude=Decimal("-90.000001"))

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "INVALID_COORDINATES"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_latitude_above_90_is_invalid(self):
        event = self.make_event(latitude=Decimal("90.000001"))

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "INVALID_COORDINATES"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_longitude_below_minus_180_is_invalid(self):
        event = self.make_event(longitude=Decimal("-180.000001"))

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "INVALID_COORDINATES"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_longitude_above_180_is_invalid(self):
        event = self.make_event(longitude=Decimal("180.000001"))

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "INVALID_COORDINATES"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_non_finite_coordinates_are_invalid(self):
        invalid_values = (
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
            float("nan"),
            float("inf"),
            float("-inf"),
        )
        for value in invalid_values:
            for field in ("latitude", "longitude"):
                with self.subTest(value=value, field=field):
                    event = self.make_event(**{field: value})
                    result, urlopen = self.call_without_http(event)
                    self.assertEqual(
                        result,
                        {
                            "available": False,
                            "reason": "INVALID_COORDINATES",
                        },
                    )
                    self.assertEqual(urlopen.call_count, 0)

    def test_zero_coordinates_are_accepted(self):
        event = self.make_event(
            latitude=Decimal("0.000000"),
            longitude=Decimal("-0.000000"),
        )
        payload = make_provider_payload(
            forecast_dates(),
            timezone_name="UTC",
        )

        result, urlopen = self.fetch_weather(event, payload)

        self.assertTrue(result["available"])
        self.assertEqual(urlopen.call_count, 1)
        request = urlopen.call_args.args[0]
        query = parse_qs(urlparse(request.full_url).query)
        self.assertEqual(query["latitude"], ["0"])
        self.assertEqual(query["longitude"], ["0"])


class WeatherServiceWindowTests(WeatherServiceTestBase):
    def test_event_starting_today_is_eligible(self):
        start = FIXED_NOW + timedelta(hours=2)
        event = self.make_event(
            start_date=start,
            end_date=start + timedelta(hours=2),
            latitude=Decimal("36.753800"),
            longitude=Decimal("3.058800"),
        )
        payload = make_provider_payload(
            forecast_dates(),
            timezone_name="UTC",
        )

        result, urlopen = self.fetch_weather(event, payload)

        self.assertTrue(result["available"])
        self.assertEqual(result["forecast"][0]["date"], "2026-12-26")
        self.assertEqual(urlopen.call_count, 1)

    def test_event_starting_within_seven_days_is_eligible(self):
        start = FIXED_NOW + timedelta(days=3)
        event = self.make_event(
            start_date=start,
            end_date=start + timedelta(hours=2),
        )

        result, urlopen = self.fetch_weather(event)

        self.assertTrue(result["available"])
        self.assertEqual(result["forecast"][0]["date"], "2026-12-29")
        self.assertEqual(urlopen.call_count, 1)

    def test_event_starting_exactly_seven_days_from_now_is_eligible_without_display_date(self):
        start = FIXED_NOW + timedelta(days=7)
        event = self.make_event(
            start_date=start,
            end_date=start + timedelta(hours=2),
        )

        result, urlopen = self.fetch_weather(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        self.assertEqual(urlopen.call_count, 1)

    def test_event_starting_beyond_seven_days_is_outside_window(self):
        start = FIXED_NOW + timedelta(days=7, seconds=1)
        event = self.make_event(
            start_date=start,
            end_date=start + timedelta(hours=2),
        )

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "OUTSIDE_FORECAST_WINDOW"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_ended_event_is_outside_window(self):
        end = FIXED_NOW - timedelta(hours=1)
        event = self.make_event(
            start_date=end - timedelta(hours=2),
            end_date=end,
        )

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "OUTSIDE_FORECAST_WINDOW"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_ongoing_event_remains_eligible(self):
        event = self.make_event(
            start_date=FIXED_NOW - timedelta(days=1),
            end_date=FIXED_NOW + timedelta(days=1),
        )

        result, urlopen = self.fetch_weather(event)

        self.assertTrue(result["available"])
        self.assertEqual(urlopen.call_count, 1)

    def test_no_provider_call_for_ineligible_events(self):
        beyond_window = self.make_event(
            start_date=FIXED_NOW + timedelta(days=8),
            end_date=FIXED_NOW + timedelta(days=8, hours=2),
        )
        past = self.make_event(
            start_date=FIXED_NOW - timedelta(days=2),
            end_date=FIXED_NOW - timedelta(days=1),
        )
        for event in (beyond_window, past):
            with self.subTest(title=event.title, start=event.start_date):
                result, urlopen = self.call_without_http(event)
                self.assertEqual(
                    result["reason"],
                    "OUTSIDE_FORECAST_WINDOW",
                )
                self.assertEqual(urlopen.call_count, 0)


class WeatherServiceMultiDayTests(WeatherServiceTestBase):
    def test_multi_day_event_returns_matching_forecast_dates(self):
        event = self.make_event(
            start_date=datetime(
                2026,
                12,
                27,
                10,
                tzinfo=datetime_timezone.utc,
            ),
            end_date=datetime(
                2026,
                12,
                29,
                15,
                tzinfo=datetime_timezone.utc,
            ),
        )

        result, urlopen = self.fetch_weather(event)

        self.assertEqual(
            [day["date"] for day in result["forecast"]],
            ["2026-12-27", "2026-12-28", "2026-12-29"],
        )
        self.assertEqual(urlopen.call_count, 1)

    def test_only_approved_seven_day_display_window_is_returned(self):
        event = self.make_event(
            start_date=FIXED_NOW + timedelta(days=1),
            end_date=FIXED_NOW + timedelta(days=12),
        )

        result, _ = self.fetch_weather(event)

        selected_dates = [day["date"] for day in result["forecast"]]
        self.assertEqual(
            selected_dates,
            [
                "2026-12-27",
                "2026-12-28",
                "2026-12-29",
                "2026-12-30",
                "2026-12-31",
                "2027-01-01",
            ],
        )
        self.assertNotIn("2027-01-02", selected_dates)

    def test_ongoing_event_excludes_past_days(self):
        event = self.make_event(
            start_date=FIXED_NOW - timedelta(days=2),
            end_date=FIXED_NOW + timedelta(days=2),
        )

        result, _ = self.fetch_weather(event)

        self.assertEqual(
            [day["date"] for day in result["forecast"]],
            ["2026-12-26", "2026-12-27", "2026-12-28"],
        )

    def test_event_beyond_provider_horizon_returns_available_dates_only(self):
        event = self.make_event(
            start_date=datetime(
                2026,
                12,
                27,
                10,
                tzinfo=datetime_timezone.utc,
            ),
            end_date=datetime(
                2027,
                1,
                6,
                15,
                tzinfo=datetime_timezone.utc,
            ),
        )
        payload = make_provider_payload(
            [
                date(2026, 12, 27),
                date(2026, 12, 28),
                date(2026, 12, 29),
            ]
        )

        result, _ = self.fetch_weather(event, payload)

        self.assertEqual(
            [day["date"] for day in result["forecast"]],
            ["2026-12-27", "2026-12-28", "2026-12-29"],
        )

    def test_missing_overlapping_days_are_not_invented(self):
        event = self.make_event(
            start_date=datetime(
                2026,
                12,
                27,
                10,
                tzinfo=datetime_timezone.utc,
            ),
            end_date=datetime(
                2026,
                12,
                29,
                15,
                tzinfo=datetime_timezone.utc,
            ),
        )
        payload = make_provider_payload(
            [date(2026, 12, 27), date(2026, 12, 29)]
        )

        result, _ = self.fetch_weather(event, payload)

        self.assertEqual(
            [day["date"] for day in result["forecast"]],
            ["2026-12-27", "2026-12-29"],
        )

    def test_empty_matching_forecast_returns_weather_unavailable(self):
        event = self.make_event(
            start_date=datetime(
                2026,
                12,
                27,
                10,
                tzinfo=datetime_timezone.utc,
            ),
            end_date=datetime(
                2026,
                12,
                27,
                12,
                tzinfo=datetime_timezone.utc,
            ),
        )
        payload = make_provider_payload(
            [date(2027, 1, 5), date(2027, 1, 6)]
        )

        result, urlopen = self.fetch_weather(event, payload)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        self.assertEqual(urlopen.call_count, 1)


class WeatherServiceDisplayWindowBoundaryTests(WeatherServiceTestBase):
    def test_today_is_included_in_forecast_display_window(self):
        event = self.make_event(
            start_date=FIXED_NOW,
            end_date=FIXED_NOW + timedelta(hours=2),
        )

        result, _ = self.fetch_weather(event)

        self.assertTrue(result["available"])
        self.assertEqual(
            [day["date"] for day in result["forecast"]],
            ["2026-12-26"],
        )

    def test_today_plus_six_days_is_included_in_forecast_display_window(self):
        start = FIXED_NOW + timedelta(days=6)
        event = self.make_event(
            start_date=start,
            end_date=start + timedelta(hours=2),
        )

        result, _ = self.fetch_weather(event)

        self.assertTrue(result["available"])
        self.assertEqual(
            [day["date"] for day in result["forecast"]],
            ["2027-01-01"],
        )

    def test_today_plus_seven_days_is_excluded_from_forecast_display_window(self):
        start = FIXED_NOW + timedelta(days=7)
        event = self.make_event(
            start_date=start,
            end_date=start + timedelta(hours=2),
        )
        payload = make_provider_payload(
            [date(2027, 1, 1), date(2027, 1, 2)],
            timezone_name="Europe/Berlin",
        )

        result, urlopen = self.fetch_weather(event, payload)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        self.assertEqual(urlopen.call_count, 1)

    def test_forecast_response_never_contains_more_than_seven_calendar_dates(self):
        event = self.make_event(
            start_date=FIXED_NOW - timedelta(days=1),
            end_date=FIXED_NOW + timedelta(days=10),
        )
        payload = make_provider_payload(
            forecast_dates(date(2026, 12, 25), days=17),
            timezone_name="Europe/Berlin",
        )

        result, _ = self.fetch_weather(event, payload)

        selected_dates = [day["date"] for day in result["forecast"]]
        self.assertEqual(
            selected_dates,
            [
                "2026-12-26",
                "2026-12-27",
                "2026-12-28",
                "2026-12-29",
                "2026-12-30",
                "2026-12-31",
                "2027-01-01",
            ],
        )
        self.assertEqual(len(selected_dates), 7)
        self.assertNotIn("2026-12-25", selected_dates)
        self.assertNotIn("2027-01-02", selected_dates)

    def test_multi_day_event_dates_are_still_intersected_with_display_window(self):
        inside_start = FIXED_NOW + timedelta(days=2)
        event_inside = self.make_event(
            start_date=inside_start,
            end_date=inside_start + timedelta(days=2),
        )

        inside_result, _ = self.fetch_weather(event_inside)
        self.assertEqual(
            [day["date"] for day in inside_result["forecast"]],
            ["2026-12-28", "2026-12-29", "2026-12-30"],
        )

        cache.clear()
        overflow_start = FIXED_NOW + timedelta(days=5)
        event_overflow = self.make_event(
            start_date=overflow_start,
            end_date=FIXED_NOW + timedelta(days=9),
        )

        overflow_result, _ = self.fetch_weather(event_overflow)
        self.assertEqual(
            [day["date"] for day in overflow_result["forecast"]],
            ["2026-12-31", "2027-01-01"],
        )


class WeatherServiceTimezoneTests(WeatherServiceTestBase):
    def test_utc_date_differs_from_local_forecast_date(self):
        now = datetime(
            2026,
            12,
            26,
            20,
            0,
            tzinfo=datetime_timezone.utc,
        )
        start = datetime(
            2026,
            12,
            26,
            23,
            30,
            tzinfo=datetime_timezone.utc,
        )
        event = self.make_event(
            start_date=start,
            end_date=start + timedelta(hours=2),
        )
        payload = make_provider_payload(
            [date(2026, 12, 26), date(2026, 12, 27)],
            timezone_name="Europe/Berlin",
        )

        result, _ = self.fetch_weather(event, payload, now=now)

        local_date = start.astimezone(ZoneInfo("Europe/Berlin")).date()
        self.assertEqual(local_date, date(2026, 12, 27))
        self.assertEqual(start.date(), date(2026, 12, 26))
        self.assertEqual(
            [day["date"] for day in result["forecast"]],
            ["2026-12-27"],
        )

    def test_event_near_midnight_utc_maps_to_local_forecast_date(self):
        now = datetime(
            2026,
            12,
            26,
            12,
            0,
            tzinfo=datetime_timezone.utc,
        )
        start = datetime(
            2026,
            12,
            27,
            2,
            0,
            tzinfo=datetime_timezone.utc,
        )
        event = self.make_event(
            start_date=start,
            end_date=start + timedelta(hours=1),
        )
        payload = make_provider_payload(
            [date(2026, 12, 26), date(2026, 12, 27)],
            timezone_name="America/New_York",
        )

        result, _ = self.fetch_weather(event, payload, now=now)

        local_date = start.astimezone(ZoneInfo("America/New_York")).date()
        self.assertEqual(start.date(), date(2026, 12, 27))
        self.assertEqual(local_date, date(2026, 12, 26))
        self.assertEqual(
            [day["date"] for day in result["forecast"]],
            ["2026-12-26"],
        )
        self.assertEqual(result["timezone"], "America/New_York")

    def test_dst_boundary_uses_zoneinfo_for_local_dates(self):
        now = datetime(
            2026,
            3,
            27,
            10,
            0,
            tzinfo=datetime_timezone.utc,
        )
        start = datetime(
            2026,
            3,
            29,
            1,
            30,
            tzinfo=datetime_timezone.utc,
        )
        event = self.make_event(
            start_date=start,
            end_date=start + timedelta(hours=1, minutes=30),
        )
        payload = make_provider_payload(
            forecast_dates(date(2026, 3, 27), days=7),
            timezone_name="Europe/Berlin",
        )

        result, _ = self.fetch_weather(event, payload, now=now)

        berlin_start = start.astimezone(ZoneInfo("Europe/Berlin"))
        self.assertEqual(berlin_start.date(), date(2026, 3, 29))
        self.assertEqual(berlin_start.utcoffset(), timedelta(hours=2))
        self.assertEqual(
            [day["date"] for day in result["forecast"]],
            ["2026-03-29"],
        )

    def test_invalid_provider_timezone_returns_weather_unavailable(self):
        invalid_timezones = ("Invalid/Zone", "Mars/Olympus", "", None, 123)
        for timezone_name in invalid_timezones:
            with self.subTest(timezone_name=timezone_name):
                cache.clear()
                event = self.make_event()
                payload = make_provider_payload(
                    forecast_dates(),
                    timezone_name=timezone_name,
                )
                result, urlopen = self.fetch_weather(event, payload)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )
                self.assertEqual(urlopen.call_count, 1)


class WeatherServiceProviderTests(WeatherServiceTestBase):
    def test_successful_response_maps_every_requested_variable(self):
        event = self.make_event()
        payload = make_provider_payload(
            [date(2026, 12, 27)],
            daily_overrides={
                "weather_code": [2],
                "temperature_2m_max": [18.5],
                "temperature_2m_min": [9.2],
                "precipitation_probability_max": [20],
                "precipitation_sum": [0.0],
                "wind_speed_10m_max": [15.0],
                "wind_gusts_10m_max": [23.0],
                "uv_index_max": [3.0],
            },
        )

        result, _ = self.fetch_weather(event, payload)

        self.assertEqual(
            result["forecast"],
            [
                {
                    "date": "2026-12-27",
                    "weather_code": 2,
                    "temperature_max_c": 18.5,
                    "temperature_min_c": 9.2,
                    "precipitation_probability_max_percent": 20.0,
                    "precipitation_sum_mm": 0.0,
                    "wind_speed_max_kmh": 15.0,
                    "wind_gusts_max_kmh": 23.0,
                    "uv_index_max": 3.0,
                }
            ],
        )
        self.assertEqual(
            set(result["forecast"][0].keys()),
            set(EXPECTED_FORECAST_DAY_FIELDS),
        )
        self.assertIsInstance(result["forecast"][0]["weather_code"], int)

    def test_request_includes_expected_query_parameters(self):
        event = self.make_event()

        _, urlopen = self.fetch_weather(event)

        request = urlopen.call_args.args[0]
        parsed_url = urlparse(request.full_url)
        query = parse_qs(parsed_url.query)
        self.assertEqual(
            f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}",
            OPEN_METEO_FORECAST_URL,
        )
        self.assertEqual(query["latitude"], ["36.7538"])
        self.assertEqual(query["longitude"], ["3.0588"])
        self.assertEqual(
            query["daily"],
            [",".join(name for name, _ in DAILY_FIELDS)],
        )
        self.assertEqual(query["timezone"], ["auto"])
        self.assertEqual(query["forecast_days"], ["16"])
        self.assertEqual(
            set(query.keys()),
            {"latitude", "longitude", "daily", "timezone", "forecast_days"},
        )
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 5)

    def test_request_uses_timezone_auto_and_forecast_days_16(self):
        event = self.make_event()

        _, urlopen = self.fetch_weather(event)

        request = urlopen.call_args.args[0]
        query = parse_qs(urlparse(request.full_url).query)
        self.assertEqual(query["timezone"], ["auto"])
        self.assertEqual(query["forecast_days"], ["16"])

    def test_timeout_maps_to_weather_unavailable(self):
        event = self.make_event()
        errors = (
            TimeoutError("timeout-secret-marker"),
            socket.timeout("socket-timeout-secret-marker"),
            URLError("url-timeout-secret-marker"),
        )
        for error in errors:
            with self.subTest(error=repr(error)):
                cache.clear()
                result, urlopen = self.fetch_weather(
                    event,
                    side_effect=error,
                )
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )
                self.assertEqual(urlopen.call_count, 1)

    def test_http_429_maps_to_weather_unavailable(self):
        event = self.make_event()
        error = HTTPError(
            OPEN_METEO_FORECAST_URL,
            429,
            "rate-limit-secret-marker",
            hdrs=None,
            fp=None,
        )

        result, _ = self.fetch_weather(event, side_effect=error)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )

    def test_http_500_and_503_map_to_weather_unavailable(self):
        event = self.make_event()
        for status_code in (500, 503):
            with self.subTest(status_code=status_code):
                cache.clear()
                error = HTTPError(
                    OPEN_METEO_FORECAST_URL,
                    status_code,
                    "server-error-secret-marker",
                    hdrs=None,
                    fp=None,
                )
                result, _ = self.fetch_weather(event, side_effect=error)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )

    def test_non_200_response_status_maps_to_weather_unavailable(self):
        event = self.make_event()
        payload = make_provider_payload(forecast_dates())
        response = FakeOpenMeteoResponse(payload, status=503)

        result, _ = self.fetch_weather(event, response=response)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )

    def test_invalid_json_maps_to_weather_unavailable(self):
        event = self.make_event()
        response = FakeOpenMeteoResponse(b'{"daily": invalid json marker')

        result, _ = self.fetch_weather(event, response=response)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )

    def test_invalid_utf8_maps_to_weather_unavailable(self):
        event = self.make_event()
        response = FakeOpenMeteoResponse(b"\xff\xfeinvalid-utf8-marker")

        result, _ = self.fetch_weather(event, response=response)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )

    def test_missing_daily_object_maps_to_weather_unavailable(self):
        event = self.make_event()
        payload_without_daily = make_provider_payload(forecast_dates())
        payload_without_daily.pop("daily")
        invalid_payloads = (
            payload_without_daily,
            {"timezone": "Europe/Berlin", "daily": []},
            {"timezone": "Europe/Berlin", "daily": "not-an-object"},
        )
        for payload in invalid_payloads:
            with self.subTest(payload_type=type(payload.get("daily")).__name__):
                cache.clear()
                result, _ = self.fetch_weather(event, payload)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )

    def test_missing_daily_variable_maps_to_weather_unavailable(self):
        event = self.make_event()
        for provider_name, _ in DAILY_FIELDS:
            with self.subTest(provider_name=provider_name):
                cache.clear()
                payload = make_provider_payload(
                    forecast_dates(),
                    omit_variables=(provider_name,),
                )
                result, _ = self.fetch_weather(event, payload)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )

    def test_empty_or_missing_time_list_maps_to_weather_unavailable(self):
        event = self.make_event()
        empty_payload = make_provider_payload([])
        missing_time_payload = make_provider_payload([date(2026, 12, 27)])
        missing_time_payload["daily"].pop("time")
        for label, payload in (
            ("empty", empty_payload),
            ("missing", missing_time_payload),
        ):
            with self.subTest(case=label):
                cache.clear()
                result, _ = self.fetch_weather(event, payload)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )

    def test_mismatched_daily_array_lengths_map_to_unavailable(self):
        event = self.make_event()
        payload = make_provider_payload(forecast_dates())
        payload["daily"]["temperature_2m_max"] = [18.5]

        result, _ = self.fetch_weather(event, payload)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )

    def test_invalid_or_non_chronological_dates_map_to_unavailable(self):
        event = self.make_event()
        invalid_date_cases = (
            ["not-a-date"],
            ["2026-12-99"],
            ["20261227"],
            ["2026-12-28", "2026-12-27"],
            ["2026-12-27", "2026-12-27"],
            [20261227],
        )
        for raw_dates in invalid_date_cases:
            with self.subTest(dates=raw_dates):
                cache.clear()
                all_arrays = {
                    provider_name: [3] * len(raw_dates)
                    for provider_name, _ in DAILY_FIELDS
                }
                payload = make_provider_payload(
                    raw_dates,
                    daily_overrides=all_arrays,
                )
                result, _ = self.fetch_weather(event, payload)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )

    def test_non_numeric_values_map_to_weather_unavailable(self):
        event = self.make_event()
        invalid_values = ("18.5", None, [], {}, {"value": 18.5})
        for invalid_value in invalid_values:
            with self.subTest(value=repr(invalid_value)):
                cache.clear()
                payload = make_provider_payload(
                    [date(2026, 12, 27)],
                    daily_overrides={
                        "temperature_2m_max": [invalid_value],
                    },
                )
                result, _ = self.fetch_weather(event, payload)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )

    def test_boolean_values_are_not_accepted_as_numbers(self):
        event = self.make_event()
        for provider_name, _ in DAILY_FIELDS:
            with self.subTest(provider_name=provider_name):
                cache.clear()
                payload = make_provider_payload(
                    [date(2026, 12, 27)],
                    daily_overrides={provider_name: [True]},
                )
                result, _ = self.fetch_weather(event, payload)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )

    def test_non_finite_values_map_to_weather_unavailable(self):
        event = self.make_event()
        invalid_numbers = (
            float("nan"),
            float("inf"),
            float("-inf"),
            10**400,
        )
        for invalid_number in invalid_numbers:
            with self.subTest(value=repr(invalid_number)):
                cache.clear()
                payload = make_provider_payload(
                    [date(2026, 12, 27)],
                    daily_overrides={
                        "temperature_2m_max": [invalid_number],
                    },
                )
                result, _ = self.fetch_weather(event, payload)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )

    def test_non_integer_weather_code_is_rejected(self):
        event = self.make_event()
        payload = make_provider_payload(
            [date(2026, 12, 27)],
            daily_overrides={"weather_code": [3.5]},
        )

        result, _ = self.fetch_weather(event, payload)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )

    def test_non_object_json_root_maps_to_unavailable(self):
        event = self.make_event()
        for root_value in ([], "string-root", 123, None):
            with self.subTest(root=repr(root_value)):
                cache.clear()
                response = FakeOpenMeteoResponse(root_value)
                result, _ = self.fetch_weather(event, response=response)
                self.assertEqual(
                    result,
                    {"available": False, "reason": "WEATHER_UNAVAILABLE"},
                )

    def test_excessive_response_body_size_is_rejected(self):
        event = self.make_event()
        oversized = FakeOpenMeteoResponse(b"x" * (MAX_RESPONSE_BYTES + 1))

        result, _ = self.fetch_weather(event, response=oversized)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        self.assertIsNone(
            cache.get(f"{OPEN_METEO_CACHE_KEY_PREFIX}:36.7538:3.0588")
        )

    def test_upstream_error_details_are_not_returned_by_service(self):
        event = self.make_event()
        marker = "secret-upstream-marker"
        error = HTTPError(
            OPEN_METEO_FORECAST_URL,
            500,
            marker,
            hdrs=None,
            fp=None,
        )

        result, _ = self.fetch_weather(event, side_effect=error)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        self.assertNotIn(marker, json.dumps(result))

    def test_unexpected_programming_error_is_not_swallowed(self):
        event = self.make_event()

        with self.assertRaises(RuntimeError):
            self.fetch_weather(
                event,
                side_effect=RuntimeError("unexpected programming error"),
            )


class WeatherServiceCacheTests(WeatherServiceTestBase):
    def test_first_call_invokes_http_and_second_call_uses_cache(self):
        event = self.make_event()
        payload = make_provider_payload(forecast_dates())
        response = FakeOpenMeteoResponse(payload)

        with (
            patch(
                "events.weather_services.timezone.now",
                return_value=FIXED_NOW,
            ),
            patch(
                "urllib.request.urlopen",
                return_value=response,
            ) as urlopen,
        ):
            first = get_event_weather(event)
            second = get_event_weather(event)

        self.assertTrue(first["available"])
        self.assertEqual(first, second)
        self.assertEqual(urlopen.call_count, 1)

    def test_cached_provider_data_is_filtered_for_each_event(self):
        first_event = self.make_event(
            start_date=datetime(
                2026,
                12,
                27,
                10,
                tzinfo=datetime_timezone.utc,
            ),
            end_date=datetime(
                2026,
                12,
                27,
                12,
                tzinfo=datetime_timezone.utc,
            ),
        )
        second_event = self.make_event(
            start_date=datetime(
                2026,
                12,
                28,
                10,
                tzinfo=datetime_timezone.utc,
            ),
            end_date=datetime(
                2026,
                12,
                28,
                12,
                tzinfo=datetime_timezone.utc,
            ),
        )
        payload = make_provider_payload(forecast_dates())
        response = FakeOpenMeteoResponse(payload)

        with (
            patch(
                "events.weather_services.timezone.now",
                return_value=FIXED_NOW,
            ),
            patch(
                "urllib.request.urlopen",
                return_value=response,
            ) as urlopen,
        ):
            first = get_event_weather(first_event)
            second = get_event_weather(second_event)

        self.assertEqual(first["forecast"][0]["date"], "2026-12-27")
        self.assertEqual(second["forecast"][0]["date"], "2026-12-28")
        self.assertEqual(urlopen.call_count, 1)

    def test_cache_key_uses_normalized_coordinates_and_version_prefix(self):
        event = self.make_event()

        with patch("events.weather_services.cache.set") as cache_set:
            result, _ = self.fetch_weather(event)

        self.assertTrue(result["available"])
        cache_set.assert_called_once()
        cache_key = cache_set.call_args.args[0]
        self.assertEqual(cache_key, "weather:v1:forecast:36.7538:3.0588")
        self.assertTrue(cache_key.startswith(OPEN_METEO_CACHE_KEY_PREFIX))
        self.assertNotIn("000", cache_key)

    def test_successful_data_uses_30_minute_cache_ttl(self):
        event = self.make_event()

        with patch("events.weather_services.cache.set") as cache_set:
            result, _ = self.fetch_weather(event)

        self.assertTrue(result["available"])
        cache_set.assert_called_once()
        self.assertEqual(OPEN_METEO_CACHE_TTL_SECONDS, 30 * 60)
        self.assertEqual(cache_set.call_args.kwargs["timeout"], 1800)
        cached_value = cache_set.call_args.args[1]
        self.assertEqual(cached_value["timezone"], "Europe/Berlin")
        self.assertEqual(len(cached_value["days"]), 16)

    def test_failures_are_not_cached(self):
        event = self.make_event()
        error = HTTPError(
            OPEN_METEO_FORECAST_URL,
            503,
            "server-error-secret-marker",
            hdrs=None,
            fp=None,
        )

        with patch("events.weather_services.cache.set") as cache_set:
            result, _ = self.fetch_weather(event, side_effect=error)

        self.assertEqual(
            result,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        cache_set.assert_not_called()

    def test_call_after_failure_requests_provider_again(self):
        event = self.make_event()
        payload = make_provider_payload(forecast_dates())
        error = HTTPError(
            OPEN_METEO_FORECAST_URL,
            503,
            "server-error-secret-marker",
            hdrs=None,
            fp=None,
        )
        responses = [error, FakeOpenMeteoResponse(payload)]

        with (
            patch(
                "events.weather_services.timezone.now",
                return_value=FIXED_NOW,
            ),
            patch(
                "urllib.request.urlopen",
                side_effect=responses,
            ) as urlopen,
        ):
            first = get_event_weather(event)
            second = get_event_weather(event)

        self.assertEqual(
            first,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        self.assertTrue(second["available"])
        self.assertEqual(urlopen.call_count, 2)

    def test_expired_cache_triggers_new_http_call(self):
        event = self.make_event()
        payload = make_provider_payload(forecast_dates())
        response = FakeOpenMeteoResponse(payload)
        cache_key = f"{OPEN_METEO_CACHE_KEY_PREFIX}:36.7538:3.0588"

        with (
            patch(
                "events.weather_services.timezone.now",
                return_value=FIXED_NOW,
            ),
            patch(
                "urllib.request.urlopen",
                return_value=response,
            ) as urlopen,
        ):
            first = get_event_weather(event)
            cached_value = cache.get(cache_key)
            self.assertIsNotNone(cached_value)
            cache.set(cache_key, cached_value, timeout=0)
            self.assertIsNone(cache.get(cache_key))
            second = get_event_weather(event)

        self.assertTrue(first["available"])
        self.assertTrue(second["available"])
        self.assertEqual(urlopen.call_count, 2)

    def test_cache_get_failure_falls_back_to_provider_request(self):
        event = self.make_event()

        with patch.object(
            weather_services.cache,
            "get",
            side_effect=RuntimeError("cache-secret-marker"),
        ):
            result, urlopen = self.fetch_weather(event)

        self.assertTrue(result["available"])
        self.assertEqual(urlopen.call_count, 1)
        self.assertNotIn("cache-secret-marker", json.dumps(result))

    def test_cache_set_failure_does_not_break_response(self):
        event = self.make_event()

        with patch.object(
            weather_services.cache,
            "set",
            side_effect=RuntimeError("cache-secret-marker"),
        ):
            result, urlopen = self.fetch_weather(event)

        self.assertTrue(result["available"])
        self.assertEqual(urlopen.call_count, 1)
        self.assertNotIn("cache-secret-marker", json.dumps(result))

    def test_malformed_cached_forecast_is_treated_as_miss(self):
        event = self.make_event()
        cache_key = f"{OPEN_METEO_CACHE_KEY_PREFIX}:36.7538:3.0588"
        cache.set(cache_key, {"unexpected": "cached-shape"})

        result, urlopen = self.fetch_weather(event)

        self.assertTrue(result["available"])
        self.assertEqual(urlopen.call_count, 1)


class WeatherServiceStatusTests(WeatherServiceTestBase):
    def test_cancelled_event_returns_event_not_active_without_http(self):
        event = self.make_event(status=Event.Status.CANCELLED)

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "EVENT_NOT_ACTIVE"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_completed_event_returns_event_not_active_without_http(self):
        event = self.make_event(status=Event.Status.COMPLETED)

        result, urlopen = self.call_without_http(event)

        self.assertEqual(
            result,
            {"available": False, "reason": "EVENT_NOT_ACTIVE"},
        )
        self.assertEqual(urlopen.call_count, 0)


class WeatherEventAPITestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organizer = User.objects.create_user(
            email="weather-api-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.other_organizer = User.objects.create_user(
            email="weather-api-other-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        cls.student = User.objects.create_user(
            email="weather-api-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )

        cls.published_outdoor = cls.create_event(
            cls.organizer,
            "Published Outdoor",
        )
        cls.draft_own = cls.create_event(
            cls.organizer,
            "Draft Own",
            status_value=Event.Status.DRAFT,
        )
        cls.cancelled_own = cls.create_event(
            cls.organizer,
            "Cancelled Own",
            status_value=Event.Status.CANCELLED,
        )
        cls.completed_own = cls.create_event(
            cls.organizer,
            "Completed Own",
            status_value=Event.Status.COMPLETED,
        )
        cls.published_other = cls.create_event(
            cls.other_organizer,
            "Published Other",
        )
        cls.draft_other = cls.create_event(
            cls.other_organizer,
            "Draft Other",
            status_value=Event.Status.DRAFT,
        )
        cls.cancelled_other = cls.create_event(
            cls.other_organizer,
            "Cancelled Other",
            status_value=Event.Status.CANCELLED,
        )
        cls.indoor_published = cls.create_event(
            cls.organizer,
            "Indoor Published",
            is_outdoor=False,
        )
        cls.missing_coords_published = cls.create_event(
            cls.organizer,
            "Missing Coordinates Published",
            latitude=None,
            longitude=None,
        )
        cls.invalid_coords_published = cls.create_event(
            cls.organizer,
            "Invalid Coordinates Published",
            latitude=Decimal("95.000000"),
        )
        cls.outside_window_published = cls.create_event(
            cls.organizer,
            "Outside Window Published",
            start_date=FIXED_NOW + timedelta(days=8),
            end_date=FIXED_NOW + timedelta(days=8, hours=2),
        )

    @classmethod
    def create_event(
        cls,
        organizer,
        title,
        *,
        status_value=Event.Status.PUBLISHED,
        is_outdoor=True,
        latitude=Decimal("36.753800"),
        longitude=Decimal("3.058800"),
        start_date=None,
        end_date=None,
    ):
        start = start_date or (FIXED_NOW + timedelta(days=1))
        end = end_date or (start + timedelta(hours=2))
        return Event.objects.create(
            organizer=organizer,
            title=title,
            location="Outdoor Field",
            start_date=start,
            end_date=end,
            is_outdoor=is_outdoor,
            latitude=latitude,
            longitude=longitude,
            status=status_value,
        )

    def setUp(self):
        cache.clear()

    def client_for(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def weather_url(self, event_or_pk):
        pk = (
            event_or_pk.pk
            if hasattr(event_or_pk, "pk")
            else event_or_pk
        )
        return reverse("event-weather", kwargs={"pk": pk})

    def get_weather(
        self,
        client,
        event_or_pk,
        *,
        now=FIXED_NOW,
        payload=None,
        side_effect=None,
        response=None,
    ):
        url = self.weather_url(event_or_pk)
        if response is None:
            if payload is None:
                payload = make_provider_payload(forecast_dates())
            response = FakeOpenMeteoResponse(payload)
        with patch(
            "events.weather_services.timezone.now",
            return_value=now,
        ):
            if side_effect is not None:
                with patch(
                    "urllib.request.urlopen",
                    side_effect=side_effect,
                ) as urlopen:
                    api_response = client.get(url)
            else:
                with patch(
                    "urllib.request.urlopen",
                    return_value=response,
                ) as urlopen:
                    api_response = client.get(url)
        return api_response, urlopen

    def get_weather_without_http(
        self,
        client,
        event_or_pk,
        *,
        now=FIXED_NOW,
    ):
        url = self.weather_url(event_or_pk)
        with (
            patch(
                "events.weather_services.timezone.now",
                return_value=now,
            ),
            patch(
                "urllib.request.urlopen",
                side_effect=AssertionError("Unexpected HTTP request"),
            ) as urlopen,
        ):
            api_response = client.get(url)
        return api_response, urlopen


class WeatherEventAPITests(WeatherEventAPITestBase):
    def test_anonymous_request_returns_401(self):
        for event in (self.published_outdoor, self.draft_own):
            with self.subTest(event=event.title):
                response, urlopen = self.get_weather(
                    APIClient(),
                    event,
                )
                self.assertEqual(response.status_code, 401)
                self.assertEqual(urlopen.call_count, 0)

    def test_student_accesses_published_outdoor_event(self):
        response, urlopen = self.get_weather(
            self.client_for(self.student),
            self.published_outdoor,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["available"])
        self.assertEqual(response.data["timezone"], "Europe/Berlin")
        self.assertEqual(
            response.data["forecast"][0]["date"],
            "2026-12-27",
        )
        self.assertEqual(
            response.data["attribution"],
            {
                "text": "Weather data by Open-Meteo.com",
                "url": "https://open-meteo.com/",
            },
        )
        self.assertEqual(urlopen.call_count, 1)

    def test_student_cannot_access_draft_event(self):
        response, urlopen = self.get_weather_without_http(
            self.client_for(self.student),
            self.draft_own,
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(urlopen.call_count, 0)

    def test_student_cannot_access_cancelled_or_completed_unpublished(self):
        client = self.client_for(self.student)
        for event in (self.cancelled_own, self.completed_own):
            with self.subTest(event=event.title):
                response, urlopen = self.get_weather_without_http(
                    client,
                    event,
                )
                self.assertEqual(response.status_code, 404)
                self.assertEqual(urlopen.call_count, 0)

    def test_organizer_accesses_own_draft_event(self):
        response, urlopen = self.get_weather(
            self.client_for(self.organizer),
            self.draft_own,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["available"])
        self.assertEqual(urlopen.call_count, 1)

    def test_organizer_accesses_own_published_event(self):
        response, urlopen = self.get_weather(
            self.client_for(self.organizer),
            self.published_outdoor,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["available"])
        self.assertEqual(urlopen.call_count, 1)

    def test_organizer_accesses_another_organizers_published_event(self):
        response, urlopen = self.get_weather(
            self.client_for(self.organizer),
            self.published_other,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["available"])
        self.assertEqual(urlopen.call_count, 1)

    def test_organizer_cannot_access_another_organizers_unpublished_event(self):
        client = self.client_for(self.organizer)
        for event in (self.draft_other, self.cancelled_other):
            with self.subTest(event=event.title):
                response, urlopen = self.get_weather_without_http(
                    client,
                    event,
                )
                self.assertEqual(response.status_code, 404)
                self.assertEqual(urlopen.call_count, 0)

    def test_nonexistent_event_returns_404(self):
        for user in (self.student, self.organizer):
            with self.subTest(user=user.email):
                response, urlopen = self.get_weather_without_http(
                    self.client_for(user),
                    999999,
                )
                self.assertEqual(response.status_code, 404)
                self.assertEqual(urlopen.call_count, 0)

    def test_indoor_event_returns_200_unavailable(self):
        response, urlopen = self.get_weather_without_http(
            self.client_for(self.student),
            self.indoor_published,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {"available": False, "reason": "INDOOR_EVENT"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_missing_coordinates_return_200_unavailable(self):
        response, urlopen = self.get_weather_without_http(
            self.client_for(self.student),
            self.missing_coords_published,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {"available": False, "reason": "MISSING_COORDINATES"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_invalid_coordinates_return_200_unavailable(self):
        response, urlopen = self.get_weather_without_http(
            self.client_for(self.student),
            self.invalid_coords_published,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {"available": False, "reason": "INVALID_COORDINATES"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_outside_window_event_returns_200_unavailable(self):
        response, urlopen = self.get_weather_without_http(
            self.client_for(self.student),
            self.outside_window_published,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {"available": False, "reason": "OUTSIDE_FORECAST_WINDOW"},
        )
        self.assertEqual(urlopen.call_count, 0)

    def test_cancelled_and_completed_events_return_200_unavailable(self):
        client = self.client_for(self.organizer)
        for event in (self.cancelled_own, self.completed_own):
            with self.subTest(event=event.title):
                response, urlopen = self.get_weather_without_http(
                    client,
                    event,
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.data,
                    {"available": False, "reason": "EVENT_NOT_ACTIVE"},
                )
                self.assertEqual(urlopen.call_count, 0)

    def test_provider_timeout_returns_200_unavailable(self):
        response, urlopen = self.get_weather(
            self.client_for(self.student),
            self.published_outdoor,
            side_effect=TimeoutError("timeout-secret-marker"),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        self.assertEqual(urlopen.call_count, 1)
        self.assertNotIn(
            "timeout-secret-marker",
            response.content.decode("utf-8"),
        )

    def test_provider_http_failure_returns_200_unavailable(self):
        error = HTTPError(
            OPEN_METEO_FORECAST_URL,
            503,
            "api-error-secret-marker",
            hdrs=None,
            fp=None,
        )

        response, urlopen = self.get_weather(
            self.client_for(self.student),
            self.published_outdoor,
            side_effect=error,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        self.assertEqual(urlopen.call_count, 1)
        self.assertNotIn(
            "api-error-secret-marker",
            response.content.decode("utf-8"),
        )

    def test_invalid_provider_response_returns_200_unavailable(self):
        client = self.client_for(self.student)
        invalid_responses = (
            FakeOpenMeteoResponse(b"{invalid-json-secret-marker"),
            FakeOpenMeteoResponse(
                {
                    "timezone": "Europe/Berlin",
                    "daily": {
                        "time": ["2026-12-27"],
                    },
                }
            ),
        )
        for index, provider_response in enumerate(invalid_responses):
            with self.subTest(response_index=index):
                cache.clear()
                response, urlopen = self.get_weather(
                    client,
                    self.published_outdoor,
                    response=provider_response,
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.data,
                    {
                        "available": False,
                        "reason": "WEATHER_UNAVAILABLE",
                    },
                )
                self.assertEqual(urlopen.call_count, 1)
                content = response.content.decode("utf-8")
                self.assertNotIn("invalid-json-secret-marker", content)
                self.assertNotIn("Traceback", content)

    def test_get_request_succeeds(self):
        response, urlopen = self.get_weather(
            self.client_for(self.student),
            self.published_outdoor,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("application/json", response["Content-Type"])
        self.assertEqual(urlopen.call_count, 1)

    def test_non_get_methods_return_405(self):
        client = self.client_for(self.organizer)
        url = self.weather_url(self.published_outdoor)
        methods = ("post", "put", "patch", "delete")
        with patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("Unexpected HTTP request"),
        ) as urlopen:
            for method in methods:
                with self.subTest(method=method):
                    if method == "delete":
                        response = getattr(client, method)(url)
                    else:
                        response = getattr(client, method)(
                            url,
                            {},
                            format="json",
                        )
                    self.assertEqual(response.status_code, 405)
        self.assertEqual(urlopen.call_count, 0)

    def test_response_contains_only_approved_fields(self):
        payload = make_provider_payload(forecast_dates())
        payload["generationtime_ms"] = 0.123
        payload["provider_secret_marker"] = "provider-secret-marker"
        payload["daily"]["extra_variable"] = [
            "extra-secret-marker"
        ] * len(payload["daily"]["time"])
        payload["daily_units"]["secret_unit"] = "secret-unit-marker"

        response, _ = self.get_weather(
            self.client_for(self.student),
            self.published_outdoor,
            payload=payload,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(response.data.keys()),
            {"available", "timezone", "forecast", "attribution"},
        )
        self.assertIsInstance(response.data["forecast"], list)
        for day in response.data["forecast"]:
            self.assertEqual(
                set(day.keys()),
                set(EXPECTED_FORECAST_DAY_FIELDS),
            )
        self.assertEqual(
            set(response.data["attribution"].keys()),
            {"text", "url"},
        )
        content = response.content.decode("utf-8")
        for marker in (
            "provider-secret-marker",
            "extra-secret-marker",
            "secret-unit-marker",
            "generationtime_ms",
            "daily_units",
            "api.open-meteo.com",
        ):
            self.assertNotIn(marker, content)

        unavailable_response, _ = self.get_weather_without_http(
            self.client_for(self.student),
            self.indoor_published,
        )
        self.assertEqual(
            set(unavailable_response.data.keys()),
            {"available", "reason"},
        )

    def test_api_forecast_response_contains_at_most_seven_calendar_dates(self):
        event = self.create_event(
            self.organizer,
            "Long Running Weather Event",
            start_date=FIXED_NOW - timedelta(days=1),
            end_date=FIXED_NOW + timedelta(days=10),
        )
        payload = make_provider_payload(
            forecast_dates(date(2026, 12, 25), days=17),
            timezone_name="Europe/Berlin",
        )

        response, urlopen = self.get_weather(
            self.client_for(self.student),
            event,
            payload=payload,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["available"])
        selected_dates = [
            day["date"] for day in response.data["forecast"]
        ]
        self.assertEqual(
            selected_dates,
            [
                "2026-12-26",
                "2026-12-27",
                "2026-12-28",
                "2026-12-29",
                "2026-12-30",
                "2026-12-31",
                "2027-01-01",
            ],
        )
        self.assertEqual(len(selected_dates), 7)
        self.assertNotIn("2027-01-02", selected_dates)
        self.assertEqual(urlopen.call_count, 1)

    def test_attribution_metadata_is_present_for_available_forecasts(self):
        response, _ = self.get_weather(
            self.client_for(self.student),
            self.published_outdoor,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["attribution"],
            {
                "text": "Weather data by Open-Meteo.com",
                "url": "https://open-meteo.com/",
            },
        )
        content = response.content.decode("utf-8")
        self.assertIn("Weather data by Open-Meteo.com", content)
        self.assertIn("https://open-meteo.com/", content)

    def test_response_does_not_leak_internal_or_sensitive_data(self):
        event = self.create_event(
            self.organizer,
            "Sensitive Weather Title",
        )
        event_title = event.title
        response, _ = self.get_weather(
            self.client_for(self.student),
            event,
        )

        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertIn("Weather data by Open-Meteo.com", content)
        for marker in (
            event_title,
            self.organizer.email,
            self.student.email,
        ):
            self.assertNotIn(marker, content)
        for forbidden in (
            "Traceback",
            "weather_services",
            "api.open-meteo.com",
            "event_id",
            "organizer",
        ):
            self.assertNotIn(forbidden, content)


class WeatherIsolationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.organizer = User.objects.create_user(
            email="weather-isolation-organizer@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        self.student = User.objects.create_user(
            email="weather-isolation-student@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
        )
        self.now = timezone.now()
        self.event = Event.objects.create(
            organizer=self.organizer,
            title="Isolation Weather Event",
            location="Outdoor Field",
            start_date=self.now + timedelta(days=1),
            end_date=self.now + timedelta(days=1, hours=2),
            is_outdoor=True,
            latitude=Decimal("36.753800"),
            longitude=Decimal("3.058800"),
            status=Event.Status.PUBLISHED,
        )

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def weather_payload_for_event(self):
        event_date = self.event.start_date.astimezone(
            ZoneInfo("UTC")
        ).date()
        return make_provider_payload(
            forecast_dates(event_date, days=3),
            timezone_name="UTC",
        )

    def reservation_and_ticket_snapshot(self):
        reservations = list(
            Reservation.objects.order_by("pk").values()
        )
        tickets = list(Ticket.objects.order_by("pk").values())
        return reservations, tickets

    def test_event_list_and_detail_do_not_call_weather_provider(self):
        client = self.client_for(self.student)
        with patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("Unexpected weather request"),
        ) as urlopen:
            list_response = client.get(reverse("event-list"))
            detail_response = client.get(
                reverse("event-detail", kwargs={"pk": self.event.pk})
            )

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(detail_response.data["id"], self.event.pk)
        self.assertEqual(urlopen.call_count, 0)

    def test_weather_failure_does_not_break_event_endpoints(self):
        client = self.client_for(self.student)
        weather_url = reverse(
            "event-weather",
            kwargs={"pk": self.event.pk},
        )
        with (
            patch(
                "events.weather_services.timezone.now",
                return_value=self.now,
            ),
            patch(
                "urllib.request.urlopen",
                side_effect=HTTPError(
                    OPEN_METEO_FORECAST_URL,
                    503,
                    "provider-failure-marker",
                    hdrs=None,
                    fp=None,
                ),
            ),
        ):
            weather_response = client.get(weather_url)

        self.assertEqual(weather_response.status_code, 200)
        self.assertEqual(
            weather_response.data,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )

        list_response = client.get(reverse("event-list"))
        detail_response = client.get(
            reverse("event-detail", kwargs={"pk": self.event.pk})
        )
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(detail_response.data["title"], self.event.title)
        self.assertEqual(detail_response.data["id"], self.event.pk)

    def test_weather_requests_do_not_change_reservations_or_tickets(self):
        category = TicketCategory.objects.create(
            event=self.event,
            category_type=TicketCategory.CategoryType.STANDARD,
            total_quota=5,
        )
        reservation = create_reservation(
            self.student,
            self.event.pk,
            category.pk,
        )
        ticket = Ticket.objects.get(reservation=reservation)
        before_reservations, before_tickets = (
            self.reservation_and_ticket_snapshot()
        )
        self.assertEqual(len(before_reservations), 1)
        self.assertEqual(len(before_tickets), 1)

        client = self.client_for(self.student)
        weather_url = reverse(
            "event-weather",
            kwargs={"pk": self.event.pk},
        )
        payload = self.weather_payload_for_event()
        with (
            patch(
                "events.weather_services.timezone.now",
                return_value=self.now,
            ),
            patch(
                "urllib.request.urlopen",
                return_value=FakeOpenMeteoResponse(payload),
            ) as urlopen,
        ):
            success_response = client.get(weather_url)
        self.assertEqual(success_response.status_code, 200)
        self.assertTrue(success_response.data["available"])
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(
            self.reservation_and_ticket_snapshot(),
            (before_reservations, before_tickets),
        )

        cache.clear()
        with (
            patch(
                "events.weather_services.timezone.now",
                return_value=self.now,
            ),
            patch(
                "urllib.request.urlopen",
                side_effect=TimeoutError("provider-timeout-marker"),
            ) as urlopen,
        ):
            failure_response = client.get(weather_url)
        self.assertEqual(failure_response.status_code, 200)
        self.assertEqual(
            failure_response.data,
            {"available": False, "reason": "WEATHER_UNAVAILABLE"},
        )
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(
            self.reservation_and_ticket_snapshot(),
            (before_reservations, before_tickets),
        )

        reservation.refresh_from_db()
        ticket.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertEqual(ticket.status, Ticket.Status.VALID)
        self.assertIsNone(ticket.used_at)
