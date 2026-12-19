"""Conformance tests for BurnCap's deterministic two-phase spending envelope."""

from __future__ import annotations

import concurrent.futures
from decimal import Decimal

import pytest

from burncap.envelope import (
    EnvelopeStateError,
    EnvelopeViolationError,
    SpendingEnvelope,
)

PAYEE_A = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"
PAYEE_B = "0x9999999999999999999999999999999999999999"


def test_reserve_commit_lifecycle_and_exact_decimal_accounting() -> None:
    env = SpendingEnvelope(c_tx="0.50", c_cum="1.00", allowed_payees=[PAYEE_A])
    r1 = env.reserve("0.10", PAYEE_A.lower())
    r2 = env.reserve("0.20", PAYEE_A.upper().replace("0X", "0x"))

    snap_mid = env.snapshot()
    assert snap_mid["reserved"] == "0.30"
    assert snap_mid["committed"] == "0"
    assert snap_mid["available"] == "0.70"
    assert snap_mid["active_reservations"] == 2

    c1 = env.commit(r1.reservation_id)
    assert c1.status == "committed"
    c2 = env.commit(r2.reservation_id)
    assert c2.status == "committed"

    snap_end = env.snapshot()
    assert snap_end["committed"] == "0.30"
    assert snap_end["reserved"] == "0.00"
    assert snap_end["available"] == "0.70"
    assert snap_end["active_reservations"] == 0


def test_tx_cap_exceeded_and_exact_boundary() -> None:
    env = SpendingEnvelope(c_tx="0.50", c_cum="2.00", allowed_payees=[PAYEE_A])
    r_ok = env.reserve("0.50", PAYEE_A)
    assert r_ok.amount == Decimal("0.50")

    with pytest.raises(EnvelopeViolationError) as exc:
        env.reserve("0.500001", PAYEE_A)
    assert exc.value.code == "tx_cap_exceeded"
    assert env.snapshot()["violations_count"] == 1


def test_cumulative_cap_counts_reserved_and_committed() -> None:
    env = SpendingEnvelope(c_tx="0.60", c_cum="1.00", allowed_payees=[PAYEE_A])
    r1 = env.reserve("0.60", PAYEE_A)
    env.commit(r1.reservation_id)
    env.reserve("0.30", PAYEE_A)

    with pytest.raises(EnvelopeViolationError) as exc:
        env.reserve("0.11", PAYEE_A)
    assert exc.value.code == "cumulative_cap_exceeded"
    assert env.snapshot()["available"] == "0.10"


def test_disallowed_payee_rejected_and_evm_case_normalized() -> None:
    env = SpendingEnvelope(c_tx="1.00", c_cum="2.00", allowed_payees=[PAYEE_A])
    with pytest.raises(EnvelopeViolationError) as exc:
        env.reserve("0.25", PAYEE_B)
    assert exc.value.code == "payee_not_allowed"

    # Mixed-case EVM address matching allowed payee succeeds
    rec = env.reserve("0.25", PAYEE_A.lower())
    assert rec.payee == PAYEE_A.lower()

    # Empty or whitespace-only payee is rejected
    with pytest.raises(EnvelopeViolationError) as exc2:
        env.reserve("0.10", "   ")
    assert exc2.value.code == "payee_not_allowed"


def test_time_window_enforcement() -> None:
    env = SpendingEnvelope(
        c_tx="1.00",
        c_cum="2.00",
        valid_from=1000.0,
        valid_until=2000.0,
    )
    with pytest.raises(EnvelopeViolationError) as before_exc:
        env.reserve("0.25", PAYEE_A, now=999.9)
    assert before_exc.value.code == "window_not_started"

    ok = env.reserve("0.25", PAYEE_A, now=1500.0)
    assert ok.status == "reserved"

    with pytest.raises(EnvelopeViolationError) as after_exc:
        env.reserve("0.25", PAYEE_A, now=2000.1)
    assert after_exc.value.code == "window_expired"


def test_human_approval_threshold_theta() -> None:
    env = SpendingEnvelope(c_tx="5.00", c_cum="10.00", theta="1.00")
    ok_at_threshold = env.reserve("1.00", PAYEE_A)
    assert ok_at_threshold.status == "reserved"

    with pytest.raises(EnvelopeViolationError) as exc:
        env.reserve("1.01", PAYEE_A)
    assert exc.value.code == "approval_required"

    approved = env.reserve("1.01", PAYEE_A, human_approved=True)
    assert approved.status == "reserved"


