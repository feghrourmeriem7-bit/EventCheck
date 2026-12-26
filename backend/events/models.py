import uuid

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction


class EventQuerySet(models.QuerySet):
    def delete(self):
        # Reservation.category uses PROTECT, which otherwise blocks event
        # deletion even though Reservation.event uses CASCADE.
        using = self.db
        with transaction.atomic(using=using):
            event_ids = list(self.values_list("pk", flat=True))
            if event_ids:
                Reservation.objects.using(using).filter(
                    event_id__in=event_ids
                ).delete()
            return super().delete()


class Event(models.Model):
    """An EventCheck event created and managed by an ORGANIZER user."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PUBLISHED = "PUBLISHED", "Published"
        CANCELLED = "CANCELLED", "Cancelled"
        COMPLETED = "COMPLETED", "Completed"

    organizer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="events",
    )
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    location = models.CharField(max_length=255)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, blank=True)
    latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
    )
    longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
    )
    image_url = models.URLField(max_length=500, blank=True)
    start_date = models.DateTimeField()
    end_date = models.DateTimeField()
    registration_deadline = models.DateTimeField(null=True, blank=True)
    is_outdoor = models.BooleanField(default=False)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = EventQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(fields=["organizer"]),
            models.Index(fields=["status"]),
            models.Index(fields=["start_date"]),
        ]

    def clean(self):
        super().clean()
        errors = {}

        if self.organizer_id:
            try:
                organizer = self.organizer
            except ObjectDoesNotExist:
                errors["organizer"] = "Selected organizer does not exist."
            else:
                if organizer.role != organizer.Role.ORGANIZER:
                    errors["organizer"] = "Organizer must have the ORGANIZER role."

        if (
            self.start_date is not None
            and self.end_date is not None
            and self.end_date <= self.start_date
        ):
            errors["end_date"] = "End date must be later than start date."

        if (
            self.registration_deadline is not None
            and self.start_date is not None
            and self.registration_deadline > self.start_date
        ):
            errors["registration_deadline"] = (
                "Registration deadline must not be later than start date."
            )

        if errors:
            raise ValidationError(errors)

    def delete(self, using=None, keep_parents=False):
        # Delete event reservations first so TicketCategory PROTECT does not
        # block the event CASCADE while direct category deletion stays safe.
        using = using or self._state.db
        with transaction.atomic(using=using):
            if self.pk is not None:
                Reservation.objects.using(using).filter(
                    event_id=self.pk
                ).delete()
            return super().delete(using=using, keep_parents=keep_parents)

    def __str__(self):
        return self.title


class TicketCategory(models.Model):
    """A free ticket category and total quota for an Event."""

    class CategoryType(models.TextChoices):
        STANDARD = "STANDARD", "Standard"
        STUDENT = "STUDENT", "Student"
        STAFF = "STAFF", "Staff"

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="ticket_categories",
    )
    category_type = models.CharField(
        max_length=20,
        choices=CategoryType.choices,
    )
    total_quota = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["event", "category_type"]
        constraints = [
            models.UniqueConstraint(
                fields=["event", "category_type"],
                name="uniq_ticketcat_event_type",
            ),
            models.CheckConstraint(
                condition=models.Q(total_quota__gte=1),
                name="ticketcat_quota_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    category_type__in=["STANDARD", "STUDENT", "STAFF"],
                ),
                name="ticketcat_category_valid",
            ),
        ]

    def __str__(self):
        return f"{self.event} - {self.category_type}"


class Reservation(models.Model):
    """A student's free reservation for an event ticket category."""

    class Status(models.TextChoices):
        CONFIRMED = "CONFIRMED", "Confirmed"
        CANCELLED = "CANCELLED", "Cancelled"

    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="reservations",
    )
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="reservations",
    )
    category = models.ForeignKey(
        TicketCategory,
        on_delete=models.PROTECT,
        related_name="reservations",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.CONFIRMED,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        # Event/category consistency is validated in clean() because
        # Django CheckConstraints cannot reference columns on related
        # tables. Future reservation services must call full_clean()
        # inside an atomic transaction with appropriate row locking.
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["CONFIRMED", "CANCELLED"],
                ),
                name="reservation_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="CONFIRMED",
                        cancelled_at__isnull=True,
                    )
                    | models.Q(
                        status="CANCELLED",
                        cancelled_at__isnull=False,
                    )
                ),
                name="reservation_cancelled_at_consistent",
            ),
            models.UniqueConstraint(
                fields=["student", "event"],
                condition=models.Q(status="CONFIRMED"),
                name="uniq_active_reservation_student_event",
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}

        if self.student_id:
            try:
                student = self.student
            except ObjectDoesNotExist:
                errors["student"] = "Selected student does not exist."
            else:
                if student.role != student.Role.STUDENT:
                    errors["student"] = "Student must have the STUDENT role."

        if self.event_id:
            try:
                self.event
            except ObjectDoesNotExist:
                errors["event"] = "Selected event does not exist."

        category = None
        if self.category_id:
            try:
                category = self.category
            except ObjectDoesNotExist:
                errors["category"] = "Selected category does not exist."

        if (
            category is not None
            and self.event_id is not None
            and category.event_id != self.event_id
        ):
            errors["category"] = (
                "Selected category must belong to the selected event."
            )

        if self.status == self.Status.CONFIRMED:
            if self.cancelled_at is not None:
                errors["cancelled_at"] = (
                    "Confirmed reservations must not have a cancellation "
                    "timestamp."
                )
        elif self.status == self.Status.CANCELLED:
            if self.cancelled_at is None:
                errors["cancelled_at"] = (
                    "Cancelled reservations must have a cancellation timestamp."
                )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.student} - {self.event} ({self.status})"


class Ticket(models.Model):
    """A single free ticket issued for a confirmed reservation."""

    class Status(models.TextChoices):
        VALID = "VALID", "Valid"
        USED = "USED", "Used"
        CANCELLED = "CANCELLED", "Cancelled"

    reservation = models.OneToOneField(
        Reservation,
        on_delete=models.CASCADE,
        related_name="ticket",
    )
    public_id = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.VALID,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    used_at = models.DateTimeField(null=True, blank=True, default=None)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["VALID", "USED", "CANCELLED"],
                ),
                name="ticket_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status="USED", used_at__isnull=False)
                    | models.Q(
                        status__in=["VALID", "CANCELLED"],
                        used_at__isnull=True,
                    )
                ),
                name="ticket_used_at_consistent",
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}

        if self.status == self.Status.USED:
            if self.used_at is None:
                errors["used_at"] = "Used tickets must have a used timestamp."
        elif self.status == self.Status.VALID:
            if self.used_at is not None:
                errors["used_at"] = (
                    "Valid tickets must not have a used timestamp."
                )
        elif self.status == self.Status.CANCELLED:
            if self.used_at is not None:
                errors["used_at"] = (
                    "Cancelled tickets must not have a used timestamp."
                )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.public_id} ({self.status})"
