from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from threading import RLock

from sqlalchemy import text


@dataclass
class KillSwitch:
    """Emergency stop for PAPER entries.

    With a session_factory, state is persisted in SQLite and database errors fail
    closed. Without one, this remains an in-memory switch for isolated unit tests.
    Production PaperExecutionEngine instances always supply their DB session factory.
    """

    enabled: bool = False
    reason: str = ""
    session_factory: object | None = None

    def __post_init__(self) -> None:
        self._lock = RLock()

    @property
    def persistent(self) -> bool:
        return self.session_factory is not None

    def trip(self, reason: str) -> None:
        clean_reason = str(reason).strip() or "Emergency stop activated"
        if self.persistent:
            with self.session_factory.begin() as session:
                result = session.execute(
                    text(
                        "UPDATE paper_emergency_stop_state "
                        "SET enabled = 1, reason = :reason, updated_at = :updated_at "
                        "WHERE id = 1"
                    ),
                    {"reason": clean_reason, "updated_at": datetime.now(timezone.utc)},
                )
                if result.rowcount != 1:
                    raise EmergencyStopStateUnavailable(
                        "Emergency-stop state row is missing; refusing to assume a safe state"
                    )
            return
        with self._lock:
            self.enabled = True
            self.reason = clean_reason

    def reset(self) -> None:
        """Explicitly clear the stop. Never called automatically during startup."""
        if self.persistent:
            with self.session_factory.begin() as session:
                result = session.execute(
                    text(
                        "UPDATE paper_emergency_stop_state "
                        "SET enabled = 0, reason = '', updated_at = :updated_at "
                        "WHERE id = 1"
                    ),
                    {"updated_at": datetime.now(timezone.utc)},
                )
                if result.rowcount != 1:
                    raise EmergencyStopStateUnavailable(
                        "Emergency-stop state row is missing; cannot safely reset"
                    )
            return
        with self._lock:
            self.enabled = False
            self.reason = ""

    def permits_new_trade(self) -> bool:
        if self.persistent:
            try:
                with self.session_factory() as session:
                    row = session.execute(
                        text(
                            "SELECT enabled, reason FROM paper_emergency_stop_state "
                            "WHERE id = 1"
                        )
                    ).first()
                return row is not None and not bool(row.enabled)
            except Exception:
                # A DB outage or unreadable state must never permit a new entry.
                return False
        with self._lock:
            return not self.enabled

    def require_new_trade_permitted(self, session=None) -> None:
        if self.persistent:
            try:
                if session is None:
                    with self.session_factory() as owned_session:
                        self._require_persistent_state(owned_session)
                else:
                    self._require_persistent_state(session)
            except EmergencyStopActive:
                raise
            except Exception as exc:
                raise EmergencyStopStateUnavailable(
                    "Cannot verify persistent emergency-stop state; new PAPER entries are blocked"
                ) from exc
            return

        with self._lock:
            if self.enabled:
                raise EmergencyStopActive(
                    "Emergency stop is active; new PAPER entries are blocked"
                    + (f": {self.reason}" if self.reason else "")
                )

    @staticmethod
    def _require_persistent_state(session) -> None:
        # Acquire the SQLite write reservation before reading. This serializes
        # entry authorization against trip/reset writes in other processes.
        result = session.execute(text(
            "UPDATE paper_emergency_stop_state "
            "SET updated_at = updated_at WHERE id = 1"
        ))
        if result.rowcount != 1:
            raise EmergencyStopStateUnavailable(
                "Persistent emergency-stop record is missing; new PAPER entries are blocked"
            )
        row = session.execute(text(
            "SELECT enabled, reason FROM paper_emergency_stop_state WHERE id = 1"
        )).first()
        if row is None:
            raise EmergencyStopStateUnavailable(
                "Persistent emergency-stop record is missing; new PAPER entries are blocked"
            )
        if bool(row.enabled):
            reason = row.reason or ""
            raise EmergencyStopActive(
                "Emergency stop is active; new PAPER entries are blocked"
                + (f": {reason}" if reason else "")
            )


class EmergencyStopActive(RuntimeError):
    """Raised when a new PAPER entry is attempted while the kill switch is tripped."""


class EmergencyStopStateUnavailable(RuntimeError):
    """Raised when persistent emergency-stop state cannot be safely verified."""
