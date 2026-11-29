"""Explicit one-shot write request gate for the experimental SDK adapter.

The public CLI remains read-only. This module does not attest billing, runner
binding atomicity, or deployment authorization. Only trusted integration code
may arm a write after those independent gates are satisfied.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import urlsplit

from .cli import _server_url, _installed_versions
from .dispatch import DispatchError, Target, safe_id, _SDKTransport


class WriteGate:
    def __init__(self, server: str):
        self.server = _server_url(server)
        u = urlsplit(self.server)
        if u.path:
            raise DispatchError("write transport requires an origin-only server URL")
        self.origin = (u.scheme, u.hostname, u.port or 443)
        self._armed: tuple[str, dict[str, Any]] | None = None

    def arm(self, path: str, body: dict[str, Any]) -> None:
        if self._armed is not None:
            raise DispatchError("write gate already armed")
        # Deep copy the expected body; mutable caller state cannot change it.
        self._armed = (path, json.loads(json.dumps(body)))

    def clear(self) -> None:
        self._armed = None

    async def __call__(self, request: Any) -> None:
        u = urlsplit(str(request.url))
        if (u.scheme, u.hostname, u.port or 443) != self.origin or u.username is not None:
            raise DispatchError("cross-origin request blocked")
        if request.method == "GET":
            return
        if request.method != "POST" or self._armed is None:
            raise DispatchError("unarmed write blocked")
        path, expected = self._armed
        # Consume the permit before validation; never replay a write, including
        # same-origin 307/308 redirects. The response hook also rejects redirects.
        self.clear()
        if u.path != path or u.query or u.fragment:
            raise DispatchError("unexpected write destination")
        try:
            actual = json.loads(request.content)
        except Exception:
            raise DispatchError("invalid write body") from None
        if actual != expected:
            raise DispatchError("unexpected write body")


async def reject_write_redirect(response: Any) -> None:
    if response.request.method != "GET" and 300 <= response.status_code < 400:
        raise DispatchError("write redirect blocked; reconcile outcome")


class _RestrictedSDKTransport(_SDKTransport):
    """Serial, one-per-operation write permits, no SDK replica routing.

    Construct through open_offline_transport for SDK protocol tests.
    """
    def __init__(self, client: Any, server: str, gate: WriteGate):
        super().__init__(client, server)
        self.gate = gate
        self._write_lock = asyncio.Lock()

    async def create(self, target: Target):
        target.validate()
        async with self._write_lock:
            self.gate.arm("/v1/sessions", {
                "agent_id": target.agent_id, "host_id": target.host_id,
                "workspace": target.workspace,
            })
            try:
                return await super().create(target)
            finally:
                self.gate.clear()

    async def send(self, session_id: str, prompt: str):
        if not safe_id(session_id) or not isinstance(prompt, str) or not prompt.strip():
            raise DispatchError("invalid message destination or prompt")
        async with self._write_lock:
            self.gate.arm(f"/v1/sessions/{session_id}/events", {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": prompt}]},
            })
            try:
                return await super().send(session_id, prompt)
            finally:
                self.gate.clear()


async def open_offline_transport(server: str, transport: Any = None, *, timeout: float = 30):
    """Use the actual SDK with a synthetic bearer and an in-process fixture."""
    import httpx
    from omnigent_client import OmnigentClient

    if type(transport) is not httpx.MockTransport:
        raise DispatchError("network writes are unavailable")
    if not 0 < timeout <= 120:
        raise DispatchError("invalid timeout")
    _installed_versions()
    gate = WriteGate(server)
    client = OmnigentClient(base_url=gate.server,
                            headers={"Authorization": "Bearer synthetic-fixture"},
                            timeout=timeout, request_hooks=[gate], transport=transport)
    try:
        client._http.event_hooks["response"].append(reject_write_redirect)
        async with asyncio.timeout(timeout):
            if (await client.info()).get("server_version") != "0.23.0":
                raise DispatchError("server version mismatch")
        return _RestrictedSDKTransport(client, gate.server, gate)
    except BaseException:
        try:
            await client.close()
        except Exception:
            pass
        raise