@pytest.mark.parametrize("bad_amount", ["0", "-0.10", "NaN", "Infinity", "", True, False, 0.25, "not-a-number"])
def test_invalid_amounts_rejected(bad_amount: object) -> None:
    env = SpendingEnvelope(c_tx="1.00", c_cum="5.00")
    with pytest.raises(EnvelopeViolationError) as exc:
        env.reserve(bad_amount, PAYEE_A)  # type: ignore[arg-type]
    assert exc.value.code == "invalid_amount"


def test_guard_rolls_back_on_exception_and_when_uncommitted() -> None:
    env = SpendingEnvelope(c_tx="1.00", c_cum="1.00", allowed_payees=[PAYEE_A])

    with pytest.raises(RuntimeError, match="enrichment failed"):
        with env.guard("0.80", PAYEE_A) as rec:
            assert env.snapshot()["reserved"] == "0.80"
            raise RuntimeError("enrichment failed")

    assert env.get(rec.reservation_id).status == "rolled_back"
    assert env.get(rec.reservation_id).rollback_reason == "RuntimeError"
    assert env.snapshot()["committed"] == "0"
    assert env.snapshot()["reserved"] == "0.00"
    assert env.snapshot()["available"] == "1.00"

    # Exiting normally without calling commit() also releases funds
    with env.guard("0.50", PAYEE_A) as rec2:
        pass
    assert env.get(rec2.reservation_id).status == "rolled_back"
    assert env.get(rec2.reservation_id).rollback_reason == "exited_without_commit"
    assert env.snapshot()["available"] == "1.00"

    # Calling commit() keeps the reservation committed
    with env.guard("0.50", PAYEE_A) as rec3:
        env.commit(rec3.reservation_id)
    assert env.get(rec3.reservation_id).status == "committed"
    assert env.snapshot()["committed"] == "0.50"
    assert env.snapshot()["available"] == "0.50"


def test_state_transitions_are_idempotent_and_reject_invalid_flips() -> None:
    env = SpendingEnvelope(c_tx="1.00", c_cum="2.00")
    r1 = env.reserve("0.50", PAYEE_A)
    assert env.commit(r1.reservation_id).status == "committed"
    assert env.commit(r1.reservation_id).status == "committed"  # idempotent
    assert env.snapshot()["committed"] == "0.50"

    with pytest.raises(EnvelopeStateError) as exc1:
        env.rollback(r1.reservation_id)
    assert exc1.value.code == "invalid_transition"

    r2 = env.reserve("0.50", PAYEE_A)
    assert env.rollback(r2.reservation_id, reason="timeout").status == "rolled_back"
    assert env.rollback(r2.reservation_id, reason="retry").status == "rolled_back"  # idempotent
    assert env.snapshot()["reserved"] == "0.00"

    with pytest.raises(EnvelopeStateError) as exc2:
        env.commit(r2.reservation_id)
    assert exc2.value.code == "invalid_transition"

    with pytest.raises(EnvelopeStateError) as exc3:
        env.commit("does-not-exist")
    assert exc3.value.code == "unknown_reservation"


def test_idempotency_key_returns_existing_and_rejects_conflicting_payload() -> None:
    env = SpendingEnvelope(c_tx="1.00", c_cum="1.00", allowed_payees=[PAYEE_A, PAYEE_B])
    r1 = env.reserve("0.60", PAYEE_A, idempotency_key="order-42", memo="api-call")
    r_retry = env.reserve("0.60", PAYEE_A.lower(), idempotency_key="order-42", memo="api-call")
    assert r_retry.reservation_id == r1.reservation_id
    assert env.snapshot()["reserved"] == "0.60"

    with pytest.raises(EnvelopeViolationError) as exc:
        env.reserve("0.70", PAYEE_A, idempotency_key="order-42", memo="api-call")
    assert exc.value.code == "idempotency_conflict"

    with pytest.raises(EnvelopeViolationError) as exc_payee:
        env.reserve("0.60", PAYEE_B, idempotency_key="order-42", memo="api-call")
    assert exc_payee.value.code == "idempotency_conflict"


def test_concurrent_reservations_never_exceed_cumulative_cap() -> None:
    env = SpendingEnvelope(c_tx="0.40", c_cum="1.00", allowed_payees=[PAYEE_A])

    def attempt(idx: int) -> str | None:
        try:
            rec = env.reserve("0.40", PAYEE_A, idempotency_key=f"req-{idx}")
            return rec.reservation_id
        except EnvelopeViolationError as exc:
            assert exc.code == "cumulative_cap_exceeded"
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(attempt, range(16)))

    accepted = [rid for rid in results if rid is not None]
    assert len(accepted) == 2
    assert Decimal(env.snapshot()["reserved"]) == Decimal("0.80")
    assert Decimal(env.snapshot()["available"]) == Decimal("0.20")
    for rid in accepted:
        env.commit(rid)
    assert Decimal(env.snapshot()["committed"]) == Decimal("0.80")
