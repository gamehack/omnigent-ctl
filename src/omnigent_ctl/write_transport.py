"""Exact, single-use HTTP permits for Omnigent SDK writes."""

from __future__ import annotations

from contextlib import contextmanager
import json
from urllib.parse import urlsplit

from .dispatch import DispatchError


class WriteGate:
    def __init__(self, server):
        url = urlsplit(server)
        self.origin = (url.scheme, url.hostname, url.port or 443)
        self.prefix = url.path
        self.armed = None

    @contextmanager
    def permit(self, path, body):
        if self.armed is not None:
            raise DispatchError("write permit already active")
        self.armed = (self.prefix + path, json.dumps(body, sort_keys=True))
        try:
            yield
        finally:
            self.armed = None

    async def __call__(self, request):
        url = urlsplit(str(request.url))
        if (url.scheme, url.hostname, url.port or 443) != self.origin or url.username is not None:
            raise DispatchError("cross-origin request blocked")
        if request.method == "GET":
            return
        permit, self.armed = self.armed, None
        if request.method != "POST" or permit is None:
            raise DispatchError("unarmed write blocked")
        if url.path != permit[0] or url.query or url.fragment:
            raise DispatchError("unexpected write destination")
        try:
            body = json.dumps(json.loads(request.content), sort_keys=True)
        except (ValueError, TypeError):
            raise DispatchError("invalid write body") from None
        if body != permit[1]:
            raise DispatchError("unexpected write body")


async def reject_write_redirect(response):
    if response.request.method != "GET" and 300 <= response.status_code < 400:
        raise DispatchError("write redirect blocked; reconcile outcome")


def open_client(server, token, timeout, *, transport=None):
    import httpx
    from omnigent_client import OmnigentClient

    gate = WriteGate(server)
    if transport is None:
        transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
    client = OmnigentClient(
        server, headers={"Authorization": "Bearer " + token}, timeout=timeout,
        request_hooks=[gate], transport=transport,
    )
    client._http.event_hooks["response"].insert(0, reject_write_redirect)
    return client, gate
