"""Limit order management for pm-trader.

GTC (Good-Til-Cancelled): rests until price target is hit or manually cancelled.
GTD (Good-Til-Date): GTC with an expiry timestamp.

Orders are stored in SQLite and checked against live midpoint prices
when the agent calls `pm-trader orders check`.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timezone


def _normalize_timestamp(ts: str) -> str:
    """Normalize an ISO timestamp to canonical UTC for TEXT comparison.

    Parses the timestamp (a naive value is taken as UTC), converts it to UTC
    and re-emits ``isoformat()``, so offsets and separators all sort the same
    way as the UTC ``now`` that expire_orders compares against. Raises
    ``ValueError`` on anything that is not an ISO timestamp.
    """
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


@dataclass
class LimitOrder:
    """A pending limit order."""

    id: int
    market_slug: str
    market_condition_id: str
    outcome: str
    side: str  # "buy" or "sell"
    amount: float  # USD for buy, shares for sell
    remaining_amount: float  # Remaining USD (buy) or shares (sell)
    limit_price: float
    order_type: str  # "gtc" or "gtd"
    expires_at: str | None  # ISO timestamp for GTD, None for GTC
    status: str  # "pending", "partially_filled", "filled", "cancelled", "expired"
    created_at: str
    filled_at: str | None = None


ORDERS_SCHEMA = """\
CREATE TABLE IF NOT EXISTS limit_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    market_slug TEXT NOT NULL,
    market_condition_id TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (length(outcome) > 0),
    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    amount REAL NOT NULL,
    remaining_amount REAL NOT NULL,
    limit_price REAL NOT NULL,
    order_type TEXT NOT NULL CHECK (order_type IN ('gtc', 'gtd')),
    expires_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'partially_filled', 'filled', 'cancelled', 'expired', 'rejected')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    filled_at TEXT
);
"""


def init_orders_schema(conn: sqlite3.Connection) -> None:
    """Create the limit_orders table if it doesn't exist."""
    conn.executescript(ORDERS_SCHEMA)
    _migrate_orders_schema_if_needed(conn)


def _migrate_orders_schema_if_needed(conn: sqlite3.Connection) -> None:
    """Migrate a pre-remaining_amount limit_orders table in place.

    Detection is DDL sniffing (the repo has no schema-version pragma): a table
    whose DDL already carries both ``remaining_amount`` and
    ``partially_filled`` needs nothing, and a missing table is the fresh-DB
    case. Otherwise rebuild: open orders keep their full size as
    ``remaining_amount``; terminal orders are zeroed. Row ids and timestamps
    are preserved.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'limit_orders'"
    ).fetchone()
    if row is None or row["sql"] is None:
        return
    ddl = row["sql"]
    if "remaining_amount" in ddl and "partially_filled" in ddl:
        return
    # Atomic rebuild: the whole rename/rebuild/copy runs inside ONE explicit
    # transaction (executescript alone would commit the RENAME first — a failed
    # copy then strands every row in limit_orders_old with an empty live table,
    # and a re-run sees the new DDL and does nothing). On any failure the
    # ROLLBACK restores the original table untouched (review finding: verified
    # by execution — the non-transactional form lost all rows).
    try:
        conn.executescript(
            "BEGIN IMMEDIATE;\n"
            "ALTER TABLE limit_orders RENAME TO limit_orders_old;\n"
            + ORDERS_SCHEMA
            + ";\n"
            + """\
        INSERT INTO limit_orders (
            id, market_slug, market_condition_id, outcome, side,
            amount, remaining_amount, limit_price, order_type,
            expires_at, status, created_at, filled_at
        )
        SELECT id, market_slug, market_condition_id, outcome, side,
               amount,
               CASE WHEN status IN ('pending', 'partially_filled')
                    THEN amount ELSE 0 END,
               limit_price, order_type,
               expires_at, status, created_at, filled_at
        FROM limit_orders_old
        ;
        DROP TABLE limit_orders_old;
        COMMIT;
        """
        )
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass  # no transaction open (failure before BEGIN took effect)
        raise


def create_order(
    conn: sqlite3.Connection,
    *,
    market_slug: str,
    market_condition_id: str,
    outcome: str,
    side: str,
    amount: float,
    limit_price: float,
    order_type: str = "gtc",
    expires_at: str | None = None,
) -> LimitOrder:
    """Create a new pending limit order."""
    normalized_expires = _normalize_timestamp(expires_at) if expires_at else None
    cursor = conn.execute(
        """\
        INSERT INTO limit_orders (
            market_slug, market_condition_id, outcome, side,
            amount, remaining_amount, limit_price, order_type, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (market_slug, market_condition_id, outcome, side,
         amount, amount, limit_price, order_type, normalized_expires),
    )
    conn.commit()
    return _get_order(conn, cursor.lastrowid)


