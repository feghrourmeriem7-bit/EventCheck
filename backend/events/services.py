"""Business logic for student event reservations and cancellation cascades.

Lock order for reservation and cancellation mutations:
    1. Event row (``select_for_update``)
    2. TicketCategory row(s) (``select_for_update``, ordered by pk)
    3. Reservation row(s) (``select_for_update``, ordered by category and pk)
    4. Ticket row(s) (``select_for_update``, ordered by reservation and pk)

Creation locks Event -> TicketCategory before counting quota, saving the
Reservation, and issuing its Ticket. Reservation cancellation locks Event ->
TicketCategory -> Reservation -> Ticket before updating the reservation and
invalidating a VALID ticket. Event cancellation locks Event first, then all
categories and confirmed reservations for the event in deterministic order,
and finally locks their tickets. Ticket scanning follows the same
Event -> TicketCategory -> Reservation -> Ticket order. Category updates lock
Event -> TicketCategory before counting confirmed reservations. This shared
ordering serializes quota, cancellation, event lifecycle, and scan operations
for the same event/category.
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


def confirmed_reservation_count(category):
    return Reservation.objects.filter(
        category=category,
        status=Reservation.Status.CONFIRMED,
    ).count()


def _cancel_valid_ticket(ticket):
    if ticket.status != Ticket.Status.VALID:
        return ticket
    ticket.status = Ticket.Status.CANCELLED
    ticket.used_at = None
    ticket.full_clean()
    ticket.save(update_fields=["status", "used_at", "updated_at"])
    return ticket


def cancel_event_reservations_and_tickets(event):
    """Cancel confirmed reservations and invalidate valid tickets for an event.

    The caller must hold the Event row lock inside the surrounding
    cancellation transaction. Categories, reservations, and tickets are
    locked in the shared Event -> TicketCategory -> Reservation -> Ticket
    order before any cascade updates occur.
    """
    list(
        TicketCategory.objects.select_for_update()
        .filter(event=event)
        .order_by("pk")
    )

    reservations = list(
        Reservation.objects.select_for_update()
        .filter(
            event=event,
            status=Reservation.Status.CONFIRMED,
        )
        .order_by("category_id", "pk")
    )
    if not reservations:
        return reservations

    tickets = list(
        Ticket.objects.select_for_update()
        .filter(
            reservation_id__in=[reservation.pk for reservation in reservations]
        )
        .order_by("reservation_id", "pk")
    )

    cancelled_at = timezone.now()
    for reservation in reservations:
        reservation.status = Reservation.Status.CANCELLED
        reservation.cancelled_at = cancelled_at
        _validate_reservation(reservation)
        reservation.save(
            update_fields=["status", "cancelled_at", "updated_at"]
        )

    for ticket in tickets:
        _cancel_valid_ticket(ticket)

    return reservations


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

        if confirmed_reservation_count(category) >= category.total_quota:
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

        ticket = (
            Ticket.objects.select_for_update()
            .filter(reservation=reservation)
            .first()
        )

        reservation.status = Reservation.Status.CANCELLED
        reservation.cancelled_at = timezone.now()
        _validate_reservation(reservation)
        reservation.save()
        if ticket is not None:
            _cancel_valid_ticket(ticket)
        return reservation
