import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

from cart import Cart

GATE_RECEIPT_MINUTES = 30.0


def gate_receipt_minutes() -> float:
    """Koliko minuta poslije plaćanja QR s računa otvara vrata (GATE_RECEIPT_MINUTES u .env, zadano 30; 0 = bez roka)."""
    try:
        return max(0.0, float(os.environ.get("GATE_RECEIPT_MINUTES") or GATE_RECEIPT_MINUTES))
    except ValueError:
        return GATE_RECEIPT_MINUTES

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    number TEXT UNIQUE,
    created_at TEXT NOT NULL,
    payment_method TEXT NOT NULL,
    item_count INTEGER NOT NULL,
    total REAL NOT NULL,
    synced INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS receipt_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id INTEGER NOT NULL REFERENCES receipts(id),
    code TEXT NOT NULL,
    barcode TEXT NOT NULL,
    name TEXT NOT NULL,
    price REAL NOT NULL,
    quantity INTEGER NOT NULL,
    amount REAL NOT NULL
);
"""

EXTRA_COLUMNS = {
    "payment_reference": "TEXT",
    "approval_code": "TEXT",
    "rrn": "TEXT",
    "bank_id": "TEXT",
    "card_number": "TEXT",
    "fiscal_printed": "INTEGER NOT NULL DEFAULT 0",
    "fiscal_message": "TEXT",
    "fiscal_number": "TEXT",
    "gate_used_at": "TEXT",
    "gate_blocked": "TEXT",
    "synced_at": "TEXT",
    "sync_message": "TEXT",
}


INSERT_RECEIPT = """
INSERT INTO receipts (created_at, payment_method, item_count, total, payment_reference, approval_code, rrn, bank_id, card_number)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

INSERT_ITEM = """
INSERT INTO receipt_items (receipt_id, code, barcode, name, price, quantity, amount)
VALUES (?, ?, ?, ?, ?, ?, ?)
"""


