"""Human approval: a signed, single-use token for exactly one set of changes.

A token names the change package, the fingerprint of its exact changes, the person who approved
and their role. It is signed (HMAC-SHA256), expires, and can be used once. Changing a single
character of the approved changes changes the fingerprint, so the token no longer fits.
Who may approve what follows the Change Management Policy (CM1 §2) and WORLD_SPEC §2.2.
"""

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from lh.core.settings import get_settings

APPROVERS = {  # role -> the employee who holds it
    "finance_controller": "EMP-1",
    "head_of_procurement": "EMP-7",
    "eng_owner_refund_service": "EMP-26",
    "eng_owner_procurement_service": "EMP-27",
    "support_lead": "EMP-4",
}


def required_role(file: str) -> str:
    """CM1 §2.1-2.2: which role must approve a production change to this configuration file."""
    if "procurement" in file:
        return "head_of_procurement"
    if "refund" in file:
        return "finance_controller"
    if "alerts" in file:
        return "eng_owner_refund_service"  # CM1 §2.3: monitoring belongs to the engineering owner
    raise ValueError(f"no approver is defined for {file}")


class ApprovalError(PermissionError):
    """The token is missing, forged, expired, used, or for different changes."""


@dataclass(frozen=True)
class Approval:
    token_id: str
    package_id: str
    fingerprint: str
    approver: str
    role: str
    expires: str


class ApprovalDesk:
    """Issues and checks tokens. Used tokens are remembered in a small database, across restarts."""

    def __init__(self, state_db: Path | None = None, secret: bytes | None = None):
        settings = get_settings()
        self.state_db = Path(state_db or settings.runs_dir / "state.db")
        self.state_db.parent.mkdir(parents=True, exist_ok=True)
        self.secret = secret or _secret(self.state_db.parent / "approval.key")
        with self._connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS used_tokens (token_id TEXT PRIMARY KEY, used_at TEXT)")

    def issue(self, package_id: str, fingerprint: str, approver: str, role: str, hours: int = 24) -> str:
        """Called when a human approves in the UI. The agent never calls this."""
        if APPROVERS.get(role) != approver:
            raise ApprovalError(f"{approver} does not hold the role {role}")
        expires = (datetime.now(UTC) + timedelta(hours=hours)).isoformat(timespec="seconds")
        approval = Approval(secrets.token_hex(8), package_id, fingerprint, approver, role, expires)
        body = base64.urlsafe_b64encode(json.dumps(asdict(approval)).encode()).decode()
        return f"{body}.{self._sign(body)}"

    def check(self, token: str, fingerprint: str, role: str) -> Approval:
        """Is this token a valid, unused approval of exactly these changes, by the right role?"""
        try:
            body, signature = token.rsplit(".", 1)
            approval = Approval(**json.loads(base64.urlsafe_b64decode(body)))
        except (ValueError, TypeError) as exc:
            raise ApprovalError("not a valid approval token") from exc
        if not hmac.compare_digest(signature, self._sign(body)):
            raise ApprovalError("the token's signature is wrong")
        if datetime.fromisoformat(approval.expires) < datetime.now(UTC):
            raise ApprovalError("the approval has expired")
        if approval.fingerprint != fingerprint:
            raise ApprovalError("the token approves different changes")
        if approval.role != role:
            raise ApprovalError(f"this change needs the {role}, not the {approval.role}")
        if self._is_used(approval.token_id):
            raise ApprovalError("the token has already been used")
        return approval

    def spend(self, approval: Approval) -> None:
        """Mark a token as used. Fails if someone else used it first."""
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO used_tokens VALUES (?, ?)",
                    (approval.token_id, datetime.now(UTC).isoformat()),
                )
        except sqlite3.IntegrityError as exc:
            raise ApprovalError("the token has already been used") from exc

    def _is_used(self, token_id: str) -> bool:
        with self._connect() as conn:
            return (
                conn.execute("SELECT 1 FROM used_tokens WHERE token_id = ?", (token_id,)).fetchone()
                is not None
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.state_db)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _sign(self, body: str) -> str:
        return hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()


def _secret(path: Path) -> bytes:
    """A random signing key, created once and kept next to the state database (git-ignored)."""
    if not path.exists():
        path.write_bytes(secrets.token_bytes(32))
    return path.read_bytes()
