import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import screens.terminal as terminal_module
from cart import Cart
from catalog import Product
from printec import DECLINED, PENDING, PaymentResult
from screens.payment import PaymentScreen
from screens.staff import StaffScreen
from screens.terminal import PaymentWaitScreen
from settings import Settings

APP = QApplication.instance() or QApplication([])
MILK = Product("A1", "1001", "Mlijeko 1 l", 1.79)
SALE = "K1-20261224-100000"


class FakeClient:
    def __init__(self, results: list, calls: list) -> None:
        self.results, self.calls = results, calls

    def purchase(self, invoice_id, amount, print_slip=False, copies=1):
        self.calls.append((invoice_id, amount))
        return self.results.pop(0)


class NowThread:
    """Plaćanje odmah, bez pozadinske niti (signal rezultata stiže u istoj niti)."""

    def __init__(self, target, daemon=True) -> None:
        self.target = target

    def start(self) -> None:
        self.target()


def live_card(monkeypatch, results: list):
    calls = []
    monkeypatch.setattr(terminal_module, "PrintecClient", lambda url, key="": FakeClient(results, calls))
    monkeypatch.setattr(terminal_module.threading, "Thread", NowThread)
    cart = Cart()
    cart.add(MILK)
    screen = PaymentWaitScreen(cart, "card")
    paid = []
    screen.paid.connect(paid.append)
    return screen, cart, calls, paid


def test_staff_confirms_unclear_card_payment(monkeypatch):
    screen, _, _, paid = live_card(monkeypatch, [PaymentResult(PENDING, 0, "veza prekinuta")])
    screen.begin(Settings(demo_payments=False), SALE)
    assert screen.must_retry and paid == []
    screen.resolve_by_staff(paid=True)
    assert not screen.locked and paid == [{"invoice_id": SALE, "approval_code": "OSOBLJE"}]


def test_staff_says_terminal_did_not_charge(monkeypatch):
    screen, _, calls, paid = live_card(monkeypatch, [PaymentResult(PENDING, 0, "veza prekinuta"), PaymentResult(DECLINED, 400, "")])
    screen.begin(Settings(demo_payments=False), SALE)
    screen.resolve_by_staff(paid=False)
    assert not screen.locked and paid == [] and not screen.retry_button.isHidden()
    screen._retry()
    assert calls == [(SALE, 179), (SALE, 179)]


def test_changed_amount_after_decline_gets_new_invoice(monkeypatch):
    screen, cart, calls, _ = live_card(monkeypatch, [PaymentResult(DECLINED, 400, "")] * 3)
    screen.begin(Settings(demo_payments=False), SALE)
    screen.begin(Settings(demo_payments=False), SALE)
    cart.add(Product("J1", "2002", "Jamnica 1,5 l", 1.20))
    screen.begin(Settings(demo_payments=False), SALE)
    assert [invoice for invoice, _ in calls] == [SALE, SALE, f"{SALE}-2"]


def test_cancelled_sale_does_not_leave_card_locked(monkeypatch):
    screen, _, _, _ = live_card(monkeypatch, [PaymentResult(PENDING, 0, "veza prekinuta")])
    screen.begin(Settings(demo_payments=False), SALE)
    screen.reset()
    assert not screen.locked


def test_staff_sees_card_buttons_and_cannot_change_cart_while_unclear():
    screen = StaffScreen(Cart())
    screen.begin(card_unresolved=True, cart_locked=True)
    assert not screen.card_paid_button.isHidden() and not screen.card_unpaid_button.isHidden()
    assert screen.clear_button.isHidden()
    screen.begin()
    assert screen.card_paid_button.isHidden() and not screen.clear_button.isHidden()


def test_qr_option_hidden_without_demo():
    screen = PaymentScreen(Cart())
    screen.begin(demo=False)
    assert screen.qr_option.isHidden()
    screen.begin(demo=True)
    assert not screen.qr_option.isHidden()


def test_qr_simulation_does_not_pay_without_demo():
    screen = PaymentWaitScreen(Cart(), "qr")
    paid = []
    screen.paid.connect(paid.append)
    screen.begin(Settings(demo_payments=False))
    assert screen.simulate_button.isHidden()
    screen.simulate_button.click()
    assert paid == []


def test_qr_simulation_pays_in_demo():
    screen = PaymentWaitScreen(Cart(), "qr")
    paid = []
    screen.paid.connect(paid.append)
    screen.begin(Settings(demo_payments=True))
    assert not screen.simulate_button.isHidden()
    screen.simulate_button.click()
    assert paid == [{}]
