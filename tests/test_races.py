"""Two correct decisions that are wrong together, and outcomes nobody confirmed.

The verifier is a pure function over a snapshot. That is its strength, and it means
two mandates judged at the same instant both pass. And a rail that did not answer
has told us nothing — neither "paid" nor "not paid".
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from ap2_min.builders import closed_payment_mandate
from ap2_min.models import inr
from gateway.audit import Event
from gateway.bootstrap import Gateway
from gateway.mandates import utcnow
from gateway.policy import CircuitBreakerPolicy
from gateway.razorpay_client import FakeRail, Payment, RailTimeout
from gateway.recovery import BreakerState, CircuitBreaker


def _checkout(gateway: Gateway) -> dict[str, Any]:
    cart = gateway.merchant.assemble_cart([{"sku": "SF-RUN-001", "qty": 1}])["cart"]
    checkout = gateway.merchant.create_checkout(cart["cart_id"])
    gateway.merchant.complete_checkout(checkout["checkout_id"], gateway.open_checkout_jws)
    return checkout


def _mandate(gateway: Gateway, checkout: dict[str, Any], *, nonce: str | None = None) -> str:
    cart = checkout["cart"]
    contents = closed_payment_mandate(
        payee=cart["merchant_id"],
        payee_name=cart["merchant_name"],
        amount=cart["total"],
        payment_instrument="upi",
        checkout_hash=checkout["checkout_hash"],
        open_mandate_jws=gateway.open_payment_jws,
        execution_date=utcnow(),
        nonce=nonce,
    )
    return gateway.agent.sign(contents, ttl_seconds=600)


def _pay_all_at_once(
    gateway: Gateway, rail: FakeRail, work: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    """Present every mandate together, with a rail slow enough that they overlap."""
    complete = rail.complete_test_payment

    def slow(order_id: str, *, method: str, vpa: str | None = None) -> Payment:
        time.sleep(0.05)
        return complete(order_id, method=method, vpa=vpa)

    rail.complete_test_payment = slow  # type: ignore[method-assign]
    barrier = threading.Barrier(len(work))

    def pay(item: tuple[str, str]) -> dict[str, Any]:
        barrier.wait()
        return gateway.merchant.initiate_payment(*item)

    with ThreadPoolExecutor(max_workers=len(work)) as pool:
        return list(pool.map(pay, work))


# --- Two right answers, one budget -----------------------------------------


def test_concurrent_mandates_cannot_overspend_the_budget(
    wired: Gateway, fake_rail: FakeRail
) -> None:
    """5 × ₹1,299 against ₹5,000. Three fit. All five used to capture."""
    checkouts = [_checkout(wired) for _ in range(5)]
    responses = _pay_all_at_once(
        wired, fake_rail, [(c["checkout_id"], _mandate(wired, c)) for c in checkouts]
    )

    assert fake_rail.captured_total() == 3 * inr(1299)
    refused = [r for r in responses if r.get("error")]
    assert {r["code"] for r in refused} == {"payment.budget.exceeded"}
    assert wired.audit.count(Event.RESERVATION_REFUSED) == 2


def test_concurrent_mandates_for_one_checkout_charge_once(
    wired: Gateway, fake_rail: FakeRail
) -> None:
    checkout = _checkout(wired)
    work = [(checkout["checkout_id"], _mandate(wired, checkout)) for _ in range(3)]
    responses = _pay_all_at_once(wired, fake_rail, work)

    assert fake_rail.captured_total() == inr(1299)
    assert len(fake_rail.orders()) == 1, "the losers never reached the rail"
    assert sorted(r.get("status", "refused") for r in responses) == [
        "captured",
        "refused",
        "refused",
    ]


def test_concurrent_mandates_sharing_a_nonce_charge_once(
    wired: Gateway, fake_rail: FakeRail
) -> None:
    work = [
        (c["checkout_id"], _mandate(wired, c, nonce="n" * 32))
        for c in (_checkout(wired), _checkout(wired))
    ]
    _pay_all_at_once(wired, fake_rail, work)
    assert fake_rail.captured_total() == inr(1299)


def test_a_failed_payment_gives_its_reservation_back(wired: Gateway, fake_rail: FakeRail) -> None:
    checkout = _checkout(wired)
    fake_rail.decline(times=3)
    first = wired.merchant.initiate_payment(checkout["checkout_id"], _mandate(wired, checkout))
    assert first["status"] == "failed"

    second = wired.merchant.initiate_payment(checkout["checkout_id"], _mandate(wired, checkout))
    assert second["status"] == "captured"


# --- Silence is not "no" ----------------------------------------------------


def test_a_capture_hidden_by_the_final_timeout_is_not_receipted_as_failed(
    wired: Gateway, fake_rail: FakeRail
) -> None:
    """The last attempt has no successor, so nothing used to probe it."""
    checkout = _checkout(wired)
    fake_rail.decline(methods={"upi"})
    fake_rail.decline(methods={"payment_link"})
    fake_rail.timeout_after_capture(methods={"card"})

    response = wired.merchant.initiate_payment(checkout["checkout_id"], _mandate(wired, checkout))

    assert response["status"] == "captured"
    assert wired.ledger.total_captured() == fake_rail.captured_total() == inr(1299)


def test_a_probe_that_cannot_answer_defers_instead_of_charging_again(
    wired: Gateway, fake_rail: FakeRail, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = _checkout(wired)
    mandate = _mandate(wired, checkout)
    fake_rail.timeout_after_capture(methods={"upi"})

    def unanswered(order_id: str) -> list[Payment]:
        raise RailTimeout("no answer", order_id=order_id)

    with monkeypatch.context() as patch:
        patch.setattr(fake_rail, "fetch_order_payments", unanswered)
        assert (
            wired.merchant.initiate_payment(checkout["checkout_id"], mandate)["status"]
            == "deferred"
        )
    assert fake_rail.captured_total() == inr(1299), "no second charge"

    # Meanwhile the shelf empties. The retry must still find the capture rather
    # than report "sold out, not charged".
    wired.catalog.set_stock("SF-RUN-001", 0)
    wired.breaker.record_success()
    retry = wired.merchant.initiate_payment(checkout["checkout_id"], mandate)
    assert retry["status"] == "captured"
    assert fake_rail.captured_total() == inr(1299)


# --- The breaker, the price guarantee and the gate --------------------------


def test_a_failed_half_open_probe_reopens_the_breaker() -> None:
    now = {"t": 0.0}
    breaker = CircuitBreaker(
        CircuitBreakerPolicy(failure_threshold=2, reset_after_seconds=30), clock=lambda: now["t"]
    )
    breaker.record_transport_failure()
    breaker.record_transport_failure()
    now["t"] = 31.0
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.record_transport_failure() is True
    assert breaker.is_open()


def test_an_expired_price_guarantee_is_refused(
    wired: Gateway, fake_rail: FakeRail, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = _checkout(wired)
    record = wired.store.checkout(checkout["checkout_id"])
    from ap2_min.builders import closed_checkout_mandate

    record.checkout_jws = wired.merchant_signer.sign(
        closed_checkout_mandate(cart=record.cart), ttl_seconds=-60
    )
    response = wired.merchant.initiate_payment(checkout["checkout_id"], _mandate(wired, checkout))
    assert response["error"] == "checkout.expired"
    assert fake_rail.orders() == []
    assert wired.audit.count(Event.CHECKOUT_EXPIRED) == 1


def test_eight_simultaneous_approvals_mint_one_mandate(wired: Gateway) -> None:
    cart = wired.merchant.assemble_cart([{"sku": "SF-RUN-004", "qty": 1}])["cart"]
    checkout = wired.merchant.create_checkout(cart["cart_id"])
    hold = wired.merchant.complete_checkout(checkout["checkout_id"], wired.open_checkout_jws)
    barrier = threading.Barrier(8)

    def approve(_: int) -> str | None:
        barrier.wait()
        return wired.trusted_surface.decide(hold["hold_id"], approve=True).payment_mandate_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert len(set(pool.map(approve, range(8)))) == 1
    assert wired.audit.count(Event.GATE_APPROVED) == 1
