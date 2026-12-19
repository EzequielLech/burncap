"""Deterministic two-phase spending envelope for autonomous AI agents (stdlib only).

Prevents premature budget commitment when an upstream payment enrichment or
network call fails after authorization checks. Callers follow:

    reservation = envelope.reserve(amount="0.50", payee="0x...")
    try:
        # Enrich payload, sign, and submit upstream
        envelope.commit(reservation.reservation_id)
    except Exception:
        envelope.rollback(reservation.reservation_id, reason="upstream_failed")
        raise

Or use the context manager helper:

    with envelope.guard(amount="0.50", payee="0x...") as reservation:
        submit_payment(reservation)
        envelope.commit(reservation.reservation_id)
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

ReservationStatus = Literal["reserved", "committed", "rolled_back"]

_EVM_ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")


class EnvelopeError(ValueError):
    """Base error raised for spending envelope violations and invalid transitions."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class EnvelopeViolationError(EnvelopeError):
    """Raised when a requested reservation violates an envelope invariant."""


class EnvelopeStateError(EnvelopeError):
    """Raised when a reservation transition is invalid or unknown."""


def _to_decimal(value: Decimal | int | str, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise EnvelopeViolationError("invalid_amount", f"{field_name} cannot be a boolean")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, str)):
        raw = str(value).strip()
        if not raw:
            raise EnvelopeViolationError("invalid_amount", f"{field_name} cannot be empty")
        try:
            dec = Decimal(raw)
        except InvalidOperation as exc:
            raise EnvelopeViolationError("invalid_amount", f"{field_name} is not a valid decimal: {value!r}") from exc
    else:
        raise EnvelopeViolationError(
            "invalid_amount",
            f"{field_name} must be Decimal, int, or str (got {type(value).__name__})",
        )
    if not dec.is_finite():
        raise EnvelopeViolationError("invalid_amount", f"{field_name} must be finite")
    return dec


def _normalize_payee(payee: str) -> str:
    if not isinstance(payee, str):
        raise EnvelopeViolationError("payee_not_allowed", "payee must be a string")
    cleaned = payee.strip()
    if not cleaned:
        raise EnvelopeViolationError("payee_not_allowed", "payee cannot be empty")
    if _EVM_ADDRESS_RE.match(cleaned):
        return cleaned.lower()
    return cleaned


