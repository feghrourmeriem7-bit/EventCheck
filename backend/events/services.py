"""Business logic for student event reservations.

Lock order for reservation mutations:
    1. Event row (``select_for_update``)
    2. TicketCategory row (``select_for_update``)
    3. Reservation row (``select_for_update``, cancellation only)

Creation locks the Event before the TicketCategory, counts confirmed
reservations while holding the category lock, saves the Reservation, and
issues its Ticket in the same transaction. Cancellation locks the same
Event and TicketCategory rows before updating its Reservation. This matches
the event/category lifecycle lock order and serializes quota checks and
cancellations for the same event/category.
"""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from users.models import User

from .models import Event, Reservation, Ticket, TicketCategory
from .ticket_services import issue_ticket


_ACTIVE_RESERVATION_CONSTRAINT = "uniq_active_reservation_student_event"


class ReservationServiceError(Exception):
    """Base exception for expected reservation business-rule failures."""


class ReservationPermissionError(ReservationServiceError):
    """Raised when the acting user is not allowed to reserve or cancel."""


class ReservationNotFoundError(ReservationServiceError):
    """Raised when the referenced event, category, or reservation is missing."""


class TicketNotFoundError(ReservationNotFoundError):
    """Raised when a reservation has no associated ticket."""


class ReservationValidationError(ReservationServiceError):
    """Raised when a reservation violates a business or model rule."""


class ReservationConflictError(ReservationServiceError):
    """Raised when a reservation conflicts with quota or existing state."""


def _require_active_student(student):
    if (
        student is None
        or not getattr(student, "is_authenticated", False)
        or not getattr(student, "is_active", False)
        or getattr(student, "role", None) != User.Role.STUDENT
        or getattr(student, "pk", None) is None
    ):
        raise ReservationPermissionError(
            "An authenticated, active STUDENT user is required."
        )


def _lock_event(event_id):
    try:
        return Event.objects.select_for_update().get(pk=event_id)
    except Event.DoesNotExist as exc:
        raise ReservationNotFoundError("Event not found.") from exc


def _lock_category(category_id):
    try:
        return TicketCategory.objects.select_for_update().get(pk=category_id)
    except TicketCategory.DoesNotExist as exc:
        raise ReservationNotFoundError("Ticket category not found.") from exc


def _ensure_event_is_open(event, now):
    if event.status != Event.Status.PUBLISHED:
        raise ReservationValidationError(
            "Reservations are only allowed for PUBLISHED events."
        )

    if event.registration_deadline is not None:
        if now > event.registration_deadline:
            raise ReservationValidationError(
                "The registration deadline has passed."
            )
    elif now > event.start_date:
        raise ReservationValidationError(
            "Registration is closed because the event has already started."
        )


def _validate_reservation(reservation):
    try:
        reservation.full_clean()
    except DjangoValidationError as exc:
        message = "; ".join(exc.messages)
        if _ACTIVE_RESERVATION_CONSTRAINT in message:
            raise ReservationConflictError(
                "The student already has an active reservation for this event."
            ) from exc
        raise ReservationValidationError(message) from exc


def _is_active_reservation_conflict(exc):
    messages = [str(exc)]
    cause = exc.__cause__
    if cause is not None:
        messages.append(str(cause))
        diag = getattr(cause, "diag", None)
        if (
            getattr(diag, "constraint_name", None)
            == _ACTIVE_RESERVATION_CONSTRAINT
        ):
            return True

    combined = " ".join(messages).lower()
    if _ACTIVE_RESERVATION_CONSTRAINT.lower() in combined:
        return True

    # SQLite reports the indexed columns rather than the constraint name.
    return (
        "unique constraint failed" in combined
        and "events_reservation.student_id" in combined
        and "events_reservation.event_id" in combined
    )


def _confirmed_reservation_count(category):
    return Reservation.objects.filter(
        category=category,
        status=Reservation.Status.CONFIRMED,
    ).count()


def get_reservation_ticket(student, reservation_id):
    """Return a reservation and its ticket for the owning student."""
    _require_active_student(student)

    try:
        reservation = Reservation.objects.select_related("event").get(
            pk=reservation_id,
            student=student,
        )
    except Reservation.DoesNotExist as exc:
        raise ReservationNotFoundError("Reservation not found.") from exc

    ticket = Ticket.objects.filter(reservation=reservation).first()
    if ticket is None:
        raise TicketNotFoundError("Ticket not found.")
    return reservation, ticket


def create_reservation(student, event_id, category_id):
    """Create a confirmed reservation for an eligible student."""
    _require_active_student(student)

    with transaction.atomic():
        event = _lock_event(event_id)
        now = timezone.now()
        _ensure_event_is_open(event, now)

        category = _lock_category(category_id)
        if category.event_id != event.pk:
            raise ReservationValidationError(
                "Selected category must belong to the selected event."
            )

        if Reservation.objects.filter(
            student=student,
            event=event,
            status=Reservation.Status.CONFIRMED,
        ).exists():
            raise ReservationConflictError(
                "The student already has an active reservation for this event."
            )

        if _confirmed_reservation_count(category) >= category.total_quota:
            raise ReservationConflictError(
                "This ticket category has no remaining quota."
            )

        reservation = Reservation(
            student=student,
            event=event,
            category=category,
            status=Reservation.Status.CONFIRMED,
            cancelled_at=None,
        )
        _validate_reservation(reservation)

        try:
            with transaction.atomic():
                reservation.save()
        except IntegrityError as exc:
            if _is_active_reservation_conflict(exc):
                raise ReservationConflictError(
                    "The student already has an active reservation for this "
                    "event."
                ) from exc
            raise

        issue_ticket(reservation)

        return reservation


def cancel_reservation(student, reservation_id):
    """Cancel a confirmed reservation owned by the given student."""
    _require_active_student(student)

    with transaction.atomic():
        try:
            reservation_ref = Reservation.objects.only(
                "event_id",
                "category_id",
            ).get(pk=reservation_id)
        except Reservation.DoesNotExist as exc:
            raise ReservationNotFoundError("Reservation not found.") from exc

        event = _lock_event(reservation_ref.event_id)
        category = _lock_category(reservation_ref.category_id)

        try:
            reservation = Reservation.objects.select_for_update().get(
                pk=reservation_id
            )
        except Reservation.DoesNotExist as exc:
            raise ReservationNotFoundError("Reservation not found.") from exc

        if (
            reservation.event_id != event.pk
            or reservation.category_id != category.pk
        ):
            raise ReservationConflictError(
                "Reservation changed while it was being cancelled."
            )

        if reservation.student_id != student.pk:
            raise ReservationPermissionError(
                "You can only cancel your own reservations."
            )

        if reservation.status != Reservation.Status.CONFIRMED:
            raise ReservationConflictError(
                "Only CONFIRMED reservations can be cancelled."
            )

        reservation.status = Reservation.Status.CANCELLED
        reservation.cancelled_at = timezone.now()
        _validate_reservation(reservation)
        reservation.save()
        return reservation
