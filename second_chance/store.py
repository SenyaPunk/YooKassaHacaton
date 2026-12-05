import hashlib
import secrets
import sqlite3

from second_chance.model import ORDER_ID, SHOP_KEY, UUID, Order


def invite_hash(invite: str) -> str:
    return hashlib.sha256(invite.encode()).hexdigest()


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS orders (
                ref TEXT PRIMARY KEY,
                shop_key TEXT NOT NULL,
                order_id TEXT NOT NULL,
                payment_id TEXT NOT NULL UNIQUE,
                owner INTEGER NOT NULL,
                expires_at REAL NOT NULL,
                invite_hash TEXT UNIQUE,
                consent TEXT NOT NULL DEFAULT 'waiting',
                consent_at REAL,
                reminder_done INTEGER NOT NULL DEFAULT 0,
                reminder_retry_at REAL NOT NULL DEFAULT 0,
                UNIQUE (shop_key, order_id)
            );
            CREATE TABLE IF NOT EXISTS messages (
                owner INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                ref TEXT NOT NULL REFERENCES orders(ref),
                PRIMARY KEY (owner, message_id)
            );
        """)

    def close(self):
        self.db.close()

    def register(self, shop_key, order_id, payment_id, owner, expires_at):
        if not (SHOP_KEY.fullmatch(shop_key) and ORDER_ID.fullmatch(order_id)
                and UUID.fullmatch(payment_id) and type(owner) is int
                and 0 < owner < 2**52):
            raise ValueError("Проверьте магазин, номер заказа, UUID платежа и Telegram ID.")
        ref, invite = secrets.token_urlsafe(16), secrets.token_urlsafe(24)
        with self.db:
            self.db.execute("""
                INSERT INTO orders (ref, shop_key, order_id, payment_id, owner, expires_at, invite_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (ref, shop_key, order_id, payment_id, owner, expires_at, invite_hash(invite)))
        return ref, invite

    @staticmethod
    def _order(row):
        if row is None:
            return None
        values = dict(row)
        values.pop("invite_hash")
        return Order(**values)

    def by_ref(self, ref, owner):
        return self._order(self.db.execute(
            "SELECT * FROM orders WHERE ref = ? AND owner = ?", (ref, owner)
        ).fetchone())

    def by_invite(self, invite, owner, now):
        return self._order(self.db.execute("""
            SELECT * FROM orders WHERE invite_hash = ? AND owner = ?
                AND consent = 'waiting' AND expires_at > ?
        """, (invite_hash(invite), owner, now)).fetchone())

    def subscribe(self, ref, owner, now):
        with self.db:
            return self.db.execute("""
                UPDATE orders SET consent = 'granted', consent_at = ?, invite_hash = NULL
                WHERE ref = ? AND owner = ? AND consent = 'waiting' AND expires_at > ?
            """, (now, ref, owner, now)).rowcount == 1

    def opt_out(self, ref, owner):
        with self.db:
            self.db.execute("""
                UPDATE orders SET consent = 'revoked', invite_hash = NULL
                WHERE ref = ? AND owner = ?
            """, (ref, owner))

    def remember_message(self, owner, message_id, ref):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO messages VALUES (?, ?, ?)", (owner, message_id, ref)
            )

    def message_order(self, owner, message_id):
        if type(message_id) is not int:
            return None
        row = self.db.execute(
            "SELECT ref FROM messages WHERE owner = ? AND message_id = ?", (owner, message_id)
        ).fetchone()
        return row["ref"] if row else None

    def due(self, shop_key, consent_before, now):
        rows = self.db.execute("""
            SELECT * FROM orders WHERE shop_key = ? AND consent = 'granted'
                AND reminder_done = 0 AND consent_at <= ? AND expires_at > ? AND reminder_retry_at <= ?
                ORDER BY consent_at LIMIT 10
        """, (shop_key, consent_before, now, now))
        return [self._order(row) for row in rows]

    def finish_reminder(self, order, now):
        with self.db:
            return self.db.execute("""
                UPDATE orders SET reminder_done = 1
                WHERE ref = ? AND owner = ? AND consent = 'granted'
                    AND reminder_done = 0 AND expires_at > ?
            """, (order.ref, order.owner, now)).rowcount == 1

    def defer_reminder(self, order, after):
        with self.db:
            self.db.execute(
                "UPDATE orders SET reminder_retry_at = ? WHERE ref = ?", (after, order.ref)
            )
