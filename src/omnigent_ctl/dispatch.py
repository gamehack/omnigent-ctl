"""Experimental directed dispatch core for Omnigent SDK 0.23.0.

Not wired into the public CLI. A trusted caller must supply a durable journal,
a narrowly scoped transport and independent authorization/cost verification.
No automatic retry, runner fallback, managed sandbox or model override.
"""
from __future__ import annotations

import asyncio
import re
import sqlite3
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Awaitable, Callable, Protocol

_ID = re.compile(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}|(?:host|ag|conv|item|msg)_[a-zA-Z0-9]{1,64})")


def safe_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


class DispatchError(Exception):
    """Fixed, non-sensitive diagnostic."""


@dataclass(frozen=True)
class Target:
    operation_id: str
    host_id: str
    agent_id: str
    harness: str
    model: str
    workspace: str

    def validate(self) -> None:
        if not all(safe_id(v) for v in (self.operation_id, self.host_id, self.agent_id)):
            raise DispatchError("invalid operation or target identifier")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", self.harness):
            raise DispatchError("invalid harness")
        if not isinstance(self.model, str) or not self.model.strip() or len(self.model) > 128:
            raise DispatchError("explicit model required")
        path = PurePosixPath(self.workspace)
        if not path.is_absolute() or ".." in path.parts or "\x00" in self.workspace:
            raise DispatchError("absolute POSIX workspace required")


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    stage: str
    session_id: str | None = None
    item_id: str | None = None


