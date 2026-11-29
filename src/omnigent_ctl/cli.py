"""Omnigent control CLI."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import logging
import os
import re
import stat
import sys
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .dispatch import DispatchError, Engine, SessionTransport, Target, bound_harness, safe_id, target_harness
from .journal import backup, open_journal, restore, state_path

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


def _load_auth(server: str, loader: str) -> str:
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

    return token


def _open_client(server: str, loader: str, timeout: float) -> Any:
    from omnigent_client import OmnigentClient

    token = _load_auth(server, loader)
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


def _prompt(path):
    def read(stream):
        data = stream.read(65537)
        if len(data) > 65536:
            raise CtlError("prompt must be at most 65536 UTF-8 bytes")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise CtlError("prompt must be UTF-8") from None

    if path is None:
        if sys.stdin.isatty():
            raise CtlError("provide prompt on stdin or in a private prompt file")
        prompt = read(sys.stdin.buffer)
    else:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                st = os.fstat(stream.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                    raise CtlError("prompt file must be private and owned by the current user")
                prompt = read(stream)
        except OSError:
            raise CtlError("prompt file unavailable") from None
    if not prompt.strip():
        raise CtlError("prompt is required")
    return prompt


def _receipt(journal, operation_id):
    receipt = journal.get(operation_id)
    if receipt is None:
        raise CtlError("operation not found for this server")
    return receipt


async def cmd_result(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    from .reconcile import reconcile

    if args.operation_id:
        with open_journal(state_path(), args.server) as journal:
            receipt = _receipt(journal, args.operation_id)
            item_id = receipt.item_id or receipt.pending_id
            if not receipt.session_id or not item_id:
                return {**receipt.public(recovery=True), "completion_verified": False,
                        "reason": "persisted_input_unverified", "text": None}
            result = await reconcile(client, receipt.session_id, item_id,
                                     limit=args.limit, max_pages=args.max_pages, timeout=args.timeout)
            journal.finish(receipt, result)
            return {"operation_id": receipt.operation_id, **result}
    return await reconcile(client, args.session_id, args.item_id,
                           limit=args.limit, max_pages=args.max_pages, timeout=args.timeout)


async def cmd_plan(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    target = Target("inspection", args.host_id, args.agent_id, args.workspace)
    target.validate()
    state = existing = None
    if args.session_id:
        state = await SessionTransport(client, args.server).snapshot(args.session_id)
        existing = bound_harness(target, args.session_id, state)
    harness = await target_harness(client, target.host_id, target.agent_id, existing=existing)
    plan = {"host_id": target.host_id, "agent_id": target.agent_id, "harness": harness,
            "host_status": "online", "harness_configured": True,
            "existing_binding_matches": None, "runner_ready": None,
            "dry_run": True, "will_create_session": False}
    if state is not None:
        plan.update(existing_binding_matches=True, runner_ready=state.get("runner_ready"),
                    session_status=state["status"])
    return {"plan": plan}


async def cmd_dispatch(client, args, gate=None):
    if args.action in ("run", "resume"):
        target = Target(args.operation_id, args.host_id, args.agent_id, getattr(args, "workspace", None))
        with open_journal(state_path(), args.server) as journal:
            result = await Engine(SessionTransport(client, args.server, gate), journal, args.timeout).dispatch(
                target, args.prompt, execute=args.execute, session_id=getattr(args, "session_id", None),
            )
            return result.public()
    if args.action == "watch":
        if args.operation_id:
            with open_journal(state_path(), args.server) as journal:
                session_id = _receipt(journal, args.operation_id).session_id
            if not session_id:
                raise CtlError("recorded Session unavailable")
        else:
            session_id = args.session_id
        return await SessionTransport(client, args.server).watch(session_id, args.timeout)

    with open_journal(state_path(), args.server) as journal:
        receipt = _receipt(journal, args.operation_id)
    result = receipt.public(recovery=True)
    if receipt.session_id:
        from omnigent.harness_aliases import canonicalize_harness

        try:
            async with asyncio.timeout(args.timeout):
                state = await SessionTransport(client, args.server).snapshot(receipt.session_id)
        except Exception:
            result["remote"] = {"status": "unavailable", "runner_ready": None, "binding_matches": None}
            return result
        result["remote"] = {
            "status": state["status"], "runner_ready": state["runner_ready"],
            "binding_matches": (
                (state["host_id"], state["agent_id"], canonicalize_harness(state["harness"]))
                == (receipt.host_id, receipt.agent_id, receipt.harness)
            ),
        }
    return result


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
    if not safe_id(value):
        raise argparse.ArgumentTypeError("invalid resource identifier")
    return value


def _build_parser() -> Parser:
    parser = Parser(
        prog="omnigent-ctl",
        description="Directed controls for Omnigent 0.23.0.",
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
    result.add_argument("--operation-id", type=_opaque_id)
    result.add_argument("--session-id", type=_opaque_id)
    result.add_argument("--item-id", type=_opaque_id)
    result.add_argument("--limit", type=_page_limit, default=100)
    result.add_argument("--max-pages", type=int, choices=range(1, 101), default=20, metavar="1-100")
    result.set_defaults(handler=cmd_result)

    plan = commands.add_parser("plan", help="Inspect a target using read-only requests")
    plan.add_argument("--session-id", type=_opaque_id)
    plan.add_argument("--host-id", type=_opaque_id, required=True)
    plan.add_argument("--agent-id", type=_opaque_id, required=True)
    plan.add_argument("--workspace")
    plan.set_defaults(handler=cmd_plan)

    dispatch = commands.add_parser("dispatch", help="Create, continue, or observe a Session")
    actions = dispatch.add_subparsers(dest="action", required=True)
    run = actions.add_parser("run", help="Create a Session and send one input")
    run.add_argument("--workspace", required=True)
    resume = actions.add_parser("resume", help="Send one input to an existing, exactly bound Session")
    resume.add_argument("--session-id", type=_opaque_id, required=True)
    for action in (run, resume):
        action.add_argument("--execute", action="store_true")
        action.add_argument("--operation-id", type=_opaque_id, required=True)
        action.add_argument("--host-id", type=_opaque_id, required=True)
        action.add_argument("--agent-id", type=_opaque_id, required=True)
        action.add_argument("--prompt-file", help="private UTF-8 file (default: read stdin)")
    status = actions.add_parser("status", help="Read the persistent operation receipt")
    status.add_argument("--operation-id", type=_opaque_id, required=True)
    status.add_argument("--remote", action="store_true", help="verify recorded Session metadata")
    watch = actions.add_parser("watch", help="Observe SSE and refresh metadata")
    watch_target = watch.add_mutually_exclusive_group(required=True)
    watch_target.add_argument("--operation-id", type=_opaque_id)
    watch_target.add_argument("--session-id", type=_opaque_id)
    cancel = commands.add_parser("cancel", help="Report exact cancellation capability")
    cancel.add_argument("--operation-id", type=_opaque_id, required=True)

    journal = commands.add_parser("journal", help="Inspect and back up persistent state")
    jobs = journal.add_subparsers(dest="action", required=True)
    jobs.add_parser("init", help="Initialize and verify the WAL journal")
    jobs.add_parser("backup").add_argument("--name", required=True)
    recovery = jobs.add_parser("restore")
    recovery.add_argument("--name", required=True)
    recovery.add_argument("--execute", action="store_true")
    return parser


async def _amain(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "cancel":
        return {"operation_id": args.operation_id, "status": "unsupported",
                "reason": "exact_response_cancel_not_exposed_in_server_0_23_0"}
    if args.command == "journal":
        if args.action == "restore" and not args.execute:
            raise CtlError("journal restore requires --execute")
        root = state_path()
        if args.action == "init":
            with open_journal(root, "https://example.invalid"):
                return {"journal_mode": "wal", "schema": 1}
        if args.action == "backup":
            return backup(root, args.name)
        return restore(root, args.name)
    write = args.command == "dispatch" and args.action in ("run", "resume")
    if write:
        if not args.execute:
            raise CtlError("dispatch writes require --execute")
        args.prompt = _prompt(args.prompt_file)
    if args.command == "result":
        if not args.allow_history:
            raise CtlError("result requires explicit history access (--allow-history)")
        if not (
            (args.operation_id and not (args.session_id or args.item_id))
            or (not args.operation_id and args.session_id and args.item_id)
        ):
            raise CtlError("use --operation-id or both --session-id and --item-id")

    args.server = _server_url(args.server if args.server is not None else os.getenv("OMNIGENT_CTL_SERVER"))
    if args.command == "dispatch" and args.action == "status" and not args.remote:
        with open_journal(state_path(), args.server) as journal:
            return _receipt(journal, args.operation_id).public(recovery=True)

    _installed_versions()
    gate = None
    if write:
        from .write_transport import open_client

        client, gate = open_client(args.server, _load_auth(args.server, args.auth_loader), args.timeout)
    else:
        client = _open_client(args.server, args.auth_loader, args.timeout)
    try:
        async with asyncio.timeout(args.timeout):
            info = await client.info()
        if info.get("server_version") != SDK_VERSION:
            raise CtlError("Omnigent server version mismatch")
        if args.command == "dispatch":
            return await cmd_dispatch(client, args, gate)
        async with asyncio.timeout(args.timeout):
            return await args.handler(client, args)
    finally:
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
    except (CtlError, DispatchError) as exc:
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