class ReceiptStore:
    def __init__(self, path: Path, doc_type: str | None = None) -> None:
        self.path = path
        # Vrsta dokumenta (acDocType u Pantheonu) je srednji dio broja računa: 26-3257-000001
        self.doc_type = (doc_type or os.environ.get("RECEIPT_DOC_TYPE", "")).strip() or "0000"
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.executescript(SCHEMA)
            existing = {row[1] for row in connection.execute("PRAGMA table_info(receipts)")}
            for name, kind in EXTRA_COLUMNS.items():
                if name not in existing:
                    connection.execute(f"ALTER TABLE receipts ADD COLUMN {name} {kind}")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def save(self, cart: Cart, payment_method: str, payment: dict | None = None) -> str:
        data = cart.to_dict()
        payment = payment or {}
        now = datetime.now()
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                INSERT_RECEIPT,
                (
                    now.isoformat(timespec="seconds"), payment_method, data["item_count"], data["total"],
                    payment.get("invoice_id"), payment.get("approval_code"), payment.get("rrn"),
                    payment.get("bank_id"), payment.get("card_number"),
                ),
            )
            receipt_id = cursor.lastrowid
            number = self._next_number(connection, now)
            connection.execute("UPDATE receipts SET number = ? WHERE id = ?", (number, receipt_id))
            connection.executemany(
                INSERT_ITEM,
                [
                    (receipt_id, item["code"], item["barcode"], item["name"], item["price"], item["quantity"], item["amount"])
                    for item in data["items"]
                ],
            )
        return number

    def _next_number(self, connection: sqlite3.Connection, now: datetime) -> str:
        """Godina-vrsta dokumenta-brojač; brojač kreće od 1 svake godine (i za svaku vrstu dokumenta)."""
        prefix = f"{now:%y}-{self.doc_type}-"
        row = connection.execute(
            "SELECT MAX(CAST(substr(number, ?) AS INTEGER)) FROM receipts WHERE number LIKE ?",
            (len(prefix) + 1, prefix + "%"),
        ).fetchone()
        return f"{prefix}{(row[0] or 0) + 1:06d}"

    def receipt_id(self, number: str) -> int:
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT id FROM receipts WHERE number = ?", (number,)).fetchone()
        return row[0] if row else 0

    def mark_fiscal(self, number: str, printed: bool, message: str, fiscal_number: str = "") -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE receipts SET fiscal_printed = ?, fiscal_message = ?, fiscal_number = ? WHERE number = ?",
                (1 if printed else 0, message, fiscal_number or None, number),
            )

    def claim_for_gate(self, fiscal_number: str, now: datetime | None = None) -> tuple[bool, str]:
        """Račun (BF) otvara vrata samo jednom i samo gate_receipt_minutes poslije plaćanja (stari neiskorišten
        račun ne smije otvoriti vrata za neplaćenu robu); svaki sljedeći sken istog QR koda se odbija."""
        wanted = fiscal_number.strip().lstrip("0")
        if not wanted:
            return False, "nema broja računa"
        now = now or datetime.now()
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT id, created_at, gate_used_at, gate_blocked FROM receipts WHERE ltrim(fiscal_number, '0') = ? ORDER BY id DESC LIMIT 1",
                (wanted,),
            ).fetchone()
            if row is None:
                return False, "račun nije pronađen"
            if row["gate_blocked"]:
                return False, f"niste sve platili ({row['gate_blocked']})"
            if row["gate_used_at"]:
                return False, f"račun je već iskorišten ({row['gate_used_at']})"
            minutes = gate_receipt_minutes()
            if minutes and now - datetime.fromisoformat(row["created_at"]) > timedelta(minutes=minutes):
                return False, f"račun je istekao (plaćen {row['created_at'].replace('T', ' ')[:16]})"
            connection.execute(
                "UPDATE receipts SET gate_used_at = ? WHERE id = ?", (now.isoformat(timespec="seconds"), row["id"])
            )
        return True, "račun pronađen"

    def block_gate(self, number: str, reason: str) -> None:
        """Kupac je poslije plaćanja uzeo neplaćen artikal: QR s ovog računa ne otvara vrata dok se to ne riješi."""
        with closing(self._connect()) as connection, connection:
            connection.execute("UPDATE receipts SET gate_blocked = ? WHERE number = ?", (reason or "neplaćen artikal", number))

    def gate_used(self, number: str) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT gate_used_at FROM receipts WHERE number = ?", (number,)).fetchone()
        return bool(row and row["gate_used_at"])

    def unblock_gate(self, number: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("UPDATE receipts SET gate_blocked = NULL WHERE number = ?", (number,))

    def receipts_on(self, day: date) -> list[dict]:
        """Svi računi jednog dana, najnoviji prvi."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM receipts WHERE substr(created_at, 1, 10) = ? ORDER BY id DESC", (day.isoformat(),)
            ).fetchall()
        return [dict(row) for row in rows]

    def unprinted(self) -> list[dict]:
        """Plaćeni računi za koje je štampanje fiskalnog računa pokušano i nije uspjelo."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM receipts WHERE fiscal_printed = 0 AND fiscal_message IS NOT NULL ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def cart_data(self, number: str) -> dict:
        """Korpa spremljenog računa u istom obliku kao Cart.to_dict(), za ponovno štampanje."""
        items = [
            {key: item[key] for key in ("code", "barcode", "name", "price", "quantity", "amount")}
            for item in self.items(number)
        ]
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT item_count, total FROM receipts WHERE number = ?", (number,)).fetchone()
        return {"items": items, "item_count": row["item_count"], "total": row["total"]}

    def unsynced(self) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT * FROM receipts WHERE synced = 0 ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def unsent(self, fiscal_required: bool = True) -> list[dict]:
        """Računi koji još nisu na glavnom serveru; uz fiskalni printer samo oni koji su fiskalizovani."""
        condition = "synced = 0 AND fiscal_printed = 1" if fiscal_required else "synced = 0"
        with closing(self._connect()) as connection:
            rows = connection.execute(f"SELECT * FROM receipts WHERE {condition} ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def mark_synced(self, number: str, ok: bool, message: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE receipts SET synced = ?, synced_at = ?, sync_message = ? WHERE number = ?",
                (1 if ok else 0, datetime.now().isoformat(timespec="seconds"), message, number),
            )

    def items(self, number: str) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT ri.* FROM receipt_items ri JOIN receipts r ON r.id = ri.receipt_id WHERE r.number = ? ORDER BY ri.id",
                (number,),
            ).fetchall()
        return [dict(row) for row in rows]