class Journal:
    """Write-ahead, single-operation claim.

    Supply a dedicated private SQLite connection with no other transaction in
    progress. Production must place it on durable storage, not ephemeral
    compute. Only synthetic or resource identifiers and stages are persisted;
    never prompts, credentials, runner IDs, or response bodies.
    A previously claimed operation cannot be replayed, even after a crash.
    """
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS dispatch_operations (
                operation_id TEXT PRIMARY KEY, stage TEXT NOT NULL,
                session_id TEXT, item_id TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS dispatch_session_reservations (
                session_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL UNIQUE
            )""")

    def reserve_session(self, receipt: Receipt) -> None:
        """Serialize turns for a session across controllers sharing this DB.

        Keep the reservation across ambiguous outcomes and process restarts.
        No time-based lease expiration may authorize a second send.
        """
        if receipt.stage != "created" or not safe_id(receipt.session_id):
            raise DispatchError("session reservation requires a created operation")
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO dispatch_session_reservations "
                "(session_id, operation_id) VALUES (?, ?)",
                (receipt.session_id, receipt.operation_id),
            )
            if cursor.rowcount != 1:
                raise DispatchError("session already reserved; reconcile without sending")

    def release_terminal(self, receipt: Receipt, evidence: dict[str, Any]) -> None:
        """Trusted reconciliation caller only; not a user-supplied CLI flag.

        Require a terminal result for this exact acknowledged input. Unknown
        writes remain locked for manual, evidence-based reconciliation.
        """
        if (receipt.stage != "accepted" or not receipt.item_id
                or evidence.get("completion_verified") is not True
                or evidence.get("status") not in ("completed", "failed", "cancelled", "incomplete")
                or evidence.get("session_id") != receipt.session_id
                or evidence.get("item_id") != receipt.item_id
                or not isinstance(evidence.get("response_id"), str)
                or self.get(receipt.operation_id) != receipt):
            raise DispatchError("terminal evidence does not match reserved operation")
        with self.db:
            cursor = self.db.execute(
                "DELETE FROM dispatch_session_reservations "
                "WHERE session_id=? AND operation_id=?",
                (receipt.session_id, receipt.operation_id),
            )
            if cursor.rowcount != 1:
                raise DispatchError("session reservation not found")

    def get(self, operation_id: str) -> Receipt | None:
        row = self.db.execute(
            "SELECT operation_id, stage, session_id, item_id "
            "FROM dispatch_operations WHERE operation_id=?", (operation_id,)
        ).fetchone()
        return Receipt(*row) if row else None

    def claim(self, operation_id: str) -> None:
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO dispatch_operations VALUES (?, 'claimed', NULL, NULL)",
                (operation_id,),
            )
            if cursor.rowcount != 1:
                raise DispatchError("operation already recorded; reconcile without replay")

    def advance(self, previous: Receipt, stage: str, *,
                session_id: str | None = None, item_id: str | None = None) -> Receipt:
        if session_id is not None and not safe_id(session_id):
            raise DispatchError("invalid session identifier")
        if item_id is not None and not safe_id(item_id):
            raise DispatchError("invalid input identifier")
        result = Receipt(previous.operation_id, stage,
                         session_id or previous.session_id, item_id or previous.item_id)
        with self.db:
            cursor = self.db.execute(
                "UPDATE dispatch_operations SET stage=?, session_id=?, item_id=? "
                "WHERE operation_id=? AND stage=?",
                (result.stage, result.session_id, result.item_id,
                 result.operation_id, previous.stage),
            )
            if cursor.rowcount != 1:
                raise DispatchError("operation state changed; reconcile without replay")
        return result


class Transport(Protocol):
    async def hosts(self) -> list[dict[str, Any]]: ...
    async def agents(self) -> list[Any]: ...
    async def create(self, target: Target) -> str: ...
    async def snapshot(self, session_id: str) -> dict[str, Any]: ...
    async def send(self, session_id: str, prompt: str) -> dict[str, Any]: ...


# Must be an independently implemented trusted policy, not a flag, model name,
# harness availability, or unchecked configuration supplied by a user.
Authorization = Callable[[Target, str], Awaitable[bool]]


class Engine:
    def __init__(self, transport: Transport, journal: Journal,
                 authorize: Authorization, *, timeout: float = 30,
                 ready_timeout: float = 60, poll_interval: float = 1):
        if not (0 < timeout <= 120 and 0 < ready_timeout <= 300 and 0 < poll_interval <= 10):
            raise ValueError("invalid timeout")
        self.transport = transport
        self.journal = journal
        self.authorize = authorize
        self.timeout = timeout
        self.ready_timeout = ready_timeout
        self.poll_interval = poll_interval

    async def _preflight(self, target: Target, phase: str) -> None:
        if await self.authorize(target, phase) is not True:
            raise DispatchError("target authorization or cost unverified")
        hosts = [h for h in await self.transport.hosts() if h.get("host_id") == target.host_id]
        if len(hosts) != 1:
            raise DispatchError("target host not uniquely identified")
        host = hosts[0]
        if host.get("status") != "online" or host.get("sandbox_provider") is not None:
            raise DispatchError("external target host not available")
        configured = host.get("configured_harnesses")
        if not isinstance(configured, dict) or configured.get(target.harness) is not True:
            raise DispatchError("target harness not configured")
        agents = [a for a in await self.transport.agents() if a.id == target.agent_id]
        if len(agents) != 1 or agents[0].harness != target.harness:
            raise DispatchError("target agent or harness mismatch")

    @staticmethod
    def _ready(target: Target, sid: str, snapshot: dict[str, Any]) -> bool:
        # No matching by display names and no resolving another runner.
        for key, expected in (("id", sid), ("host_id", target.host_id),
                              ("agent_id", target.agent_id), ("harness", target.harness),
                              ("llm_model", target.model)):
            if snapshot.get(key) != expected:
                raise DispatchError("session binding or model mismatch")
        if snapshot.get("archived") is not False:
            raise DispatchError("session archive state unverified")
        if snapshot.get("status") not in ("idle", "running", "waiting"):
            raise DispatchError("session state unverified")
        runner = snapshot.get("runner_id")
        return (snapshot.get("status") == "idle"
                and snapshot.get("host_online") is True
                and snapshot.get("runner_online") is True
                and isinstance(runner, str) and bool(runner.strip()))

    async def _wait_ready(self, target: Target, sid: str) -> None:
        async with asyncio.timeout(self.ready_timeout):
            while True:
                snap = await asyncio.wait_for(self.transport.snapshot(sid), self.timeout)
                if self._ready(target, sid, snap):
                    return
                await asyncio.sleep(self.poll_interval)

    async def dispatch(self, target: Target, prompt: str, *, execute: bool = False,
                       session_id: str | None = None) -> Receipt:
        """Create/send once, or continue an explicitly selected existing session.

        Accepted means the server acknowledged the input queue, not that the
        turn ran or completed. A timeout after a write begins is indeterminate;
        a new operation ID must NOT be generated to blindly repeat it.
        """
        target.validate()
        if execute is not True or not isinstance(prompt, str) or not prompt.strip():
            raise DispatchError("explicit execution intent and prompt required")
        if session_id is not None and not safe_id(session_id):
            raise DispatchError("invalid continuation session")
        if self.journal.get(target.operation_id) is not None:
            raise DispatchError("operation already recorded; reconcile without replay")
        async with asyncio.timeout(self.timeout):
            await self._preflight(target, "continue" if session_id else "create")
        self.journal.claim(target.operation_id)
        receipt = Receipt(target.operation_id, "claimed")

        if session_id is None:
            # Persist intent before the non-idempotent SDK call. The SDK can
            # wait much longer than our deadline for host launch.
            receipt = self.journal.advance(receipt, "creating")
            try:
                sid = await asyncio.wait_for(self.transport.create(target), self.timeout)
                if not safe_id(sid):
                    raise DispatchError("create returned unverified identity")
            except (Exception, asyncio.CancelledError):
                self.journal.advance(receipt, "unknown_create")
                raise DispatchError("create outcome unknown; reconcile without retry") from None
        else:
            sid = session_id

        receipt = self.journal.advance(receipt, "created", session_id=sid)
        try:
            self.journal.reserve_session(receipt)
            await self._wait_ready(target, sid)
            async with asyncio.timeout(self.timeout):
                await self._preflight(target, "send")
                # Repeat the binding/model/liveness check immediately before send.
                if not self._ready(target, sid, await self.transport.snapshot(sid)):
                    raise DispatchError("runner no longer ready")
        except (Exception, asyncio.CancelledError):
            self.journal.advance(receipt, "blocked")
            raise DispatchError("pre-send verification failed; reconcile session") from None

        receipt = self.journal.advance(receipt, "sending")
        try:
            ack = await asyncio.wait_for(self.transport.send(sid, prompt), self.timeout)
            item_id = safe_id(ack.get("item_id")) if isinstance(ack, dict) else None
            if not isinstance(ack, dict) or ack.get("queued") is not True or item_id is None:
                raise DispatchError("message acceptance unverified")
        except (Exception, asyncio.CancelledError):
            self.journal.advance(receipt, "unknown_send")
            raise DispatchError("message outcome unknown; reconcile without retry") from None
        return self.journal.advance(receipt, "accepted", item_id=item_id)


class SDKTransport:
    """Pinned SDK adapter. Requires separately audited client/write transport.

    Do not remove the existing CLI GET-only hook to use this adapter. The
    production authentication, request allowlist and cost policy are a separate
    integration gate; this class does not construct or authenticate a client.
    """
    def __init__(self, client: Any, server: str):
        self.client = client
        self.server = server

    async def hosts(self):
        return await self.client.list_hosts()

    async def agents(self):
        return await self.client.sessions.list_registered_agents()

    async def create(self, target: Target):
        result = await self.client.sessions.create_from_agent_id(
            target.agent_id, host_id=target.host_id, host_type="external",
            workspace=target.workspace,
        )
        return result.id

    async def snapshot(self, session_id: str):
        from .cli import _session_snapshot
        return await _session_snapshot(self.client, self.server, session_id)

    async def send(self, session_id: str, prompt: str):
        return await self.client.sessions.post_event(session_id, {
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": prompt}]},
        })

    async def watch(self, session_id: str, *, timeout: float = 30) -> dict[str, Any]:
        """Bounded, metadata-only SSE observation; no replay or success inference."""
        if not safe_id(session_id) or not 0 < timeout <= 120:
            raise DispatchError("invalid observation request")
        count = 0
        disconnected = False
        stream = None
        try:
            async with asyncio.timeout(timeout):
                stream = self.client.sessions.stream(session_id)
                async for _event in stream:
                    count += 1
        except (Exception, asyncio.CancelledError):
            disconnected = True
        finally:
            if stream is not None and hasattr(stream, "aclose"):
                try:
                    await asyncio.wait_for(stream.aclose(), timeout)
                except Exception:
                    disconnected = True
        from .cli import _session_metadata
        try:
            snapshot = await asyncio.wait_for(self.snapshot(session_id), timeout)
            metadata = _session_metadata(snapshot)
        except Exception:
            metadata = None
        return {"event_count": count, "disconnected": disconnected,
                "session": metadata, "completion_verified": False}
