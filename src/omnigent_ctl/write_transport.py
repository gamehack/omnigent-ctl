"""Explicit one-shot write request gate for the experimental SDK adapter.

The public CLI remains read-only. This module does not attest billing, runner
binding atomicity, or deployment authorization. Only trusted integration code
may arm a write after those independent gates are satisfied.
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from .cli import _server_url, _installed_versions
from .dispatch import DispatchError, Target, safe_id, SDKTransport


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


class RestrictedSDKTransport(SDKTransport):
    """Serial, one-per-operation write permits, no SDK replica routing.

    Construct through open_restricted only after independent policy review.
    A server-side binding lock remains a live-integration prerequisite.
    """
    def __init__(self, client: Any, server: str, gate: WriteGate):
        super().__init__(client, server)
        self.gate = gate

    async def create(self, target: Target):
        target.validate()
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
        self.gate.arm(f"/v1/sessions/{session_id}/events", {
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": prompt}]},
        })
        try:
            return await super().send(session_id, prompt)
        finally:
            self.gate.clear()


async def open_restricted(server: str, token: str, *, timeout: float = 30):
    """Separate experimental client; caller owns closing its SDK client.

    Static bearer only, no secret logging or implicit auth lookup, no redirects
    on writes, no retry transport. Deliberately not exposed by the CLI.
    """
    if not isinstance(token, str) or not token or not token.isascii() or any(
        ord(c) < 33 or ord(c) == 127 for c in token
    ):
        raise DispatchError("authentication unavailable")
    if not 0 < timeout <= 120:
        raise DispatchError("invalid timeout")
    _installed_versions()
    gate = WriteGate(server)
    from omnigent_client import OmnigentClient
    client = OmnigentClient(base_url=gate.server,
                            headers={"Authorization": f"Bearer {token}"},
                            timeout=timeout, request_hooks=[gate])
    try:
        client._http.event_hooks["response"].append(reject_write_redirect)
        async with __import__("asyncio").timeout(timeout):
            if (await client.info()).get("server_version") != "0.23.0":
                raise DispatchError("server version mismatch")
        return RestrictedSDKTransport(client, gate.server, gate)
    except BaseException:
        try:
            await client.close()
        except Exception:
            pass
        raise
