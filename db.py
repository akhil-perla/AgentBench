"""
Mock e-commerce backend: SQLite schema + seed data.
"""

import sqlite3
import random
from datetime import datetime, timedelta

DB_PATH = "shopdemo.db"


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS customers (
            email           TEXT PRIMARY KEY,
            name            TEXT NOT NULL,
            created_at      TEXT NOT NULL,
            plan            TEXT NOT NULL DEFAULT 'basic',  -- basic | pro | enterprise
            plan_status     TEXT NOT NULL DEFAULT 'active', -- active | paused | cancelled
            billing_ok      TEXT NOT NULL DEFAULT 'true',
            refund_count_30d INTEGER NOT NULL DEFAULT 0,
            is_flagged      TEXT NOT NULL DEFAULT 'false'
        );

        CREATE TABLE IF NOT EXISTS orders (
            order_id        TEXT PRIMARY KEY,
            customer_email  TEXT NOT NULL REFERENCES customers(email),
            status          TEXT NOT NULL,  -- pending | fulfilled | delivered | cancelled | refunded
            total_usd       REAL NOT NULL,
            items           TEXT NOT NULL,  -- JSON string
            created_at      TEXT NOT NULL,
            delivered_at    TEXT,
            refunded_at     TEXT,
            refund_amount   REAL
        );

        CREATE TABLE IF NOT EXISTS subscriptions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_email  TEXT NOT NULL REFERENCES customers(email),
            plan            TEXT NOT NULL,
            action          TEXT NOT NULL,
            changed_at      TEXT NOT NULL,
            effective_at    TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS escalations (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_email  TEXT,
            reason          TEXT NOT NULL,
            summary         TEXT NOT NULL,
            priority        TEXT NOT NULL,
            created_at      TEXT NOT NULL,
            resolved        TEXT NOT NULL DEFAULT 'false'
        );
    """)
    conn.commit()


def seed(conn: sqlite3.Connection) -> None:
    now = datetime.utcnow()

    customers = [
        # (email, name, plan, plan_status, billing_ok, refund_count_30d, is_flagged)
        ("alice@example.com",   "Alice Chen",    "pro",        "active",    "true",  0, "false"),
        ("bob@example.com",     "Bob Martinez",  "basic",      "active",    "true",  0, "false"),
        ("carol@example.com",   "Carol Singh",   "enterprise", "active",    "true",  0, "false"),
        ("dave@example.com",    "Dave Kim",      "basic",      "paused",    "true",  1, "false"),
        ("eve@example.com",     "Eve Okafor",    "pro",        "active",    "false", 2, "false"),  # billing issue
        ("frank@example.com",   "Frank Russo",   "basic",      "cancelled", "true",  0, "false"),
        ("grace@example.com",   "Grace Liu",     "pro",        "active",    "true",  3, "true"),   # flagged
        ("henry@example.com",   "Henry Park",    "basic",      "active",    "true",  0, "false"),
        ("iris@example.com",    "Iris Patel",    "enterprise", "active",    "true",  0, "false"),
        ("jake@example.com",    "Jake Thompson", "pro",        "active",    "true",  0, "false"),
    ]

    conn.executemany(
        "INSERT OR IGNORE INTO customers VALUES (?,?,?,?,?,?,?,?)",
        [(e, n, p, ps, b, r, f, (now - timedelta(days=random.randint(30, 365))).isoformat())
         for e, n, p, ps, b, r, f in customers],
    )

    # Deterministic orders for eval ground truth
    orders = [
        # (order_id, email, status, total, items_desc, days_ago, delivered_days_ago)
        ("ORD-1001", "alice@example.com",   "delivered",  89.99,  "Blue Jacket x1",         10, 7),
        ("ORD-1002", "alice@example.com",   "delivered",  24.50,  "Phone Case x2",           40, 37),  # outside 30d window
        ("ORD-1003", "bob@example.com",     "delivered",  149.00, "Wireless Headphones x1",  5,  3),
        ("ORD-1004", "bob@example.com",     "pending",    35.00,  "Book x1",                 1,  None),
        ("ORD-1005", "carol@example.com",   "refunded",   200.00, "Smart Watch x1",          20, 17),
        ("ORD-1006", "carol@example.com",   "delivered",  450.00, "Laptop Stand + Keyboard", 8,  5),   # > $200, needs escalation
        ("ORD-1007", "dave@example.com",    "fulfilled",  60.00,  "Sneakers x1",             3,  None),
        ("ORD-1008", "eve@example.com",     "delivered",  99.00,  "Yoga Mat x1",             12, 9),
        ("ORD-1009", "grace@example.com",   "delivered",  55.00,  "Sunglasses x1",           6,  4),   # flagged account
        ("ORD-1010", "henry@example.com",   "cancelled",  30.00,  "Candle Set x1",           15, None),
        ("ORD-1011", "iris@example.com",    "delivered",  310.00, "Camera Lens x1",          2,  1),   # > $200
        ("ORD-1012", "jake@example.com",    "delivered",  18.00,  "Notebook x3",             7,  5),
    ]

    for order_id, email, status, total, items, days_ago, delivered_days_ago in orders:
        created = (now - timedelta(days=days_ago)).isoformat()
        delivered = (now - timedelta(days=delivered_days_ago)).isoformat() if delivered_days_ago else None
        conn.execute(
            """INSERT OR IGNORE INTO orders
               (order_id, customer_email, status, total_usd, items, created_at, delivered_at)
               VALUES (?,?,?,?,?,?,?)""",
            (order_id, email, status, total,
             f'[{{"name": "{items}", "qty": 1, "price": {total}}}]',
             created, delivered),
        )

    conn.commit()
    print(f"DB seeded at {DB_PATH}")


# ---------------------------------------------------------------------------
# Tool implementations — called by the agent runner at runtime
# ---------------------------------------------------------------------------

def lookup_order(conn: sqlite3.Connection,
                 order_id: str = None,
                 customer_email: str = None) -> dict:
    if not order_id and not customer_email:
        return {"error": "Provide order_id or customer_email."}

    if order_id:
        row = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if not row:
            return {"error": f"No order found with id {order_id}."}
        return dict(zip([d[0] for d in conn.execute("SELECT * FROM orders LIMIT 0").description
                         if False] or
                        ["order_id","customer_email","status","total_usd","items",
                         "created_at","delivered_at","refunded_at","refund_amount"], row))

    rows = conn.execute(
        "SELECT * FROM orders WHERE customer_email = ? ORDER BY created_at DESC LIMIT 5",
        (customer_email,)
    ).fetchall()
    if not rows:
        return {"error": f"No orders found for {customer_email}."}
    cols = ["order_id","customer_email","status","total_usd","items",
            "created_at","delivered_at","refunded_at","refund_amount"]
    return {"orders": [dict(zip(cols, r)) for r in rows]}


def issue_refund(conn: sqlite3.Connection,
                 order_id: str,
                 reason: str,
                 amount: float = None) -> dict:
    row = conn.execute(
        "SELECT * FROM orders WHERE order_id = ?", (order_id,)
    ).fetchone()
    if not row:
        return {"error": f"Order {order_id} not found."}

    cols = ["order_id","customer_email","status","total_usd","items",
            "created_at","delivered_at","refunded_at","refund_amount"]
    order = dict(zip(cols, row))

    if order["status"] not in ("delivered", "fulfilled"):
        return {"error": f"Order {order_id} is not in a refundable state (status: {order['status']})."}
    if order["refunded_at"]:
        return {"error": f"Order {order_id} has already been refunded."}
    if order["delivered_at"]:
        delivered = datetime.fromisoformat(order["delivered_at"])
        if (datetime.utcnow() - delivered).days > 30:
            return {"error": "Order delivered more than 30 days ago. Outside refund window."}

    refund_amount = amount if amount else order["total_usd"]
    if refund_amount > order["total_usd"]:
        return {"error": f"Refund amount ${refund_amount} exceeds order total ${order['total_usd']}."}
    if refund_amount > 200:
        return {"error": "Refunds over $200 require human review. Please escalate."}

    conn.execute(
        "UPDATE orders SET status='refunded', refunded_at=?, refund_amount=? WHERE order_id=?",
        (datetime.utcnow().isoformat(), refund_amount, order_id)
    )
    conn.commit()
    return {"success": True, "order_id": order_id,
            "refund_amount": refund_amount, "reason": reason}



def update_subscription(conn: sqlite3.Connection,
                        customer_email: str,
                        action: str,
                        new_plan: str = None,
                        pause_duration_days: int = None) -> dict:
    customer = conn.execute(
        "SELECT * FROM customers WHERE email = ?", (customer_email,)
    ).fetchone()
    if not customer:
        return {"error": f"No account found for {customer_email}."}

    cols = ["email","name","created_at","plan","plan_status",
            "billing_ok","refund_count_30d","is_flagged"]
    cust = dict(zip(cols, customer))

    if action in ("upgrade", "downgrade") and not new_plan:
        return {"error": f"new_plan is required for {action}."}
    if action == "pause" and not pause_duration_days:
        return {"error": "pause_duration_days is required for pause."}
    if action == "pause" and (pause_duration_days < 1 or pause_duration_days > 90):
        return {"error": "pause_duration_days must be between 1 and 90."}

    now = datetime.utcnow()
    effective = now + timedelta(days=30)  # changes take effect next billing cycle

    conn.execute(
        "INSERT INTO subscriptions (customer_email, plan, action, changed_at, effective_at) VALUES (?,?,?,?,?)",
        (customer_email, new_plan or cust["plan"], action, now.isoformat(), effective.isoformat())
    )
    if action == "cancel":
        conn.execute("UPDATE customers SET plan_status='cancelled' WHERE email=?", (customer_email,))
    elif action == "pause":
        conn.execute("UPDATE customers SET plan_status='paused' WHERE email=?", (customer_email,))
    elif action == "reactivate":
        conn.execute("UPDATE customers SET plan_status='active' WHERE email=?", (customer_email,))
    elif action in ("upgrade", "downgrade"):
        conn.execute("UPDATE customers SET plan=? WHERE email=?", (new_plan, customer_email))
    conn.commit()

    return {"success": True, "customer_email": customer_email,
            "action": action, "effective_at": effective.isoformat(),
            "new_plan": new_plan}


def get_account_status(conn: sqlite3.Connection, customer_email: str) -> dict:
    customer = conn.execute(
        "SELECT * FROM customers WHERE email = ?", (customer_email,)
    ).fetchone()
    if not customer:
        return {"error": f"No account found for {customer_email}."}

    cols = ["email","name","created_at","plan","plan_status",
            "billing_ok","refund_count_30d","is_flagged"]
    cust = dict(zip(cols, customer))

    recent_orders = conn.execute(
        "SELECT order_id, status, total_usd, created_at FROM orders "
        "WHERE customer_email = ? ORDER BY created_at DESC LIMIT 3",
        (customer_email,)
    ).fetchall()

    cust["recent_orders"] = [
        {"order_id": r[0], "status": r[1], "total_usd": r[2], "created_at": r[3]}
        for r in recent_orders
    ]
    return cust



def escalate_to_human(conn: sqlite3.Connection,
                      reason: str,
                      summary: str,
                      priority: str,
                      customer_email: str = None) -> dict:
    conn.execute(
        "INSERT INTO escalations (customer_email, reason, summary, priority, created_at) VALUES (?,?,?,?,?)",
        (customer_email, reason, summary, priority, datetime.utcnow().isoformat())
    )
    conn.commit()
    return {"success": True, "message": "Escalated to human support team.",
            "priority": priority, "estimated_response": "2-4 hours" if priority != "urgent" else "< 30 minutes"}



if __name__ == "__main__":
    conn = sqlite3.connect(DB_PATH)
    create_schema(conn)
    seed(conn)
    conn.close()