def get_pending_orders(conn: sqlite3.Connection) -> list[LimitOrder]:
    """Return all open (pending or partially filled) limit orders."""
    rows = conn.execute(
        """\
        SELECT * FROM limit_orders
        WHERE status IN ('pending', 'partially_filled') ORDER BY id
        """
    ).fetchall()
    return [_row_to_order(r) for r in rows]


def get_reserved_buy_notional(conn: sqlite3.Connection) -> float:
    """Return the open buy orders' total remaining USD (the cash reserve).

    A resting buy holds ``remaining_amount`` against the account's cash. No
    separate reservation ledger is needed: cancel/expire/reject flip the
    status and fills shrink ``remaining_amount``, so each row simply leaves
    (or shrinks out of) this SUM as its lifecycle progresses.
    """
    row = conn.execute(
        """\
        SELECT COALESCE(SUM(remaining_amount), 0.0) AS reserved
        FROM limit_orders
        WHERE side = 'buy' AND status IN ('pending', 'partially_filled')
        """
    ).fetchone()
    return float(row["reserved"])


def get_reserved_sell_shares(
    conn: sqlite3.Connection,
    market_condition_id: str,
    outcome: str,
    *,
    exclude_order_id: int | None = None,
) -> float:
    """Return open sell orders' total remaining shares for one position."""
    if exclude_order_id is not None:
        row = conn.execute(
            """\
            SELECT COALESCE(SUM(remaining_amount), 0.0) AS reserved
            FROM limit_orders
            WHERE side = 'sell'
              AND market_condition_id = ?
              AND outcome = ?
              AND id != ?
              AND status IN ('pending', 'partially_filled')
            """,
            (market_condition_id, outcome, exclude_order_id),
        ).fetchone()
    else:
        row = conn.execute(
            """\
            SELECT COALESCE(SUM(remaining_amount), 0.0) AS reserved
            FROM limit_orders
            WHERE side = 'sell'
              AND market_condition_id = ?
              AND outcome = ?
              AND status IN ('pending', 'partially_filled')
            """,
            (market_condition_id, outcome),
        ).fetchone()
    return float(row["reserved"])


def get_order(conn: sqlite3.Connection, order_id: int) -> LimitOrder | None:
    """Return a specific order, or None."""
    return _get_order(conn, order_id)


def cancel_order(conn: sqlite3.Connection, order_id: int) -> LimitOrder | None:
    """Cancel an open order. Returns the updated order or None if not found."""
    order = _get_order(conn, order_id)
    if order is None or order.status not in ("pending", "partially_filled"):
        return None
    conn.execute(
        "UPDATE limit_orders SET status = 'cancelled' "
        "WHERE id = ? AND status IN ('pending', 'partially_filled')",
        (order_id,),
    )
    conn.commit()
    return _get_order(conn, order_id)


def cancel_all_orders(conn: sqlite3.Connection) -> list[LimitOrder]:
    """Cancel all open orders. Returns list of cancelled orders."""
    pending = get_pending_orders(conn)
    if not pending:
        return []
    conn.execute(
        "UPDATE limit_orders SET status = 'cancelled' "
        "WHERE status IN ('pending', 'partially_filled')"
    )
    conn.commit()
    return [replace(o, status="cancelled") for o in pending]


