"""Exercise the CLI with fake SDK clients and synthetic server responses."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from omnigent_ctl import cli

SERVER = "https://example.invalid"
HOST = "host_example1"
AGENT = "ag_example1"
SESSION = "conv_example1"
OTHER_SESSION = "conv_example2"
PRIVATE_TEXT = "synthetic private session text"
RUNNER = "runner_token_fixture_only"
PLAN = ["--host-id", HOST, "--agent-id", AGENT, "--workspace", "/workspace/example"]


def response(payload, status=200):
    return SimpleNamespace(status_code=status, json=Mock(return_value=payload))


def snapshot(**fields):
    return {
        "id": SESSION,
        "agent_id": AGENT,
        "host_id": HOST,
        "harness": "codex",
        "status": "idle",
        "host_online": True,
        "runner_id": RUNNER,
        "runner_online": True,
        "created_at": 1,
        "updated_at": 2,
        "archived": False,
        "title": PRIVATE_TEXT,
        "items": [{"text": PRIVATE_TEXT}],
        "labels": {"other": RUNNER},
        "last_task_error": {"message": PRIVATE_TEXT},
        **fields,
    }


def page(rows, first=SESSION, last=OTHER_SESSION, has_more=True):
    return {"data": rows, "first_id": first, "last_id": last, "has_more": has_more}


class CliTest(unittest.TestCase):
    def setUp(self):
        self.host = {
            "host_id": HOST,
            "status": "online",
            "name": PRIVATE_TEXT,
            "owner": PRIVATE_TEXT,
            "configured_harnesses": {
                "codex": True,
                "claude": "needs-auth",
                "missing": "binary-missing",
                "disabled": False,
                "unknown": 1,
                RUNNER: True,
            },
        }
        self.agent = SimpleNamespace(id=AGENT, harness="codex", name=PRIVATE_TEXT, source="user")
        self.client = Mock()
        self.client.info = AsyncMock(return_value={"server_version": "0.23.0"})
        self.client.list_hosts = AsyncMock(return_value=[self.host])
        self.client.close = AsyncMock()
        self.client.sessions.list_registered_agents = AsyncMock(return_value=[self.agent])
        self.client.sessions.create_from_agent_id = AsyncMock(side_effect=AssertionError("unexpected write"))
        self.client.sessions.resolve_online_runner = AsyncMock(side_effect=AssertionError("unexpected fallback"))
        self.client._http.get = AsyncMock(return_value=response(snapshot()))
        self.client._http.post = AsyncMock(side_effect=AssertionError("unexpected write"))
        self.versions = self.enterContext(
            patch.object(cli.importlib.metadata, "version", return_value="0.23.0")
        )
        self.open = self.enterContext(patch.object(cli, "_open_client", return_value=self.client))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        mock_sdk_http = ModuleType("omnigent_client._http")
        mock_sdk_http.session_url = lambda base, sid: f"{base}/v1/sessions/{sid}"
        self.enterContext(patch.dict(sys.modules, {"omnigent_client._http": mock_sdk_http}))

    def tearDown(self):
        self.client.sessions.create_from_agent_id.assert_not_called()
        self.client.sessions.resolve_online_runner.assert_not_called()
        self.client._http.post.assert_not_called()

    def invoke(self, *args, server=SERVER):
        argv = ["--server", server, *args] if server is not None else list(args)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def success(self, *args, **kwargs):
        code, out, err = self.invoke(*args, **kwargs)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertNotIn(RUNNER, out)
        self.assertNotIn(PRIVATE_TEXT, out)
        self.assertNotIn(SERVER, out)
        return json.loads(out)

    def failure(self, expected, *args, server=SERVER, code=1):
        result, out, err = self.invoke(*args, server=server)
        self.assertEqual(result, code)
        self.assertEqual(out, "")
        self.assertNotIn(RUNNER, err)
        self.assertNotIn(PRIVATE_TEXT, err)
        self.assertNotIn(SERVER, err)
        self.assertIn(expected, json.loads(err)["error"])

    def test_server_is_required(self):
        self.failure("set --server", "hosts", server=None)
        self.open.assert_not_called()

    def test_server_env_and_flag_precedence(self):
        os.environ["OMNIGENT_CTL_SERVER"] = SERVER
        self.success("hosts", server=None)
        self.open.assert_called_once_with(SERVER, "env", 15.0)
        self.success("hosts", server="https://other.example.invalid/")
        self.open.assert_called_with("https://other.example.invalid", "env", 15.0)

    def test_invalid_server_never_loads_credentials(self):
        for value in (
            "http://example.invalid",
            f"https://{RUNNER}@example.invalid",
            f"{SERVER}?{RUNNER}",
            f"{SERVER}#{RUNNER}",
            "https://example.invalid:invalid",
            "https://example.invalid:\n443",
            "https://example.invalid\\other.example.invalid",
        ):
            with self.subTest(value=value):
                self.failure("HTTPS URL", "hosts", server=value)
        self.versions.assert_not_called()
        self.open.assert_not_called()

    def test_version_and_help_need_no_sdk_or_server(self):
        code, out, err = self.invoke("--version", server=None)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"omnigent-ctl {cli.__version__}", out)
        code, out, err = self.invoke("agents", "--help", server=None)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("--limit", out)
        self.versions.assert_not_called()
        self.open.assert_not_called()

    def test_missing_local_sdk(self):
        self.versions.side_effect = cli.importlib.metadata.PackageNotFoundError
        self.failure("install omnigent", "hosts")
        self.open.assert_not_called()

    def test_local_version_mismatch(self):
        self.versions.side_effect = ["0.23.0", "0.22.0"]
        self.failure("local Omnigent CLI or SDK version mismatch", "hosts")
        self.open.assert_not_called()

    def test_remote_version_mismatch_or_missing(self):
        for info in ({"server_version": "0.22.0"}, {}):
            with self.subTest(info=info):
                self.client.info.return_value = info
                self.failure("server version mismatch", "hosts")
        self.client.list_hosts.assert_not_awaited()
        self.assertEqual(self.client.close.await_count, 2)

    def test_authentication_failure_from_sdk(self):
        self.client.list_hosts.side_effect = type(
            "FakeSDKError", (Exception,), {"status_code": 401}
        )(RUNNER)
        self.failure("authentication failed", "hosts")
        self.client.list_hosts.assert_awaited_once()
        self.client.close.assert_awaited_once()

    def test_authentication_failure_from_session_endpoint(self):
        self.client._http.get.return_value = response({"detail": RUNNER}, status=403)
        self.failure("access denied", "session", SESSION)
        self.client._http.get.assert_awaited_once()
        self.client._http.get.return_value.json.assert_not_called()

    def test_hosts_output_uses_configuration_states(self):
        result = self.success("hosts")
        self.assertEqual(result, {
            "hosts": [{
                "host_id": HOST,
                "status": "online",
                "harnesses": {
                    "codex": "configured",
                    "claude": "needs-auth",
                    "missing": "binary-missing",
                    "disabled": "unavailable",
                    "unknown": "unknown",
                },
            }],
            "count": 1,
        })

    def test_agents_limit_applies_after_catalog_read(self):
        self.client.sessions.list_registered_agents.return_value = [
            self.agent,
            SimpleNamespace(id="ag_example2", harness="codex", source="server"),
        ]
        self.assertEqual(self.success("agents", "--limit", "1"), {
            "agents": [{"agent_id": AGENT, "harness": "codex", "source": "user"}],
            "count": 1,
        })
        self.client.sessions.list_registered_agents.assert_awaited_once_with()

    def test_default_limit_is_twenty(self):
        self.client.sessions.list_registered_agents.return_value = [self.agent] * 30
        self.assertEqual(self.success("agents")["count"], 20)
        self.client._http.get.return_value = response(page([]))
        self.success("sessions")
        self.assertEqual(self.client._http.get.await_args.kwargs["params"]["limit"], 20)

    def test_invalid_limits_and_cursors_fail_before_sdk(self):
        for command in ("agents", "sessions"):
            for value in ("0", "-1", "1001", RUNNER):
                with self.subTest(command=command, value=value):
                    self.failure("invalid arguments", command, "--limit", value, code=2)
        self.failure("invalid arguments", "sessions", "--after", SESSION, "--before", OTHER_SESSION, code=2)
        self.failure("invalid arguments", "session", RUNNER, code=2)
        self.open.assert_not_called()

    def test_sessions_forwards_filters_and_server_cursors(self):
        self.client._http.get.return_value = response(
            page([snapshot(id=OTHER_SESSION, runner_online=None)], last="conv_boundary")
        )
        result = self.success(
            "sessions", "--limit", "2", "--after", SESSION, "--agent-id", AGENT,
            "--agent-name", "fixture-agent", "--order", "asc", "--sort-by", "updated_at",
            "--include-archived", "--visibility", "mine", "--kind", "sub_agent",
        )
        self.client._http.get.assert_awaited_once_with(
            f"{SERVER}/v1/sessions",
            params={
                "limit": 2, "after": SESSION, "agent_id": AGENT, "agent_name": "fixture-agent",
                "order": "asc", "sort_by": "updated_at", "include_archived": True,
                "visibility": "mine", "kind": "sub_agent",
            },
        )
        self.assertEqual(result["first_id"], SESSION)
        self.assertEqual(result["last_id"], "conv_boundary")
        self.assertTrue(result["has_more"])
        self.assertEqual(result["count"], 1)
        self.assertIsNone(result["sessions"][0]["runner_ready"])

    def test_sessions_before_and_terminal_empty_page(self):
        self.client._http.get.return_value = response(page([], first=None, last=None, has_more=False))
        result = self.success("sessions", "--limit", "1000", "--before", OTHER_SESSION)
        self.assertEqual(result, {
            "sessions": [], "count": 0, "first_id": None, "last_id": None, "has_more": False,
        })
        self.assertEqual(self.client._http.get.await_args.kwargs["params"]["before"], OTHER_SESSION)
        self.assertNotIn("after", self.client._http.get.await_args.kwargs["params"])

    def test_over_limit_page_fails_without_guessing_boundary(self):
        self.client._http.get.return_value = response(page([snapshot(), snapshot(id=OTHER_SESSION)]))
        self.failure("invalid session page", "sessions", "--limit", "1")
        self.client._http.get.assert_awaited_once()

    def test_stale_cursor_is_never_retried(self):
        self.client._http.get.return_value = response(
            {"error": {"code": "stale_cursor", "message": RUNNER}}, status=400
        )
        self.failure("cursor expired", "sessions", "--after", SESSION)
        self.client._http.get.assert_awaited_once()

    def test_session_metadata_allowlist_and_flags(self):
        result = self.success("session", SESSION)
        self.assertEqual(result, {
            "session_id": SESSION,
            "status": "idle",
            "created_at": 1,
            "updated_at": 2,
            "archived": False,
            "runner_ready": True,
        })
        self.client._http.get.assert_awaited_once_with(
            f"{SERVER}/v1/sessions/{SESSION}",
            params={
                "include_items": False,
                "include_liveness": True,
                "include_live_status": False,
                "include_usage": False,
            },
        )

    def test_session_list_filters_credential_like_ids_and_untyped_metadata(self):
        self.client._http.get.return_value = response(page(
            [snapshot(id=RUNNER, status=RUNNER, created_at=PRIVATE_TEXT, archived=RUNNER)],
            first=RUNNER, last=PRIVATE_TEXT,
        ))
        result = self.success("sessions")
        self.assertIsNone(result["first_id"])
        self.assertIsNone(result["last_id"])
        self.assertEqual(result["sessions"], [{
            "session_id": None, "status": "unknown", "created_at": None,
            "updated_at": 2, "archived": None, "runner_ready": True,
        }])

    def test_wrong_snapshot_identity_is_rejected(self):
        self.client._http.get.return_value = response(snapshot(id=OTHER_SESSION))
        self.failure("unexpected identity", "session", SESSION)

    def test_offline_host_blocks_plan_before_catalog_read(self):
        self.host["status"] = "offline"
        self.failure("host is offline", "plan", *PLAN)
        self.client.sessions.list_registered_agents.assert_not_awaited()

    def test_wrong_or_duplicate_host_has_no_fallback(self):
        for hosts in ([dict(self.host, host_id="host_other")], [self.host, self.host]):
            with self.subTest(hosts=hosts):
                self.client.list_hosts.return_value = hosts
                self.failure("host could not be uniquely identified", "plan", *PLAN)
        self.client.sessions.list_registered_agents.assert_not_awaited()

    def test_default_agent_harness_must_be_configured(self):
        for config in (False, "needs-auth", "binary-missing", 1, None):
            with self.subTest(config=config):
                self.host["configured_harnesses"]["codex"] = config
                self.failure("harness is unavailable", "plan", *PLAN)

    def test_explicit_harness_must_match_agent(self):
        self.host["configured_harnesses"]["claude"] = True
        self.failure("harness does not match", "plan", *PLAN, "--harness", "claude")

    def test_plan_requires_absolute_workspace(self):
        self.failure("absolute POSIX path", "plan", *PLAN[:-1], "workspace/example")
        self.open.assert_not_called()

    def test_unknown_agent_fails(self):
        self.client.sessions.list_registered_agents.return_value = []
        self.failure("agent could not be uniquely identified", "plan", *PLAN)

    def test_harness_and_model_string_do_not_resolve_cost_or_event_protocol(self):
        plan = self.success("plan", *PLAN, "--model", RUNNER)["plan"]
        self.assertTrue(plan["harness_configured"])
        self.assertTrue(plan["model_requested"])
        self.assertFalse(plan["model_cost_confirmed"])
        self.assertFalse(plan["event_protocol_verified"])
        self.assertFalse(plan["will_create_session"])
        self.assertIsNone(plan["runner_ready"])
        self.client._http.get.assert_not_awaited()
        self.failure("invalid arguments", "plan", *PLAN, "--confirm-cost", code=2)

    def test_existing_session_on_wrong_host_agent_or_harness_fails(self):
        for fields in (
            {"host_id": "host_other"}, {"agent_id": "ag_other"}, {"harness": "other"},
        ):
            with self.subTest(fields=fields):
                self.client._http.get.return_value = response(snapshot(**fields))
                self.failure("binding does not match", "plan", *PLAN, "--session-id", SESSION)

    def test_wrong_or_unconfirmed_runner_fails_without_lookup_or_fallback(self):
        for fields in (
            {"runner_id": None, "runner_online": True},
            {"runner_id": "runner_wrong", "runner_online": False},
            {"runner_online": None},
            {"runner_online": "true"},
            {"host_online": False},
        ):
            with self.subTest(fields=fields):
                self.client._http.get.reset_mock()
                self.client._http.get.return_value = response(snapshot(**fields))
                self.failure("runner is offline or unverified", "plan", *PLAN, "--session-id", SESSION)
                self.client._http.get.assert_awaited_once()

    def test_existing_runner_status_does_not_authorize_write(self):
        plan = self.success("plan", *PLAN, "--session-id", SESSION)["plan"]
        self.assertTrue(plan["existing_binding_matches"])
        self.assertTrue(plan["runner_ready"])
        self.assertFalse(plan["will_create_session"])

    def test_missing_execute_and_disabled_write_abort_before_sdk(self):
        for command in ("run", "dispatch"):
            with self.subTest(command=command):
                self.failure("requires --execute", command, *PLAN, server=None)
                self.failure("remote write disabled", command, *PLAN, "--execute", "--model", "fixture")
        self.versions.assert_not_called()
        self.open.assert_not_called()

    def test_timeout_is_sanitized_and_closes_without_retry(self):

        async def slow_info():
            await asyncio.sleep(1)

        self.client.info.side_effect = slow_info
        self.failure("timed out", "--timeout", "0.01", "hosts")
        self.client.info.assert_awaited_once()
        self.client.close.assert_awaited_once()
        self.client.list_hosts.assert_not_awaited()

    def test_sdk_error_and_logging_are_sanitized_and_no_retry_occurs(self):
        def fail(_url, *, params):
            logging.getLogger("omnigent_cli_fixture").warning("%s %s", SERVER, RUNNER)
            raise RuntimeError(f"{SERVER} {RUNNER} {PRIVATE_TEXT}")

        self.client._http.get.side_effect = fail
        self.client.close.side_effect = RuntimeError(RUNNER)
        self.failure("request failed", "session", SESSION)
        self.client._http.get.assert_awaited_once()
        self.client.close.assert_awaited_once()


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.auth = ModuleType("omnigent.cli_auth")
        self.auth.load_token = Mock(return_value=None)
        self.sdk = ModuleType("omnigent_client")
        self.sdk.OmnigentClient = Mock()
        self.enterContext(patch.dict(sys.modules, {
            "omnigent.cli_auth": self.auth,
            "omnigent_client": self.sdk,
        }))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_missing_auth_stops_before_sdk_construction(self):
        for loader in ("env", "cli"):
            with self.subTest(loader=loader):
                with self.assertRaisesRegex(cli.CtlError, "authentication unavailable"):
                    cli._open_client(SERVER, loader, 15)
        self.auth.load_token.assert_called_once_with(SERVER)
        self.sdk.OmnigentClient.assert_not_called()

    def test_env_auth_does_not_consult_cli_auth(self):
        os.environ["OMNIGENT_CTL_TOKEN"] = "synthetic-env-bearer"
        cli._open_client(SERVER, "env", 5)
        self.auth.load_token.assert_not_called()
        self.sdk.OmnigentClient.assert_called_once_with(
            base_url=SERVER, headers={"Authorization": "Bearer synthetic-env-bearer"},
            timeout=5, request_hooks=[cli._only_get],
        )

    def test_cli_auth_uses_only_selected_server(self):
        self.auth.load_token.return_value = "synthetic-cli-bearer"
        cli._open_client(SERVER, "cli", 15)
        self.auth.load_token.assert_called_once_with(SERVER)
        self.assertEqual(
            self.sdk.OmnigentClient.call_args.kwargs["headers"],
            {"Authorization": "Bearer synthetic-cli-bearer"},
        )

    def test_invalid_token_is_never_forwarded(self):
        os.environ["OMNIGENT_CTL_TOKEN"] = "synthetic\nmalformed"
        with self.assertRaisesRegex(cli.CtlError, "authentication unavailable"):
            cli._open_client(SERVER, "env", 15)
        self.sdk.OmnigentClient.assert_not_called()

    def test_sdk_request_hook_refuses_writes(self):
        asyncio.run(cli._only_get(SimpleNamespace(method="GET")))
        with self.assertRaisesRegex(cli.CtlError, "non-GET request blocked"):
            asyncio.run(cli._only_get(SimpleNamespace(method="POST")))
