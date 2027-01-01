"""The real rail, against a stub that behaves the way Razorpay documents.

The behaviour that matters: **a payment link has its own order.** Paying a link
never adds a payment to the order we created, and no create parameter attaches one
to the other. An earlier version polled our order and so could never see a paid
link. FakeRail cannot catch that, because FakeRail has no links to confuse.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from razorpay import errors as rzp_errors

from gateway.bootstrap import build_gateway
from gateway.db import MEMORY
from gateway.razorpay_client import RailDeclined, RailTimeout, RazorpayRail


class StubRazorpay:
    """Orders, payment links and payments, joined only by what Razorpay joins them by."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.links: dict[str, dict[str, Any]] = {}
        self.paid_on: dict[str, list[dict[str, Any]]] = {}
        self.cancel_fails = False
        self.order = self._Orders(self)
        self.payment_link = self._Links(self)

    def pay_link(self, link_id: str, status: str = "captured") -> None:
        link = self.links[link_id]
        link["order_id"] = link["order_id"] or f"order_of_{link_id}"
        self.paid_on.setdefault(link["order_id"], []).append(
            {
                "id": f"pay_{link_id}_{status}",
                "order_id": link["order_id"],
                "amount": link["amount"],
                "currency": "INR",
                "status": status,
                "method": "upi",
            }
        )
        if status == "captured":
            link["status"] = "paid"

    class _Orders:
        def __init__(self, api: StubRazorpay) -> None:
            self.api = api

        def create(self, data: dict[str, Any]) -> dict[str, Any]:
            order = {**data, "id": f"order_{len(self.api.orders) + 1}", "status": "created"}
            self.api.orders[order["id"]] = order
            return order

        def fetch(self, order_id: str) -> dict[str, Any]:
            return self.api.orders[order_id]

        def payments(self, order_id: str) -> dict[str, Any]:
            return {"items": list(self.api.paid_on.get(order_id, []))}

    class _Links:
        def __init__(self, api: StubRazorpay) -> None:
            self.api = api

        def create(self, data: dict[str, Any]) -> dict[str, Any]:
            link_id = f"plink_{len(self.api.links) + 1}"
            link = {
                **data,
                "id": link_id,
                "short_url": f"https://rzp.io/i/{link_id}",
                "status": "created",
                "order_id": None,
            }
            self.api.links[link_id] = link
            return link

        def all(self, data: dict[str, Any]) -> dict[str, Any]:
            return {"payment_links": list(self.api.links.values())}

        def cancel(self, link_id: str) -> dict[str, Any]:
            link = self.api.links[link_id]
            if self.api.cancel_fails or link["status"] != "created":
                raise rzp_errors.BadRequestError("cannot cancel an already paid link")
            link["status"] = "cancelled"
            return link


def _rail(
    api: StubRazorpay, on_poll: Callable[[], None] = lambda: None, *, timeout: float = 5.0
) -> RazorpayRail:
    rail = RazorpayRail(
        "rzp_test_abc",
        "secret",
        poll_timeout_seconds=timeout,
        notify=lambda _message: None,
        sleep=lambda _seconds: on_poll(),
    )
    rail._client = api
    return rail


def _order(rail: RazorpayRail) -> str:
    return rail.create_order(amount=129900, currency="INR", receipt="r", notes={}).id


def test_a_paid_link_is_found_although_our_own_order_stays_empty() -> None:
    api = StubRazorpay()
    rail = _rail(api, lambda: api.pay_link("plink_1"))
    order_id = _order(rail)

    payment = rail.complete_test_payment(order_id, method="upi")

    assert payment.is_captured
    assert api.order.payments(order_id)["items"] == [], "our order never sees it"
    assert payment.order_id == "order_of_plink_1", "the receipt names the order that paid"


def test_the_capture_probe_works_after_a_restart() -> None:
    """A new process has no memory of the link; the join lives at Razorpay."""
    api = StubRazorpay()
    first = _rail(api, lambda: api.pay_link("plink_1"))
    order_id = _order(first)
    first.complete_test_payment(order_id, method="upi")

    assert any(p.is_captured for p in _rail(api).fetch_order_payments(order_id))


def test_a_link_for_another_order_is_not_ours() -> None:
    api = StubRazorpay()
    rail = _rail(api, lambda: api.pay_link("plink_1"))
    rail.complete_test_payment(_order(rail), method="upi")

    assert rail.fetch_order_payments(_order(rail)) == []


def test_a_declined_link_is_cancelled_before_recovery_issues_another() -> None:
    """Razorpay's page lets a buyer retry, so a declined link is still payable."""
    api = StubRazorpay()
    rail = _rail(api, lambda: api.pay_link("plink_1", "failed"))

    with pytest.raises(RailDeclined):
        rail.complete_test_payment(_order(rail), method="upi")
    assert api.links["plink_1"]["status"] == "cancelled"


def test_an_unpaid_link_is_cancelled_when_the_wait_ends() -> None:
    api = StubRazorpay()
    rail = _rail(api, timeout=0.0)
    with pytest.raises(RailTimeout):
        rail.complete_test_payment(_order(rail), method="upi")
    assert api.links["plink_1"]["status"] == "cancelled"


def test_a_link_paid_just_before_the_cancel_is_a_capture_not_a_timeout() -> None:
    api = StubRazorpay()
    rail = _rail(api, timeout=0.0)
    cancel = api.payment_link.cancel

    def paid_first(link_id: str) -> dict[str, Any]:
        api.pay_link(link_id)
        return cancel(link_id)

    api.payment_link.cancel = paid_first  # type: ignore[method-assign]
    assert rail.complete_test_payment(_order(rail), method="upi").is_captured


def test_a_decline_whose_link_cannot_be_cancelled_is_an_unknown_outcome() -> None:
    api = StubRazorpay()
    api.cancel_fails = True
    rail = _rail(api, lambda: api.pay_link("plink_1", "failed"))
    with pytest.raises(RailTimeout, match="may still be payable"):
        rail.complete_test_payment(_order(rail), method="upi")


def test_the_attempt_lease_outlasts_the_live_poll() -> None:
    """Otherwise a second attempt could start while the first still waits."""
    gateway = build_gateway(
        db_path=MEMORY, use_llm=False, rail=_rail(StubRazorpay(), timeout=180.0)
    )
    assert gateway.processor.lease_seconds > 180.0
    gateway.close()
