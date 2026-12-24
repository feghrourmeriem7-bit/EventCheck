from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.deletion import ProtectedError
from django.test import TestCase
from django.utils import timezone

from users.models import User

from .admin import EventAdmin
from .models import Event
from .serializers import (
    EventCreateSerializer,
    EventSerializer,
    EventUpdateSerializer,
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