def _payload_hash(amount: Decimal, payee: str, memo: str) -> str:
    canonical = json.dumps(
        {"amount": format(amount.normalize(), "f"), "payee": payee, "memo": memo},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class Reservation:
    """Immutable view of a two-phase budget reservation."""

    reservation_id: str
    amount: Decimal
    payee: str
    status: ReservationStatus
    created_at: float
    idempotency_key: str | None = None
    payload_hash: str = ""
    memo: str = ""
    rollback_reason: str = ""


class SpendingEnvelope:
    """Thread-safe deterministic spending envelope with two-phase reservations.

    Fields align with agent payment safety envelopes:
    - ``c_tx``: maximum allowed amount per single payment.
    - ``c_cum``: cumulative budget cap across committed + active reserved amounts.
    - ``allowed_payees``: optional allowlist of permitted destinations.
    - ``valid_from`` / ``valid_until``: optional Unix timestamp window (inclusive).
    - ``theta``: optional human-approval threshold (amounts > theta require
      ``human_approved=True``).
    """

    def __init__(
        self,
        *,
        c_tx: Decimal | int | str,
        c_cum: Decimal | int | str,
        allowed_payees: Iterable[str] | None = None,
        valid_from: float | None = None,
        valid_until: float | None = None,
        theta: Decimal | int | str | None = None,
    ) -> None:
        self._c_tx = _to_decimal(c_tx, "c_tx")
        self._c_cum = _to_decimal(c_cum, "c_cum")
        if self._c_tx <= 0:
            raise EnvelopeViolationError("invalid_amount", "c_tx must be > 0")
        if self._c_cum <= 0:
            raise EnvelopeViolationError("invalid_amount", "c_cum must be > 0")
        if self._c_tx > self._c_cum:
            raise EnvelopeViolationError("invalid_amount", "c_tx cannot exceed c_cum")

        self._allowed_payees: frozenset[str] | None = None
        if allowed_payees is not None:
            normalized = frozenset(_normalize_payee(p) for p in allowed_payees)
            self._allowed_payees = normalized

        if valid_from is not None and valid_until is not None and valid_from > valid_until:
            raise EnvelopeViolationError("invalid_window", "valid_from cannot be after valid_until")
        self._valid_from = valid_from
        self._valid_until = valid_until

        self._theta: Decimal | None = None
        if theta is not None:
            t_dec = _to_decimal(theta, "theta")
            if t_dec < 0:
                raise EnvelopeViolationError("invalid_amount", "theta must be >= 0")
            self._theta = t_dec

        self._lock = threading.RLock()
        self._committed = Decimal("0")
        self._reserved = Decimal("0")
        self._reservations: dict[str, Reservation] = {}
        self._by_idempotency_key: dict[str, str] = {}
        self._violations_count = 0

    def reserve(
        self,
        amount: Decimal | int | str,
        payee: str,
        *,
        idempotency_key: str | None = None,
        memo: str = "",
        now: float | None = None,
        human_approved: bool = False,
    ) -> Reservation:
        """Atomically validate invariants and hold funds in ``reserved`` state."""
        ts = time.time() if now is None else now
        with self._lock:
            dec_amount = self._validate_positive(amount)
            norm_payee = self._validate_payee(payee)
            self._validate_window(ts)
            phash = _payload_hash(dec_amount, norm_payee, memo)

            if idempotency_key is not None:
                key = idempotency_key.strip()
                if not key:
                    self._violations_count += 1
                    raise EnvelopeViolationError("invalid_idempotency_key", "idempotency_key cannot be empty")
                existing_id = self._by_idempotency_key.get(key)
                if existing_id is not None:
                    existing = self._reservations[existing_id]
                    if existing.payload_hash != phash:
                        self._violations_count += 1
                        raise EnvelopeViolationError(
                            "idempotency_conflict",
                            f"idempotency_key {key!r} was already used with a different payload",
                        )
                    return existing
            else:
                key = None

            if dec_amount > self._c_tx:
                self._violations_count += 1
                raise EnvelopeViolationError(
                    "tx_cap_exceeded",
                    f"amount {dec_amount} exceeds per-transaction cap c_tx {self._c_tx}",
                )

            if self._theta is not None and dec_amount > self._theta and not human_approved:
                self._violations_count += 1
                raise EnvelopeViolationError(
                    "approval_required",
                    f"amount {dec_amount} exceeds human approval threshold theta {self._theta}",
                )

            projected = self._committed + self._reserved + dec_amount
            if projected > self._c_cum:
                self._violations_count += 1
                raise EnvelopeViolationError(
                    "cumulative_cap_exceeded",
                    f"projected spend {projected} exceeds cumulative cap c_cum {self._c_cum}",
                )

            rid = uuid.uuid4().hex
            rec = Reservation(
                reservation_id=rid,
                amount=dec_amount,
                payee=norm_payee,
                status="reserved",
                created_at=ts,
                idempotency_key=key,
                payload_hash=phash,
                memo=memo,
            )
            self._reserved += dec_amount
            self._reservations[rid] = rec
            if key is not None:
                self._by_idempotency_key[key] = rid
            return rec

    def commit(self, reservation_id: str) -> Reservation:
        """Finalize a reservation as ``committed`` (idempotent if already committed)."""
        with self._lock:
            rec = self._reservations.get(reservation_id)
            if rec is None:
                raise EnvelopeStateError("unknown_reservation", f"unknown reservation_id: {reservation_id!r}")
            if rec.status == "committed":
                return rec
            if rec.status == "rolled_back":
                raise EnvelopeStateError(
                    "invalid_transition",
                    f"cannot commit rolled-back reservation {reservation_id!r}",
                )
            updated = Reservation(
                reservation_id=rec.reservation_id,
                amount=rec.amount,
                payee=rec.payee,
                status="committed",
                created_at=rec.created_at,
                idempotency_key=rec.idempotency_key,
                payload_hash=rec.payload_hash,
                memo=rec.memo,
            )
            self._reserved -= rec.amount
            self._committed += rec.amount
            self._reservations[reservation_id] = updated
            return updated

    def rollback(self, reservation_id: str, *, reason: str = "") -> Reservation:
        """Release a ``reserved`` hold back to available budget (idempotent if already rolled back)."""
        with self._lock:
            rec = self._reservations.get(reservation_id)
            if rec is None:
                raise EnvelopeStateError("unknown_reservation", f"unknown reservation_id: {reservation_id!r}")
            if rec.status == "rolled_back":
                return rec
            if rec.status == "committed":
                raise EnvelopeStateError(
                    "invalid_transition",
                    f"cannot rollback already committed reservation {reservation_id!r}",
                )
            updated = Reservation(
                reservation_id=rec.reservation_id,
                amount=rec.amount,
                payee=rec.payee,
                status="rolled_back",
                created_at=rec.created_at,
                idempotency_key=rec.idempotency_key,
                payload_hash=rec.payload_hash,
                memo=rec.memo,
                rollback_reason=reason,
            )
            self._reserved -= rec.amount
            self._reservations[reservation_id] = updated
            return updated

    @contextmanager
    def guard(
        self,
        amount: Decimal | int | str,
        payee: str,
        *,
        idempotency_key: str | None = None,
        memo: str = "",
        now: float | None = None,
        human_approved: bool = False,
    ) -> Iterator[Reservation]:
        """Reserve funds and auto-rollback if the body exits without committing."""
        rec = self.reserve(
            amount,
            payee,
            idempotency_key=idempotency_key,
            memo=memo,
            now=now,
            human_approved=human_approved,
        )
        try:
            yield rec
        except BaseException as exc:
            current = self.get(rec.reservation_id)
            if current is not None and current.status == "reserved":
                self.rollback(rec.reservation_id, reason=type(exc).__name__)
            raise
        else:
            current = self.get(rec.reservation_id)
            if current is not None and current.status == "reserved":
                self.rollback(rec.reservation_id, reason="exited_without_commit")

    def get(self, reservation_id: str) -> Reservation | None:
        with self._lock:
            return self._reservations.get(reservation_id)

    def snapshot(self) -> dict[str, str | int | None]:
        """Return exact decimal telemetry without exposing sensitive payloads."""
        with self._lock:
            available = self._c_cum - self._committed - self._reserved
            active = sum(1 for r in self._reservations.values() if r.status == "reserved")
            return {
                "c_tx": format(self._c_tx, "f"),
                "c_cum": format(self._c_cum, "f"),
                "committed": format(self._committed, "f"),
                "reserved": format(self._reserved, "f"),
                "available": format(available, "f"),
                "theta": format(self._theta, "f") if self._theta is not None else None,
                "active_reservations": active,
                "violations_count": self._violations_count,
            }

    def _validate_positive(self, amount: Decimal | int | str) -> Decimal:
        try:
            dec = _to_decimal(amount, "amount")
        except EnvelopeViolationError:
            self._violations_count += 1
            raise
        if dec <= 0:
            self._violations_count += 1
            raise EnvelopeViolationError("invalid_amount", f"amount must be > 0 (got {dec})")
        return dec

    def _validate_payee(self, payee: str) -> str:
        try:
            norm = _normalize_payee(payee)
        except EnvelopeViolationError:
            self._violations_count += 1
            raise
        if self._allowed_payees is not None and norm not in self._allowed_payees:
            self._violations_count += 1
            raise EnvelopeViolationError("payee_not_allowed", f"payee {norm!r} is not in allowed_payees")
        return norm

    def _validate_window(self, ts: float) -> None:
        if self._valid_from is not None and ts < self._valid_from:
            self._violations_count += 1
            raise EnvelopeViolationError("window_not_started", f"timestamp {ts} is before valid_from {self._valid_from}")
        if self._valid_until is not None and ts > self._valid_until:
            self._violations_count += 1
            raise EnvelopeViolationError("window_expired", f"timestamp {ts} is after valid_until {self._valid_until}")
