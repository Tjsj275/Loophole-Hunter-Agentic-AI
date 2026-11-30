"""The sandbox: a private, throw-away copy of Voltaro to experiment on (WORLD_SPEC §12).

Each sandbox gets its own in-memory copy of the database, its own configuration folder (the
world state under test) and its own simulated clock. Nothing it does can reach the real
world files. Voltaro's real services run inside it, so behaviour is the company's own.
"""

import hashlib
import importlib
import importlib.util
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType

from lh.core.settings import get_settings

_SERVICE_MODULES = ("db", "rule_engine", "refund_service", "refund_backoffice", "procurement_service")


def load_enterprise(repo_dir: Path) -> ModuleType:
    """Import Voltaro's `services` package from a folder, under a name unique to its contents.

    A patched copy of the code therefore loads next to the original instead of replacing it.
    """
    package_dir = Path(repo_dir) / "services"
    digest = hashlib.sha256()
    for file in sorted(package_dir.glob("*.py")) + [package_dir / "schema.sql"]:
        digest.update(file.name.encode() + file.read_bytes())
    name = f"voltaro_{digest.hexdigest()[:16]}"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, package_dir / "__init__.py", submodule_search_locations=[str(package_dir)]
        )
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
            for part in _SERVICE_MODULES:
                importlib.import_module(f"{name}.{part}")
        except BaseException:
            del sys.modules[name]  # a broken copy must fail every time, not only the first
            raise
    return sys.modules[name]


class Sandbox:
    """One isolated copy of the company in one world state."""

    def __init__(
        self,
        db_path: Path | None = None,
        config_dir: Path | None = None,
        repo_dir: Path | None = None,
        now: datetime | None = None,
    ):
        settings = get_settings()
        self._db_path = Path(db_path or settings.enterprise_db).resolve()
        if not self._db_path.exists():
            raise FileNotFoundError(f"{self._db_path} not found; run: python tools/generate_world.py")
        config_dir = Path(config_dir or settings.world_dir / "configs")
        voltaro = load_enterprise(repo_dir or settings.world_dir / "enterprise_repo")

        self.conn = voltaro.db.connect(":memory:")
        self._start = now or settings.world_now
        self.reset()
        self.refunds = voltaro.refund_service.RefundService(self.conn, config_dir)
        self.back_office = voltaro.refund_backoffice.RefundBackOffice(self.conn, config_dir)
        self.purchasing = voltaro.procurement_service.ProcurementService(self.conn, config_dir)

    def reset(self) -> None:
        """Back to the starting point: a fresh copy of the company and the clock at the start."""
        self.conn.rollback()
        # opened read-only: the original is never touched
        source = sqlite3.connect(f"{self._db_path.as_uri()}?mode=ro", uri=True)
        source.backup(self.conn)
        source.close()
        self.now = self._start
        self._created = 0

    def tick(self) -> datetime:
        """Each action happens one second after the previous one, so events have a strict order."""
        self.now += timedelta(seconds=1)
        return self.now

    def advance(self, days: int) -> None:
        self.now += timedelta(days=days)

    def create_customer(self) -> str:
        customer_id = self._new_id("CUST")
        with self.conn:
            self.conn.execute(
                "INSERT INTO customers VALUES (?, 'Sandbox customer', ?, 'Delhi', ?)",
                (customer_id, f"{customer_id.lower()}@example.com", self._stamp()),
            )
        return customer_id

    def create_order(self, customer_id: str, paid_paise: int, method: str) -> str:
        """An order placed, paid and delivered at the current sandbox time (WORLD_SPEC §12.1)."""
        return self.insert_order(customer_id, paid_paise, method, self._stamp(), self._stamp())

    def insert_order(
        self, customer_id: str, paid_paise: int, method: str, placed_at: str, delivered_at: str
    ) -> str:
        """Set-up only (§12.2), never an attacker action: an order with any dates."""
        order_id = self._new_id("ORD")
        with self.conn:
            self.conn.execute(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, 'DELIVERED', 'Sandbox order')",
                (order_id, customer_id, placed_at, delivered_at, paid_paise),
            )
            self.conn.execute(
                "INSERT INTO payments VALUES (?, ?, ?, ?, ?, 'SANDBOX')",
                (f"PAY-{order_id}", order_id, method, paid_paise, placed_at),
            )
        return order_id

    def owner_of(self, order_id: str) -> str | None:
        row = self.conn.execute("SELECT customer_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return row["customer_id"] if row else None

    def customer_exists(self, customer_id: str) -> bool:
        sql = "SELECT 1 FROM customers WHERE customer_id = ?"
        return self.conn.execute(sql, (customer_id,)).fetchone() is not None

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def _stamp(self) -> str:
        return self.now.isoformat(timespec="seconds")

    def _new_id(self, prefix: str) -> str:
        self._created += 1
        return f"{prefix}-SBX{self._created}"
