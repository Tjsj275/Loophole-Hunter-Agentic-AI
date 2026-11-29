"""Shared fixtures for Voltaro's own regression tests (enterprise code)."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from services.db import connect, create_schema

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 11, 20, 10, 0, tzinfo=IST)

EMPLOYEES = [  # (id, dept, role, manager)
    ("EMP-1", "FIN", "finance_controller", None),
    ("EMP-2", "FIN", "refund_manager", "EMP-1"),
    ("EMP-5", "FIN", "support_agent", "EMP-1"),
    ("EMP-9", "OPS", "dept_head", None),
    ("EMP-10", "OPS", "team_lead", "EMP-9"),
    ("EMP-12", "OPS", "staff", "EMP-10"),
    ("EMP-13", "OPS", "staff", "EMP-10"),
]


@pytest.fixture
def config_dir() -> Path:
    """The configuration under test: $VOLTARO_CONFIG_DIR, or the production configs."""
    default = Path(__file__).resolve().parents[2] / "configs"
    return Path(os.environ.get("VOLTARO_CONFIG_DIR", default))


@pytest.fixture
def db():
    conn = connect(":memory:")
    create_schema(conn)
    for emp_id, dept, role, manager in EMPLOYEES:
        conn.execute("INSERT INTO employees VALUES (?, 'Test User', ?, ?, ?)", (emp_id, dept, role, manager))
    conn.executemany("INSERT INTO vendors VALUES (?, 'Test Vendor', 'IT hardware', 'V-NNNN')", [("VEN-1",)])
    conn.execute(
        "INSERT INTO delegations VALUES ('D-T', 'EMP-10', 'EMP-12', 'PO_L1', '2026-11-16', '2026-11-27')"
    )
    conn.execute(
        "INSERT INTO customers VALUES ('CUST-1', 'Test', 't@example.com', 'Delhi', ?)",
        ("2026-01-01T00:00:00+05:30",),
    )
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def make_order(db):
    """Create a delivered order for CUST-1 and return its id."""
    counter = iter(range(1, 1000))

    def make(rupees: int, days_since_delivery: int = 2) -> str:
        order_id = f"ORD-T{next(counter)}"
        delivered = NOW - timedelta(days=days_since_delivery)
        placed = delivered - timedelta(days=3)
        db.execute(
            "INSERT INTO orders VALUES (?, 'CUST-1', ?, ?, ?, 'DELIVERED', 'Test item')",
            (
                order_id,
                placed.isoformat(timespec="seconds"),
                delivered.isoformat(timespec="seconds"),
                rupees * 100,
            ),
        )
        db.commit()
        return order_id

    return make
