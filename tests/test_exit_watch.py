import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget

import app as app_module
from cart import Cart
from catalog import Product
from receipts import ReceiptStore
from screens.unpaid import UnpaidScreen

APP = QApplication.instance() or QApplication([])
MILK = Product("A1", "1001", "Mlijeko 1 l", 1.79)


def paid_receipt(store: ReceiptStore) -> str:
    cart = Cart()
    cart.add(MILK)
    number = store.save(cart, "card")
    store.mark_fiscal(number, True, "", "84366")
    return number


def fake_window(tmp_path, clock):
    store = ReceiptStore(tmp_path / "kasa.db")
    number = paid_receipt(store)
    screens = SimpleNamespace(widget=None)
    screens.currentWidget = lambda: screens.widget
    screens.setCurrentWidget = lambda widget: setattr(screens, "widget", widget)
    window = SimpleNamespace(
        store=store, screens=screens, cart=Cart(), unpaid=UnpaidScreen(), welcome=QWidget(), receipt=QWidget(),
        guard=SimpleNamespace(unscanned=0, unscanned_guess=""),
        exit_watch={"number": number, "since": clock[0], "blocked": False, "guess": ""},
    )
    screens.setCurrentWidget(window.receipt)
    return window, number


def check(window):
    app_module.MainWindow.check_exit(window)


def check_unpaid(window, clock):
    """Neplaćen artikal se računa tek kad traje EXIT_CONFIRM_SECONDS."""
    check(window)
    clock[0] += app_module.EXIT_CONFIRM_SECONDS
    check(window)


def test_unpaid_item_after_payment_blocks_gate_and_shows_item(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    window, number = fake_window(tmp_path, clock)
    check(window)
    assert window.screens.currentWidget() is window.receipt

    window.guard.unscanned, window.guard.unscanned_guess = 1, "Jamnica 1,5 l"
    check_unpaid(window, clock)
    assert window.screens.currentWidget() is window.unpaid
    assert "Jamnica" in window.unpaid.item_label.text()
    allowed, reason = window.store.claim_for_gate("84366")
    assert not allowed and "niste sve platili" in reason and "Jamnica" in reason


def test_returning_the_item_unblocks_gate(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    window, number = fake_window(tmp_path, clock)
    window.guard.unscanned = 1
    check_unpaid(window, clock)
    assert window.unpaid.item_label.text() == "Uzeli ste artikal koji nije plaćen."
    window.guard.unscanned = 0
    check(window)
    assert window.exit_watch is None
    assert window.screens.currentWidget() is window.welcome
    assert window.store.claim_for_gate("84366")[0]


def test_item_scanned_in_new_sale_keeps_old_receipt_blocked(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    window, number = fake_window(tmp_path, clock)
    window.guard.unscanned = 1
    check_unpaid(window, clock)
    window.cart.add(Product("J1", "2002", "Jamnica 1,5 l", 1.20))
    window.guard.unscanned = 0
    check(window)
    assert window.exit_watch is None
    assert not window.store.claim_for_gate("84366")[0]


def test_short_count_blip_does_not_block_gate(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    window, number = fake_window(tmp_path, clock)
    for _ in range(5):
        window.guard.unscanned = 1
        check(window)
        clock[0] += 1.5
        window.guard.unscanned = 0
        check(window)
        clock[0] += 1.5
    assert not window.exit_watch["blocked"]
    assert window.store.claim_for_gate("84366")[0]


def test_watch_ends_after_gate_or_timeout(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    window, number = fake_window(tmp_path, clock)
    assert window.store.claim_for_gate("84366")[0]
    check(window)
    assert window.exit_watch is None

    window, number = fake_window(tmp_path / "drugi", clock)
    clock[0] += app_module.EXIT_WATCH_SECONDS + 1
    window.guard.unscanned = 1
    check(window)
    assert window.exit_watch is None
    assert window.screens.currentWidget() is window.receipt


def start(window):
    window.settings = SimpleNamespace(register_id="K1")
    window.scan = SimpleNamespace(begin=lambda: None)
    calls = []
    window.guard.new_sale = lambda: calls.append(True)
    app_module.MainWindow.start_shopping(window)
    return calls


def test_new_customer_keeps_watching_previous_receipt(tmp_path):
    window, _ = fake_window(tmp_path, [100.0])
    assert start(window) == [True]
    assert window.exit_watch is not None and not window.exit_watch["blocked"]


def test_item_left_in_zone_a_taken_after_start_blocks_previous_receipt(tmp_path, monkeypatch):
    """Kupac plati, dodirne 'Započni' i uzme artikal koji je ostao u zoni A: blokira se plaćeni račun."""
    clock = [100.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    window, number = fake_window(tmp_path, clock)
    window.guard.zone_a_left = 1
    start(window)
    clock[0] += app_module.NEW_SALE_SETTLE_SECONDS
    check(window)
    window.guard.unscanned, window.guard.zone_a_left = 1, 0
    check_unpaid(window, clock)
    assert window.exit_watch["blocked"]
    assert not window.store.claim_for_gate("84366")[0]


def test_new_customer_basket_does_not_block_previous_receipt(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    window, number = fake_window(tmp_path, clock)
    window.guard.zone_a_left = 0
    start(window)
    clock[0] += app_module.NEW_SALE_SETTLE_SECONDS
    check(window)
    window.guard.zone_a_left = 5
    check(window)
    window.guard.unscanned = 1
    check_unpaid(window, clock)
    assert not window.exit_watch["blocked"]
    assert window.store.claim_for_gate("84366")[0]


def test_lost_connection_does_not_unblock_gate(tmp_path, monkeypatch):
    """RemoteGuard bez veze javlja 0 neskeniranih: to nije 'artikal je vraćen'."""
    clock = [100.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    window, number = fake_window(tmp_path, clock)
    window.guard.unscanned = 1
    check_unpaid(window, clock)
    window.guard.unscanned, window.guard.state = 0, "offline"
    for _ in range(3):
        clock[0] += 1
        check(window)
    assert window.exit_watch["blocked"]
    assert not window.store.claim_for_gate("84366")[0]
    window.guard.state = "ready"
    check(window)
    assert window.exit_watch is None
    assert window.store.claim_for_gate("84366")[0]


def test_unpaid_item_of_previous_customer_is_not_forgotten(tmp_path):
    window, _ = fake_window(tmp_path, [100.0])
    window.exit_watch["blocked"] = True
    assert start(window) == []
