"""Directed session dispatch using the existing Host launch protocol."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote


class DispatchError(Exception):
    """Fixed diagnostic for CLI output."""


def safe_id(value: Any) -> str | None:
    if (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value)
        and "runner_token_" not in value.lower()
        and not re.match(r"^(?:runner[_-]|sk[-_]|gh[pousr]_|github_pat_)", value, re.I)
    ):
        return value
    return None


def is_pending_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"pending_[a-f0-9]{32}", value) is not None


@dataclass(frozen=True)
class Target:
    operation_id: str
    host_id: str
    agent_id: str
    workspace: str | None = None

    def validate(self) -> None:
        if not all(safe_id(value) for value in (self.operation_id, self.host_id, self.agent_id)):
            raise DispatchError("invalid operation or target identifier")
        if self.workspace is not None:
            path = PurePosixPath(self.workspace)
            if not path.is_absolute() or ".." in path.parts or "\x00" in self.workspace:
                raise DispatchError("absolute POSIX workspace required")


async def target_harness(client: Any, host_id: str, agent_id: str, *, existing=None) -> str:
    from omnigent.harness_aliases import canonicalize_harness

    hosts = [host for host in await client.list_hosts() if host.get("host_id") == host_id]
    if len(hosts) != 1 or hosts[0].get("status") != "online":
        raise DispatchError("requested Host is unavailable or ambiguous")
    agents = [agent for agent in await client.sessions.list_registered_agents() if agent.id == agent_id]
    if not agents and existing:
        harness = existing
    elif len(agents) == 1 and isinstance(agents[0].harness, str):
        harness = canonicalize_harness(agents[0].harness)
        if existing is not None and existing != harness:
            raise DispatchError("Session Host, Agent, or harness binding mismatch")
    else:
        raise DispatchError("requested Agent or its harness is unavailable or ambiguous")
    configured = hosts[0].get("configured_harnesses")
    if not harness or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", harness) or not isinstance(configured, dict) or not any(
        isinstance(name, str) and canonicalize_harness(name) == harness and value is True
        for name, value in configured.items()
    ):
        raise DispatchError("Agent harness is unavailable on the requested Host")
    return harness


class SessionTransport:
    def __init__(self, client, server, gate=None):
        self.client = client
        self.server = server
        self.gate = gate

    async def create(self, target: Target) -> str | None:
        if self.gate is None:
            raise DispatchError("write transport unavailable")
        body = {"agent_id": target.agent_id, "host_id": target.host_id, "workspace": target.workspace}
        with self.gate.permit("/v1/sessions", body):
            # The default SDK mode targets an existing Host. Managed mode
            # provisions a new sandbox even when a requested host_id is set.
            session = await self.client.sessions.create_from_agent_id(
                target.agent_id, host_id=target.host_id, workspace=target.workspace,
            )
        return safe_id(session.id)

    async def snapshot(self, session_id: str) -> dict[str, Any]:
        from .cli import _session_metadata, _session_snapshot

        raw = await _session_snapshot(self.client, self.server, session_id)
        return {
            **_session_metadata(raw),
            **{key: raw.get(key) for key in ("host_id", "agent_id", "harness", "host_online")},
        }

    async def send(self, session_id: str, prompt: str) -> dict[str, Any]:
        if self.gate is None:
            raise DispatchError("write transport unavailable")
        event = {"type": "message", "data": {"role": "user", "content": [
            {"type": "input_text", "text": prompt},
        ]}}
        with self.gate.permit(f"/v1/sessions/{quote(session_id, safe='')}/events", event):
            return await self.client.sessions.post_event(session_id, event)

    async def watch(self, session_id: str, seconds: float) -> dict[str, Any]:
        count = 0
        end = "stream_closed"
        stream = self.client.sessions.stream(session_id)
        try:
            async with asyncio.timeout(seconds):
                async for _ in stream:
                    count += 1
        except TimeoutError:
            end = "watch_timeout"
        except Exception:
            end = "stream_unavailable"
        finally:
            await stream.aclose()
        try:
            async with asyncio.timeout(seconds):
                state = await self.snapshot(session_id)
        except Exception:
            state = None
        return {
            "session_id": session_id, "event_count": count, "observation_end": end,
            "session_status": state["status"] if state else None,
            "runner_ready": state["runner_ready"] if state else None,
            "completion_verified": False,
        }


def bound_harness(target: Target, sid: str, state: dict[str, Any]) -> str:
    from omnigent.harness_aliases import canonicalize_harness

    harness = state.get("harness")
    if (
        (state.get("session_id"), state.get("host_id"), state.get("agent_id"))
        != (sid, target.host_id, target.agent_id)
        or not isinstance(harness, str) or state.get("archived") is not False
    ):
        raise DispatchError("Session Host, Agent, or harness binding mismatch")
    canonical = canonicalize_harness(harness)
    if not canonical:
        raise DispatchError("Session harness is unavailable")
    return canonical


def check_binding(target: Target, sid: str, harness: str, state: dict[str, Any]) -> bool:
    if bound_harness(target, sid, state) != harness:
        raise DispatchError("Session Host, Agent, or harness binding mismatch")
    return (
        state.get("status") == "idle"
        and state.get("host_online") is True
        and state.get("runner_ready") is True
    )


class Engine:
    def __init__(self, transport, journal, timeout: float):
        self.transport = transport
        self.journal = journal
        self.timeout = timeout

    async def dispatch(self, target: Target, prompt: str, *, execute: bool, session_id=None):
        target.validate()
        if execute is not True or not prompt.strip():
            raise DispatchError("explicit execution intent and prompt required")
        if session_id is None and target.workspace is None:
            raise DispatchError("workspace required for a new Session")
        if session_id is not None and not safe_id(session_id):
            raise DispatchError("invalid Session identifier")
        op = target.operation_id
        if self.journal.get(op):
            raise DispatchError("operation already recorded; use dispatch status")
        async with asyncio.timeout(self.timeout):
            existing = None
            if session_id is not None:
                existing = bound_harness(target, session_id, await self.transport.snapshot(session_id))
            harness = await target_harness(
                self.transport.client, target.host_id, target.agent_id, existing=existing,
            )
        self.journal.claim(target, harness, session_id)
        if session_id is None:
            self.journal.advance(op, "claimed", "creating")
            try:
                async with asyncio.timeout(self.timeout):
                    session_id = await self.transport.create(target)
                if not session_id:
                    raise DispatchError("Session identity unverified")
            except (Exception, asyncio.CancelledError):
                return self.journal.advance(op, "creating", "unknown_create")
            self.journal.advance(op, "creating", "created", session_id=session_id)
        else:
            self.journal.advance(op, "claimed", "created")

        try:
            async with asyncio.timeout(self.timeout):
                while not check_binding(target, session_id, harness, await self.transport.snapshot(session_id)):
                    await asyncio.sleep(0.5)
            self.journal.begin_send(op, session_id)
        except (Exception, asyncio.CancelledError):
            return self.journal.advance(op, "created", "blocked")

        try:
            async with asyncio.timeout(self.timeout):
                ack = await self.transport.send(session_id, prompt)
            if ack.get("queued") is not True:
                raise DispatchError("message acknowledgement unverified")
            item_id = safe_id(ack.get("item_id"))
            pending_id = ack.get("pending_id")
            if item_id and not is_pending_id(item_id):
                return self.journal.advance(op, "sending", "accepted", item_id=item_id)
            if is_pending_id(pending_id):
                return self.journal.advance(op, "sending", "unverified", pending_id=pending_id)
        except (Exception, asyncio.CancelledError):
            return self.journal.advance(op, "sending", "unknown_send")
        return self.journal.advance(op, "sending", "unknown_send")
