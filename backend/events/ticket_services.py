"""Secure ticket issuance and HMAC-SHA256 QR payload helpers.

Ticket issuance locks only the Reservation row. When called from
``create_reservation`` it runs after the existing Event and TicketCategory
locks, preserving the Event -> TicketCategory -> Reservation lock order.

Ticket scanning acquires row locks in the mandatory order:
    Event -> TicketCategory -> Reservation -> Ticket
"""

import hashlib
import hmac
import uuid

from django.conf import settings
from django.core.exceptions import (
    ImproperlyConfigured,
    ValidationError as DjangoValidationError,
)
from django.db import IntegrityError, transaction
from django.utils import timezone

from users.models import User

from .models import Event, Reservation, Ticket, TicketCategory


_PAYLOAD_SEPARATOR = "."
_SIGNATURE_PATTERN = frozenset("0123456789abcdef")


class TicketIssuanceError(Exception):
    """Raised when a ticket cannot be issued for a reservation."""


class TicketScanPermissionError(Exception):
    """Raised when an actor is not allowed to scan tickets."""


class TicketScanResult:
    """Domain results returned by the ticket scanning service."""

    ACCEPTED = "ACCEPTED"
    ALREADY_USED = "ALREADY_USED"
    INVALID = "INVALID"
    CANCELLED = "CANCELLED"


def _get_signing_secret():
    secret = getattr(settings, "TICKET_SIGNING_SECRET", "")
    if not isinstance(secret, str) or not secret.strip():
        raise ImproperlyConfigured("TICKET_SIGNING_SECRET must be configured.")
    return secret.encode("utf-8")


def _require_active_organizer(organizer):
    if (
        organizer is None
        or not getattr(organizer, "is_authenticated", False)
        or not getattr(organizer, "is_active", False)
        or getattr(organizer, "role", None) != User.Role.ORGANIZER
        or getattr(organizer, "pk", None) is None
    ):
        raise TicketScanPermissionError(
            "An authenticated, active ORGANIZER user is required."
        )


def _canonical_public_id(value):
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        return None
    if str(parsed) != value:
        return None
    return value


def _sign_public_id(public_id, secret):
    return hmac.new(
        secret,
        public_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def generate_ticket_qr_payload(ticket):
    """Return the signed QR payload for a Ticket public UUID."""
    if not isinstance(ticket, Ticket):
        raise TypeError("A Ticket instance is required.")
    public_id = _canonical_public_id(getattr(ticket, "public_id", None))
    if public_id is None:
        raise ValueError("Ticket public_id must be a valid UUID.")

    secret = _get_signing_secret()
    signature = _sign_public_id(public_id, secret)
    return f"{public_id}{_PAYLOAD_SEPARATOR}{signature}"


def get_presentable_ticket_qr_payload(ticket, reservation):
    """Return a signed QR payload only while it may still be presented.

    Used tickets remain retrievable for display, but cancelled tickets,
    cancelled reservations, and cancelled events never expose a payload.
    """
    if ticket.status not in (Ticket.Status.VALID, Ticket.Status.USED):
        return None
    if reservation.status != Reservation.Status.CONFIRMED:
        return None
    if reservation.event.status == Event.Status.CANCELLED:
        return None
    return generate_ticket_qr_payload(ticket)


def verify_ticket_qr_payload(payload):
    """Verify payload structure, UUID, and HMAC-SHA256 signature safely."""
    secret = _get_signing_secret()
    if not isinstance(payload, str):
        return False

    parts = payload.split(_PAYLOAD_SEPARATOR)
    if len(parts) != 2:
        return False

    public_id, provided_signature = parts
    if _canonical_public_id(public_id) is None:
        return False
    if (
        len(provided_signature) != 64
        or not set(provided_signature).issubset(_SIGNATURE_PATTERN)
    ):
        return False

    expected_signature = _sign_public_id(public_id, secret)
    return hmac.compare_digest(expected_signature, provided_signature)


def issue_ticket(reservation):
    """Issue or return the single ticket for a confirmed reservation."""
    if not isinstance(reservation, Reservation) or reservation.pk is None:
        raise TicketIssuanceError("Only a saved reservation can receive a ticket.")

    _get_signing_secret()

    with transaction.atomic():
        try:
            locked_reservation = Reservation.objects.select_for_update().get(
                pk=reservation.pk
            )
        except Reservation.DoesNotExist as exc:
            raise TicketIssuanceError("Reservation not found.") from exc

        if locked_reservation.status != Reservation.Status.CONFIRMED:
            raise TicketIssuanceError(
                "Tickets can only be issued for CONFIRMED reservations."
            )

        existing = Ticket.objects.filter(
            reservation=locked_reservation
        ).first()
        if existing is not None:
            return existing

        ticket = Ticket(reservation=locked_reservation)
        try:
            ticket.full_clean()
        except DjangoValidationError as exc:
            raise TicketIssuanceError("; ".join(exc.messages)) from exc

        try:
            with transaction.atomic():
                ticket.save()
        except IntegrityError:
            existing = Ticket.objects.filter(
                reservation=locked_reservation
            ).first()
            if existing is not None:
                return existing
            raise

        return ticket


def scan_ticket(organizer, payload):
    """Validate a scanned QR payload and consume an eligible ticket."""
    _require_active_organizer(organizer)

    if not verify_ticket_qr_payload(payload):
        return TicketScanResult.INVALID

    public_id = uuid.UUID(payload.split(_PAYLOAD_SEPARATOR, 1)[0])

    with transaction.atomic():
        try:
            ticket_ref = Ticket.objects.values(
                "reservation_id",
                "reservation__event_id",
                "reservation__category_id",
            ).get(public_id=public_id)
        except Ticket.DoesNotExist:
            return TicketScanResult.INVALID

        try:
            event = Event.objects.select_for_update().get(
                pk=ticket_ref["reservation__event_id"]
            )
            category = TicketCategory.objects.select_for_update().get(
                pk=ticket_ref["reservation__category_id"]
            )
            reservation = Reservation.objects.select_for_update().get(
                pk=ticket_ref["reservation_id"]
            )
            ticket = Ticket.objects.select_for_update().get(public_id=public_id)
        except (
            Event.DoesNotExist,
            TicketCategory.DoesNotExist,
            Reservation.DoesNotExist,
            Ticket.DoesNotExist,
        ):
            return TicketScanResult.INVALID

        if (
            ticket.reservation_id != reservation.pk
            or reservation.event_id != event.pk
            or reservation.category_id != category.pk
            or category.event_id != event.pk
            or event.organizer_id != organizer.pk
        ):
            return TicketScanResult.INVALID

        if (
            ticket.status == Ticket.Status.CANCELLED
            or reservation.status == Reservation.Status.CANCELLED
            or event.status == Event.Status.CANCELLED
        ):
            return TicketScanResult.CANCELLED

        if ticket.status == Ticket.Status.USED:
            return TicketScanResult.ALREADY_USED

        if (
            ticket.status == Ticket.Status.VALID
            and reservation.status == Reservation.Status.CONFIRMED
            and event.status != Event.Status.CANCELLED
        ):
            ticket.status = Ticket.Status.USED
            ticket.used_at = timezone.now()
            ticket.full_clean()
            ticket.save(update_fields=["status", "used_at", "updated_at"])
            return TicketScanResult.ACCEPTED

        return TicketScanResult.INVALID
