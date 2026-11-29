"""Read-only Omnigent control commands."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import logging
import os
import re
import sys
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from . import __version__

SDK_VERSION = "0.23.0"
_ID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})", re.I)
_SESSION_STATUS = ("idle", "running", "waiting", "failed")
_HARNESS_STATUS = {
    "needs-auth": "needs-auth",
    "binary-missing": "binary-missing",
}


class CtlError(Exception):
    """A fixed message suitable for JSON stderr."""


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse's default message can echo command-line secrets and paths.
        self.exit(2, '{"error": "invalid arguments (see --help)"}\n')


def _server_url(value: str | None) -> str:
    if not value:
        raise CtlError("set --server or OMNIGENT_CTL_SERVER")
    try:
        url = urlsplit(value)
        valid = (
            url.scheme == "https"
            and url.hostname
            and url.username is None
            and (url.port is None or url.port > 0)
            and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
            and not any(c in value for c in "\\?#")
            and "%" not in url.netloc
        )
    except ValueError:
        valid = False
    if not valid:
        raise CtlError("server must be an HTTPS URL without credentials, query or fragment")
    return value.rstrip("/")


def _installed_versions() -> dict[str, str]:
    versions = {}
    for package in ("omnigent", "omnigent-client"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            raise CtlError("install omnigent and omnigent-client 0.23.0") from None
    if any(version != SDK_VERSION for version in versions.values()):
        raise CtlError("local Omnigent CLI or SDK version mismatch")
    return versions


async def _only_get(request: Any) -> None:
    if request.method != "GET":
        raise CtlError("non-GET request blocked")


def _open_client(server: str, loader: str, timeout: float) -> Any:
    if loader == "cli":
        # Internal CLI API. Its SDK factory also performs replica routing
        # and can replay a request, so use the plain SDK with this token.
        from omnigent.cli_auth import load_token

        token = load_token(server)
    else:
        token = os.getenv("OMNIGENT_CTL_TOKEN")
    if not token or not token.isascii() or any(
        ord(c) < 33 or ord(c) == 127 for c in token
    ):
        raise CtlError("authentication unavailable for the selected server")

    from omnigent_client import OmnigentClient

    return OmnigentClient(
        base_url=server,
        headers={"Authorization": f"Bearer {token}"},
        timeout=timeout,
        request_hooks=[_only_get],
    )


def _allowed(value: Any, values: tuple[str, ...]) -> str:
    return value if isinstance(value, str) and value in values else "unknown"


def _public_identifier(value: Any, prefix: str) -> str | None:
    if isinstance(value, str):
        suffix = value.removeprefix(prefix)
        if _ID.fullmatch(suffix) or (
            suffix != value and re.fullmatch(r"[A-Za-z0-9]{1,40}", suffix)
        ):
            return value
    return None


def _harness_name(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,39}", value):
        return value
    return None


def _harness_status(value: Any) -> str:
    if value is True:
        return "configured"
    if value is False:
        return "unavailable"
    return _HARNESS_STATUS.get(value, "unknown") if isinstance(value, str) else "unknown"


async def cmd_hosts(client: Any, _args: argparse.Namespace) -> dict[str, Any]:
    output = []
    for host in await client.list_hosts():
        configured = host.get("configured_harnesses")
        harnesses = configured if isinstance(configured, dict) else {}
        output.append({
            "host_id": _public_identifier(host.get("host_id"), "host_"),
            "status": _allowed(host.get("status"), ("online", "offline")),
            "harnesses": {
                name: _harness_status(value)
                for name, value in harnesses.items()
                if _harness_name(name) is not None
            },
        })
    return {"hosts": output, "count": len(output)}


async def cmd_agents(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    # The SDK walks and deduplicates the catalog. Its API has no count limit.
    agents = (await client.sessions.list_registered_agents())[:args.limit]
    output = [
        {
            "agent_id": _public_identifier(agent.id, "ag_"),
            "harness": _harness_name(agent.harness),
            "source": _allowed(agent.source, ("server", "user")),
        }
        for agent in agents
    ]
    return {"agents": output, "count": len(output)}


async def _session_json(client: Any, url: str, params: dict[str, Any]) -> dict[str, Any]:
    # In 0.23.0 the typed SDK drops pagination metadata and runner liveness.
    # Reuse its configured HTTP client for these two GET endpoints.
    response = await client._http.get(url, params=params)
    status = response.status_code
    if status in (401, 403):
        raise CtlError("authentication failed or access denied")
    if status == 404:
        raise CtlError("session or cursor not found")
    if status != 400 and not 200 <= status < 300:
        raise CtlError("server request failed")
    data = response.json()
    if status == 400:
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict) and error.get("code") == "stale_cursor":
            raise CtlError("session cursor expired")
        raise CtlError("server rejected session request")
    if not isinstance(data, dict):
        raise CtlError("unexpected session response")
    return data


def _runner_ready(session: dict[str, Any]) -> bool | None:
    online = session.get("runner_online")
    runner = session.get("runner_id")
    if not isinstance(runner, str) or not runner.strip():
        return False if online is False else None
    return online if type(online) is bool else None


def _session_metadata(session: dict[str, Any]) -> dict[str, Any]:
    created_at = session.get("created_at")
    updated_at = session.get("updated_at")
    archived = session.get("archived")
    return {
        "session_id": _public_identifier(session.get("id"), "conv_"),
        "status": _allowed(session.get("status"), _SESSION_STATUS),
        "created_at": created_at if type(created_at) is int else None,
        "updated_at": updated_at if type(updated_at) is int else None,
        "archived": archived if type(archived) is bool else None,
        "runner_ready": _runner_ready(session),
    }


async def cmd_sessions(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    params = {
        "limit": args.limit,
        "after": args.after,
        "before": args.before,
        "agent_id": args.agent_id,
        "agent_name": args.agent_name,
        "order": args.order,
        "sort_by": args.sort_by,
        "include_archived": args.include_archived,
        "visibility": args.visibility,
        "kind": args.kind,
    }
    page = await _session_json(
        client, f"{args.server}/v1/sessions",
        {key: value for key, value in params.items() if value is not None},
    )
    rows = page.get("data")
    has_more = page.get("has_more")
    if (
        not isinstance(rows, list)
        or len(rows) > args.limit
        or any(not isinstance(row, dict) for row in rows)
        or type(has_more) is not bool
    ):
        raise CtlError("invalid session page")
    return {
        "sessions": [_session_metadata(row) for row in rows],
        "count": len(rows),
        "first_id": _public_identifier(page.get("first_id"), "conv_"),
        "last_id": _public_identifier(page.get("last_id"), "conv_"),
        "has_more": has_more,
    }


async def _session_snapshot(client: Any, server: str, session_id: str) -> dict[str, Any]:
    from omnigent_client._http import session_url

    session = await _session_json(
        client,
        session_url(server, session_id),
        {
            "include_items": False,
            "include_liveness": True,
            "include_live_status": False,
            "include_usage": False,
        },
    )
    if session.get("id") != session_id:
        raise CtlError("session response has an unexpected identity")
    return session


async def cmd_session_get(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    return _session_metadata(await _session_snapshot(client, args.server, args.session_id))


async def cmd_result(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    from hashlib import sha256
    from .reconcile import reconcile

    result = await reconcile(client, args.session_id, args.item_id,
                             limit=args.limit, max_pages=args.max_pages,
                             timeout=args.timeout)
    for key in ("session_id", "item_id", "response_id"):
        value = result[key]
        if value is not None:
            result[key] = "sha256:" + sha256(value.encode()).hexdigest()[:12]
    return result


async def cmd_plan(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    hosts = [host for host in await client.list_hosts() if host.get("host_id") == args.host_id]
    if len(hosts) != 1:
        raise CtlError("requested host could not be uniquely identified")
    host = hosts[0]
    if host.get("status") != "online":
        raise CtlError("requested host is offline or its status is unknown")

    agents = [
        agent for agent in await client.sessions.list_registered_agents()
        if agent.id == args.agent_id
    ]
    if len(agents) != 1:
        raise CtlError("requested agent could not be uniquely identified")
    harness = agents[0].harness
    if not isinstance(harness, str) or not harness or (
        args.harness is not None and args.harness != harness
    ):
        raise CtlError("requested harness does not match the agent")
    configured = host.get("configured_harnesses")
    if not isinstance(configured, dict) or configured.get(harness) is not True:
        raise CtlError("agent harness is unavailable on the requested host")

    binding_matches = runner_ready = None
    if args.session_id is not None:
        session = await _session_snapshot(client, args.server, args.session_id)
        if (
            session.get("host_id") != args.host_id
            or session.get("agent_id") != args.agent_id
            or session.get("harness") != harness
        ):
            raise CtlError("existing session binding does not match the requested target")
        binding_matches = True
        runner_ready = _runner_ready(session)
        if session.get("host_online") is not True or runner_ready is not True:
            raise CtlError("existing session runner is offline or unverified")

    return {
        "plan": {
            "host_status": "online",
            "harness_configured": True,
            "existing_binding_matches": binding_matches,
            "runner_ready": runner_ready,
            "model_requested": args.model is not None,
            "model_cost_confirmed": False,
            "event_protocol_verified": False,
            "dry_run": True,
            "will_create_session": False,
        },
    }


def _page_limit(value: str) -> int:
    limit = int(value)
    if not 1 <= limit <= 1000:
        raise argparse.ArgumentTypeError("limit must be between 1 and 1000")
    return limit


def _request_timeout(value: str) -> float:
    seconds = float(value)
    if not 0 < seconds <= 120:
        raise argparse.ArgumentTypeError("timeout must be greater than 0 and at most 120")
    return seconds


def _opaque_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) or value.lower().startswith("runner_token_"):
        raise argparse.ArgumentTypeError("invalid resource identifier")
    return value


def _build_parser() -> Parser:
    parser = Parser(
        prog="omnigent-ctl",
        description="Read-only controls for Omnigent 0.23.0.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--server", help="HTTPS server URL (or OMNIGENT_CTL_SERVER)")
    parser.add_argument("--auth-loader", choices=("env", "cli"), default="env")
    parser.add_argument("--timeout", type=_request_timeout, default=15.0, help="seconds")
    commands = parser.add_subparsers(dest="command", required=True)

    hosts = commands.add_parser("hosts", help="List host status and configured harnesses")
    hosts.set_defaults(handler=cmd_hosts)

    agents = commands.add_parser("agents", help="List registered agents")
    agents.add_argument("--limit", type=_page_limit, default=20, help="maximum rows (1–1000)")
    agents.set_defaults(handler=cmd_agents)

    sessions = commands.add_parser("sessions", help="List one page of session metadata")
    sessions.add_argument("--limit", type=_page_limit, default=20, help="page size (1–1000)")
    cursor = sessions.add_mutually_exclusive_group()
    cursor.add_argument("--after", type=_opaque_id)
    cursor.add_argument("--before", type=_opaque_id)
    sessions.add_argument("--agent-id", type=_opaque_id)
    sessions.add_argument("--agent-name")
    sessions.add_argument("--order", choices=("asc", "desc"), default="desc")
    sessions.add_argument("--sort-by", choices=("created_at", "updated_at"), default="created_at")
    sessions.add_argument("--include-archived", action="store_true")
    sessions.add_argument("--visibility", choices=("all", "mine", "shared", "archived"), default="all")
    sessions.add_argument("--kind", choices=("default", "sub_agent", "any"))
    sessions.set_defaults(handler=cmd_sessions)

    session = commands.add_parser("session", help="Get session metadata and runner liveness")
    session.add_argument("session_id", type=_opaque_id)
    session.set_defaults(handler=cmd_session_get)

    result = commands.add_parser("result", help="Reconcile an exact input item using persisted history")
    result.add_argument("--allow-history", action="store_true",
                        help="allow fetching persisted history including item bodies")
    result.add_argument("--session-id", type=_opaque_id, required=True)
    result.add_argument("--item-id", type=_opaque_id, required=True)
    result.add_argument("--limit", type=_page_limit, default=100)
    result.add_argument("--max-pages", type=int, choices=range(1, 101), default=20,
                        metavar="1-100")
    result.set_defaults(handler=cmd_result)

    plan = commands.add_parser("plan", help="Inspect a target using read-only requests")
    plan.add_argument("--session-id", type=_opaque_id, help="check the binding of an existing session")
    plan.set_defaults(handler=cmd_plan)

    run = commands.add_parser("run", aliases=["dispatch"], help="Experimental remote write (disabled)")
    run.add_argument("--execute", action="store_true", help="declare write intent")
    for command in (plan, run):
        command.add_argument("--host-id", type=_opaque_id, required=True)
        command.add_argument("--agent-id", type=_opaque_id, required=True)
        command.add_argument("--workspace", required=True)
        command.add_argument("--harness")
        command.add_argument("--model")
    return parser


async def _amain(args: argparse.Namespace) -> dict[str, Any]:
    if args.command in ("run", "dispatch"):
        if not args.execute:
            raise CtlError("experimental remote write requires --execute")
        raise CtlError("experimental remote write disabled (cost, binding and event protocol unverified)")

    if args.command == "result" and not args.allow_history:
        raise CtlError("result requires explicit history access (--allow-history)")

    args.server = _server_url(args.server if args.server is not None else os.getenv("OMNIGENT_CTL_SERVER"))
    if args.command == "plan" and not PurePosixPath(args.workspace).is_absolute():
        raise CtlError("workspace must be an absolute POSIX path")

    _installed_versions()
    client = _open_client(args.server, args.auth_loader, args.timeout)
    try:
        async with asyncio.timeout(args.timeout):
            info = await client.info()
            if info.get("server_version") != SDK_VERSION:
                raise CtlError("Omnigent server version mismatch")
            return await args.handler(client, args)
    finally:
        # A close failure should not replace an authentication or timeout error.
        try:
            await client.close()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    previous_log_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        print(json.dumps(asyncio.run(_amain(args))))
        return 0
    except CtlError as exc:
        message = str(exc)
    except TimeoutError:
        message = "request timed out"
    except KeyboardInterrupt:
        message = "request interrupted"
    except Exception as exc:
        # Never render a raw SDK or transport exception.
        status = getattr(exc, "status_code", None)
        if status in (401, 403):
            message = "authentication failed or access denied"
        elif status == 404:
            message = "requested resource not found"
        else:
            message = "request failed"
    finally:
        logging.disable(previous_log_level)

    print(json.dumps({"error": message}), file=sys.stderr)
    return 1
