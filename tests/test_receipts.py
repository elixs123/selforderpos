from datetime import datetime

from pytest import approx

from cart import Cart
from catalog import Product
from receipts import ReceiptStore

MILK = Product("A1", "1001", "Mlijeko 1 l", 1.79)
BISCUITS = Product("A2", "1002", "Keks petit beurre 200 g", 2.49)


def filled_cart() -> Cart:
    cart = Cart()
    cart.add(MILK, 2)
    cart.add(BISCUITS)
    return cart


def test_save_creates_receipt_with_number(tmp_path):
    store = ReceiptStore(tmp_path / "kasa.db")
    number = store.save(filled_cart(), "card")
    receipts = store.unsynced()
    assert len(receipts) == 1
    assert receipts[0]["number"] == number
    assert receipts[0]["payment_method"] == "card"
    assert receipts[0]["item_count"] == 3
    assert receipts[0]["total"] == approx(6.07)


def test_save_stores_items(tmp_path):
    store = ReceiptStore(tmp_path / "kasa.db")
    number = store.save(filled_cart(), "qr")
    items = store.items(number)
    assert [item["name"] for item in items] == ["Mlijeko 1 l", "Keks petit beurre 200 g"]
    assert items[0]["quantity"] == 2
    assert items[0]["amount"] == approx(3.58)


def test_numbers_increase(tmp_path):
    store = ReceiptStore(tmp_path / "kasa.db")
    first = store.save(filled_cart(), "card")
    second = store.save(filled_cart(), "card")
    assert first.endswith("000001")
    assert second.endswith("000002")


def test_number_has_year_doc_type_and_counter(tmp_path):
    store = ReceiptStore(tmp_path / "kasa.db", doc_type="3257")
    year = datetime.now().strftime("%y")
    assert store.save(filled_cart(), "card") == f"{year}-3257-000001"
    assert store.save(filled_cart(), "card") == f"{year}-3257-000002"


def test_counter_restarts_in_new_year(tmp_path, monkeypatch):
    import receipts

    class FakeDateTime(datetime):
        current = datetime(2026, 12, 31, 23, 59)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(receipts, "datetime", FakeDateTime)
    store = ReceiptStore(tmp_path / "kasa.db", doc_type="3257")
    assert store.save(filled_cart(), "card") == "26-3257-000001"
    assert store.save(filled_cart(), "card") == "26-3257-000002"
    FakeDateTime.current = datetime(2027, 1, 1, 0, 1)
    assert store.save(filled_cart(), "card") == "27-3257-000001"


def test_doc_type_comes_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("RECEIPT_DOC_TYPE", "3000")
    number = ReceiptStore(tmp_path / "kasa.db").save(filled_cart(), "card")
    assert number.split("-")[1:] == ["3000", "000001"]


def test_data_survives_new_store(tmp_path):
    path = tmp_path / "kasa.db"
    ReceiptStore(path).save(filled_cart(), "card")
    assert len(ReceiptStore(path).unsynced()) == 1


def test_card_payment_details_and_fiscal_flag(tmp_path):
    import sqlite3

    store = ReceiptStore(tmp_path / "kasa.db")
    payment = {"invoice_id": "K1-20261015-120000", "approval_code": "A1B2", "rrn": "999", "bank_id": "51", "card_number": "****1234"}
    number = store.save(filled_cart(), "card", payment)
    store.mark_fiscal(number, False, "printer nije dostupan")
    row = store.unsynced()[0]
    assert row["payment_reference"] == "K1-20261015-120000"
    assert row["approval_code"] == "A1B2"
    assert row["bank_id"] == "51"
    assert row["fiscal_printed"] == 0
    assert row["fiscal_message"] == "printer nije dostupan"


def test_fiscal_number_is_stored(tmp_path):
    store = ReceiptStore(tmp_path / "kasa.db")
    number = store.save(filled_cart(), "card")
    store.mark_fiscal(number, True, "<RacunOdgovor/>", "84366")
    assert store.unsynced()[0]["fiscal_number"] == "84366"


def test_receipt_opens_gate_only_once(tmp_path):
    from datetime import datetime, timedelta

    store = ReceiptStore(tmp_path / "kasa.db")
    number = store.save(filled_cart(), "card")
    store.mark_fiscal(number, True, "", "84366")
    now = datetime(2026, 10, 21, 10, 10)
    assert store.claim_for_gate("084366", now) == (True, "račun pronađen")
    for later in (timedelta(0), timedelta(seconds=5), timedelta(minutes=5)):
        allowed, reason = store.claim_for_gate("084366", now + later)
        assert not allowed and "već iskorišten" in reason


def test_old_receipt_does_not_open_gate(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.delenv("GATE_RECEIPT_MINUTES", raising=False)
    store = ReceiptStore(tmp_path / "kasa.db")
    number = store.save(filled_cart(), "card")
    store.mark_fiscal(number, True, "", "84366")
    paid_at = datetime.fromisoformat(store.unsynced()[0]["created_at"])
    allowed, reason = store.claim_for_gate("84366", paid_at + timedelta(minutes=31))
    assert not allowed and "istekao" in reason
    assert store.claim_for_gate("84366", paid_at + timedelta(minutes=10)) == (True, "račun pronađen")


def test_unknown_receipt_does_not_open_gate(tmp_path):
    store = ReceiptStore(tmp_path / "kasa.db")
    number = store.save(filled_cart(), "card")
    store.mark_fiscal(number, True, "", "84366")
    assert store.claim_for_gate("084367") == (False, "račun nije pronađen")
    assert store.claim_for_gate("") == (False, "nema broja računa")


def test_old_database_gets_new_columns(tmp_path):
    import sqlite3

    path = tmp_path / "kasa.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE receipts (id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT UNIQUE, created_at TEXT NOT NULL, payment_method TEXT NOT NULL, item_count INTEGER NOT NULL, total REAL NOT NULL, synced INTEGER NOT NULL DEFAULT 0)")
    connection.commit()
    connection.close()
    store = ReceiptStore(path)
    store.save(filled_cart(), "qr")
    assert store.unsynced()[0]["fiscal_printed"] == 0


def test_unprinted_lists_only_failed_fiscal(tmp_path):
    store = ReceiptStore(tmp_path / "kasa.db")
    failed = store.save(filled_cart(), "card")
    printed = store.save(filled_cart(), "card")
    store.save(filled_cart(), "card")
    store.mark_fiscal(failed, False, "printer nije dostupan")
    store.mark_fiscal(printed, True, "<RacunOdgovor/>", "84366")
    assert [row["number"] for row in store.unprinted()] == [failed]
    store.mark_fiscal(failed, True, "<RacunOdgovor/>", "84367")
    assert store.unprinted() == []


def test_cart_data_matches_cart(tmp_path):
    store = ReceiptStore(tmp_path / "kasa.db")
    cart = filled_cart()
    number = store.save(cart, "card")
    data = store.cart_data(number)
    assert data["items"] == cart.to_dict()["items"]
    assert data["item_count"] == 3
    assert data["total"] == approx(6.07)
