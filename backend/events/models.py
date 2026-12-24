from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models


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

    def __str__(self):
        return self.title
