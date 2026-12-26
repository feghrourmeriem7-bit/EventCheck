"""Secure ticket issuance and HMAC-SHA256 QR payload helpers.

Ticket issuance locks only the Reservation row. When called from
``create_reservation`` it runs after the existing Event and TicketCategory
locks, preserving the Event -> TicketCategory -> Reservation lock order.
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

from .models import Reservation, Ticket


_PAYLOAD_SEPARATOR = "."
_SIGNATURE_PATTERN = frozenset("0123456789abcdef")


class TicketIssuanceError(Exception):
    """Raised when a ticket cannot be issued for a reservation."""


def _get_signing_secret():
    secret = getattr(settings, "TICKET_SIGNING_SECRET", "")
    if not isinstance(secret, str) or not secret.strip():
        raise ImproperlyConfigured("TICKET_SIGNING_SECRET must be configured.")
    return secret.encode("utf-8")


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