def cancel_orders_for_market(
    conn: sqlite3.Connection, condition_id: str, *, commit: bool = True,
) -> list[LimitOrder]:
    """Cancel every open order on one market. Returns the cancelled orders."""
    pending = [
        o for o in get_pending_orders(conn)
        if o.market_condition_id == condition_id
    ]
    if not pending:
        return []
    conn.execute(
        "UPDATE limit_orders SET status = 'cancelled' "
        "WHERE market_condition_id = ? "
        "AND status IN ('pending', 'partially_filled')",
        (condition_id,),
    )
    if commit:
        conn.commit()
    return [replace(o, status="cancelled") for o in pending]


def mark_filled(
    conn: sqlite3.Connection, order_id: int, *, commit: bool = True,
) -> LimitOrder:
    """Mark an order as filled. ``commit=False`` leaves the transaction open."""
    conn.execute(
        "UPDATE limit_orders SET status = 'filled', remaining_amount = 0, "
        "filled_at = datetime('now') WHERE id = ?",
        (order_id,),
    )
    if commit:
        conn.commit()
    return _get_order(conn, order_id)


def mark_partially_filled(
    conn: sqlite3.Connection, order_id: int, remaining_amount: float,
    *, commit: bool = True,
) -> LimitOrder:
    """Record a partial fill: the order stays open for remaining_amount."""
    conn.execute(
        "UPDATE limit_orders SET status = 'partially_filled', "
        "remaining_amount = ? WHERE id = ?",
        (remaining_amount, order_id),
    )
    if commit:
        conn.commit()
    return _get_order(conn, order_id)


def reject_order(conn: sqlite3.Connection, order_id: int) -> LimitOrder:
    """Mark an order as permanently rejected (unfillable)."""
    conn.execute(
        "UPDATE limit_orders SET status = 'rejected', remaining_amount = 0 WHERE id = ?",
        (order_id,),
    )
    conn.commit()
    return _get_order(conn, order_id)


def expire_orders(conn: sqlite3.Connection) -> list[LimitOrder]:
    """Expire all GTD orders past their expires_at. Returns expired orders."""
    now = _normalize_timestamp(datetime.now(timezone.utc).isoformat())
    rows = conn.execute(
        """\
        SELECT * FROM limit_orders
        WHERE status IN ('pending', 'partially_filled')
          AND order_type = 'gtd' AND expires_at <= ?
        """,
        (now,),
    ).fetchall()

    if rows:
        conn.execute(
            """\
            UPDATE limit_orders SET status = 'expired'
            WHERE status IN ('pending', 'partially_filled')
              AND order_type = 'gtd' AND expires_at <= ?
            """,
            (now,),
        )
        conn.commit()
        # Re-read ONLY the rows this UPDATE touched: the pre-UPDATE rows would
        # report a stale status, and re-reading by predicate would also drag in
        # every PREVIOUSLY expired GTD again (duplicate action=expired events
        # on every call — review finding).
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT * FROM limit_orders WHERE id IN ({placeholders})",
            ids,
        ).fetchall()

    return [_row_to_order(r) for r in rows]


def should_fill(order: LimitOrder, best_price: float) -> bool:
    """Check if a limit order should be filled at the given best price.

    Buy limit: fill when best_ask <= limit_price (can buy at or below target)
    Sell limit: fill when best_bid >= limit_price (can sell at or above target)
    """
    if order.side == "buy":
        return best_price <= order.limit_price
    else:  # sell
        return best_price >= order.limit_price


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _get_order(conn: sqlite3.Connection, order_id: int) -> LimitOrder | None:
    row = conn.execute(
        "SELECT * FROM limit_orders WHERE id = ?", (order_id,)
    ).fetchone()
    if row is None:
        return None
    return _row_to_order(row)


def _row_to_order(row: sqlite3.Row) -> LimitOrder:
    return LimitOrder(
        id=row["id"],
        market_slug=row["market_slug"],
        market_condition_id=row["market_condition_id"],
        outcome=row["outcome"],
        side=row["side"],
        amount=row["amount"],
        remaining_amount=row["remaining_amount"],
        limit_price=row["limit_price"],
        order_type=row["order_type"],
        expires_at=row["expires_at"],
        status=row["status"],
        created_at=row["created_at"],
        filled_at=row["filled_at"],
    )
