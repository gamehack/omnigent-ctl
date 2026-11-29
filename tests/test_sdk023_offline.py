"""Test the installed SDK and upstream wire schemas with no network transport."""

import asyncio
import importlib.metadata
import json
import sqlite3
import unittest
import warnings
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from omnigent.server.schemas import (
    ResponseObject,
    SessionCreateRequest,
    SessionEventInput,
    SessionItemList,
    SessionResponse,
    SessionStatusEvent,
)
from omnigent_client import OmnigentClient
from omnigent_client._errors import OmnigentError
from omnigent_client._sessions import Session
from omnigent_client._types import PaginatedList, Response

from omnigent_ctl import cli
from omnigent_ctl.dispatch import DispatchError, Engine, SessionTransport, Target
from omnigent_ctl.journal import Journal
from omnigent_ctl.reconcile import reconcile
from omnigent_ctl.write_transport import open_client

SERVER = "https://example.invalid"
HOST = "00000000000000000000000000000001"
AGENT = "00000000000000000000000000000002"
SID = "00000000000000000000000000000003"
ITEM = "00000000000000000000000000000004"
OUTPUT = "00000000000000000000000000000005"
OP = "00000000000000000000000000000006"
RID = "turn_fixture"
PENDING = "pending_00000000000000000000000000000007"
TARGET = Target(OP, HOST, AGENT, "/workspace/fixture")
FIXTURE_TEXT = "synthetic private conversation text"
ANSWER = "fixture answer"
RUNNER = "runner_token_fixture_only"
PATH = f"/v1/sessions/{SID}"


def history(*rows, more=False):
    ids = [row["id"] for row in rows]
    return SessionItemList(
        data=list(rows), first_id=ids[0] if ids else None,
        last_id=ids[-1] if ids else None, has_more=more,
    ).model_dump(mode="json", exclude_none=True)


def item(item_id, role, response_id=RID):
    return {
        "id": item_id, "type": "message", "role": role, "response_id": response_id,
        "status": "completed", "created_at": 1,
        "content": [{"type": "input_text" if role == "user" else "output_text", "text": FIXTURE_TEXT if role == "user" else ANSWER}],
    }


class SdkFixtureTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertEqual(importlib.metadata.version("omnigent"), "0.23.0")
        self.assertEqual(importlib.metadata.version("omnigent-client"), "0.23.0")
        self.assertEqual(importlib.metadata.version("httpx"), "0.28.1")
        self.calls = []
        self.redirect = None
        self.fail_post = None
        self.pending_only = False
        self.response_session = SID
        self.response_id = RID
        self.response_state = "completed"
        self.response_available = True
        self.output_response_id = RID
        self.session_result_mode = False
        self.enterContext(warnings.catch_warnings())
        warnings.filterwarnings(
            "ignore", message=r"ResponsesNamespace\.get\(\) is deprecated;.*", category=DeprecationWarning
        )

    async def asyncSetUp(self):
        asyncio.get_running_loop().slow_callback_duration = 5

    def handler(self, request):
        method, path = request.method, request.url.path
        self.assertTrue(request.url.host == "example.invalid")
        self.assertTrue(request.headers.get("Authorization") == "Bearer synthetic-fixture")
        self.calls.append((method, path))

        if method == "POST":
            if self.redirect:
                code, location = self.redirect
                return httpx.Response(code, headers={"Location": location})
            if self.fail_post == "read_timeout":
                raise httpx.ReadTimeout(FIXTURE_TEXT, request=request)
            if self.fail_post == "wrong_replica":
                return httpx.Response(503, json={"error": {"code": "wrong_replica"}})
            if path == "/v1/sessions":
                body = json.loads(request.content)
                self.assertEqual(set(body), {"agent_id", "host_id", "workspace"})
                create = SessionCreateRequest.model_validate(body)
                self.assertTrue(create.host_id == HOST and create.agent_id == AGENT)
                self.assertTrue(create.host_type == "external" and create.workspace == TARGET.workspace)
                self.assertGreaterEqual(request.extensions["timeout"]["read"], 3660)
                return httpx.Response(201, json=self.snapshot())
            if path == f"{PATH}/events":
                body = json.loads(request.content)
                event = SessionEventInput.model_validate(body)
                self.assertEqual(set(body), {"type", "data"})
                self.assertTrue(event.type == "message" and event.data["role"] == "user")
                self.assertTrue(event.data["content"] == [{"type": "input_text", "text": FIXTURE_TEXT}])
                ack = {"pending_id": PENDING} if self.pending_only else {"item_id": ITEM}
                return httpx.Response(202, json={"queued": True, **ack})
            self.fail("unexpected fixture POST destination")

        self.assertEqual(method, "GET")
        if path == "/v1/info":
            return httpx.Response(200, json={"server_version": "0.23.0"})
        if path == "/v1/hosts":
            return httpx.Response(200, json={"hosts": [{
                "host_id": HOST, "status": "online", "sandbox_provider": None,
                "configured_harnesses": {"codex": True},
            }]})
        if path == "/v1/agents":
            return httpx.Response(200, json={"data": [{
                "id": AGENT, "name": "fixture-agent", "harness": "codex",
            }], "has_more": False})
        if path == PATH:
            self.assertEqual(request.url.params.get("include_items"), "false")
            if self.session_result_mode:
                self.assertEqual(request.url.params.get("include_liveness"), "false")
                self.assertEqual(request.url.params.get("include_usage"), "false")
            else:
                self.assertEqual(request.url.params.get("include_liveness"), "true")
                self.assertEqual(request.url.params.get("include_live_status"), "false")
            return httpx.Response(200, json=self.snapshot())
        if path == f"{PATH}/items":
            cursor = request.url.params.get("after")
            self.assertEqual(request.url.params.get("order"), "asc")
            if cursor is None:
                return httpx.Response(200, json=history(item(ITEM, "user"), more=True))
            self.assertTrue(cursor == ITEM)
            return httpx.Response(200, json=history(item(OUTPUT, "assistant", self.output_response_id)))
        if path == f"/v1/responses/{RID}":
            if not self.response_available:
                return httpx.Response(404, json={"detail": "Not Found"})
            return httpx.Response(200, json=ResponseObject(
                id=self.response_id, status=self.response_state, model="fixture-model",
                created_at=1, conversation=None if self.response_session is None else {"id": self.response_session},
                output=[item(OUTPUT, "assistant")],
            ).model_dump(mode="json", exclude_none=True))
        if path == f"{PATH}/stream":
            frame = SessionStatusEvent(type="session.status", conversation_id=SID, status="idle")
            return httpx.Response(
                200, headers={"Content-Type": "text/event-stream"},
                text=f"event: session.status\ndata: {frame.model_dump_json()}\n\nevent: done\ndata: [DONE]\n\n",
            )
        self.fail("unexpected fixture GET destination")

    @staticmethod
    def snapshot():
        return SessionResponse(
            id=SID, host_id=HOST, agent_id=AGENT, status="idle", created_at=1,
            host_online=True, runner_online=True, runner_id=RUNNER,
            harness="codex", llm_model="fixture-model", archived=False,
        ).model_dump(mode="json", exclude_none=True)

    async def transport(self):
        client, gate = open_client(SERVER, "synthetic-fixture", 8, transport=httpx.MockTransport(self.handler))
        self.addAsyncCleanup(client.close)
        self.assertTrue((await client.info())["server_version"] == "0.23.0")
        return SessionTransport(client, SERVER, gate)

    async def test_create_event_models_and_bound_runner_state(self):
        adapter = await self.transport()
        self.assertIsInstance(adapter.client, OmnigentClient)
        original = adapter.client.sessions.create_from_agent_id

        async def observe_model(*args, **kwargs):
            model = await original(*args, **kwargs)
            self.assertIsInstance(model, Session)
            self.assertTrue(model.id == SID and model.host_id == HOST)
            return model

        with patch.object(adapter.client.sessions, "create_from_agent_id", observe_model):
            self.assertTrue(await adapter.create(TARGET) == SID)
        snap = await adapter.snapshot(SID)
        self.assertTrue(snap["runner_ready"])
        self.assertNotIn("runner_id", snap)
        self.assertTrue(await adapter.send(SID, FIXTURE_TEXT) == {"queued": True, "item_id": ITEM})
        self.assertEqual(self.calls, [
            ("GET", "/v1/info"), ("POST", "/v1/sessions"),
            ("GET", PATH), ("POST", f"{PATH}/events"),
        ])

    async def test_unarmed_request_never_reaches_transport(self):
        adapter = await self.transport()
        with self.assertRaisesRegex(DispatchError, "unarmed"):
            await adapter.client.sessions.post_event(SID, {"type": "message", "data": {}})
        self.assertEqual(self.calls, [("GET", "/v1/info")])

    async def test_post_redirect_never_replays_or_converts_to_get(self):
        adapter = await self.transport()
        for code, url in (
            (301, f"{SERVER}/redirect"), (302, f"{SERVER}/redirect"), (303, f"{SERVER}/redirect"),
            (307, f"{SERVER}/redirect"), (308, f"{SERVER}/redirect"), (307, "https://other.example.invalid/"),
        ):
            with self.subTest(code=code, same_origin=url.startswith(SERVER)):
                self.redirect = (code, url)
                self.calls.clear()
                with self.assertRaises((DispatchError, OmnigentError)):
                    await adapter.send(SID, FIXTURE_TEXT)
                self.assertEqual(self.calls, [("POST", f"{PATH}/events")])

    async def test_replica_and_timeout_responses_do_not_retry(self):
        adapter = await self.transport()
        for error in ("wrong_replica", "read_timeout"):
            self.fail_post = error
            self.calls.clear()
            with self.assertRaises((OmnigentError, httpx.ReadTimeout)):
                await adapter.send(SID, FIXTURE_TEXT)
            self.assertEqual(self.calls, [("POST", f"{PATH}/events")])

    async def test_actual_sdk_dict_items_and_typed_response_correlate(self):
        adapter = await self.transport()
        page = await adapter.client.sessions.list_items(SID, limit=1)
        self.assertIsInstance(page, PaginatedList)
        self.assertTrue(type(page.data[0]) is dict and page.data[0]["id"] == ITEM)
        response = await adapter.client.responses.get(RID)
        self.assertIsInstance(response, Response)
        self.assertTrue(response.conversation.id == SID)
        result = await reconcile(adapter.client, SID, ITEM, limit=1)
        self.assertTrue(result["completion_verified"] and result["response_id"] == RID)
        self.assertEqual((result["status"], result["pages"], result["assistant_messages"]),
                         ("completed", 2, 1))
        self.assertNotIn(FIXTURE_TEXT, result.values())

    async def test_mismatched_or_missing_typed_response_is_unverified(self):
        adapter = await self.transport()
        for response_id, session, status in (
            ("resp_wrong", SID, "completed"),
            (RID, "conv_other", "completed"),
            (RID, None, "completed"),
            (RID, SID, "in_progress"),
        ):
            with self.subTest(status=status):
                self.response_id, self.response_session, self.response_state = response_id, session, status
                result = await reconcile(adapter.client, SID, ITEM)
                self.assertFalse(result["completion_verified"])

    async def test_native_pending_ack_retains_reservation_without_history_guess(self):
        adapter = await self.transport()
        self.pending_only = True
        with sqlite3.connect(":memory:") as db:
            journal = Journal(db, SERVER)
            engine = Engine(adapter, journal, 5)
            receipt = await engine.dispatch(TARGET, FIXTURE_TEXT, execute=True)
            self.assertEqual(receipt.stage, "unverified")
            self.assertEqual(receipt.pending_id, PENDING)
            with self.assertRaisesRegex(DispatchError, "already recorded"):
                await engine.dispatch(TARGET, FIXTURE_TEXT, execute=True)
            self.assertEqual(self.calls.count(("POST", f"{PATH}/events")), 1)
            self.calls.clear()
            pending_result = await reconcile(adapter.client, SID, PENDING)
            self.assertEqual(pending_result["reason"], "native_pending_input_unverified")
            self.assertFalse(pending_result["completion_verified"])
            self.assertEqual(self.calls, [])
            journal.finish(receipt, pending_result)
            self.assertIsNotNone(db.execute("SELECT 1 FROM reservations").fetchone())
        db.close()

    async def test_unavailable_exact_response_is_unverified_even_with_persisted_output(self):
        adapter = await self.transport()
        self.response_available = False
        result = await reconcile(adapter.client, SID, ITEM)
        self.assertEqual(result["reason"], "exact_response_unavailable")
        self.assertEqual(result["response_id"], RID)
        self.assertEqual(result["assistant_messages"], 1)
        self.assertFalse(result["completion_verified"])
        self.assertIsNone(result["text"])

    async def test_legacy_404_with_distinct_runner_response_uses_history(self):
        adapter = await self.transport()
        self.response_available = False
        self.output_response_id = "resp_runner_fixture"
        result = await reconcile(adapter.client, SID, ITEM)
        self.assertFalse(result["completion_verified"])
        self.assertEqual(result["response_id"], RID)
        self.assertEqual(result["assistant_messages"], 0)
        self.assertIsNone(result["text"])
        observed = result["history_observation"]
        self.assertEqual(observed["response_id"], self.output_response_id)
        self.assertEqual(observed["relation"], "session_history_only")
        self.assertEqual(observed["text"], ANSWER)
        self.assertNotIn(FIXTURE_TEXT, str(result))

    async def test_session_result_cli_uses_no_legacy_response_endpoint(self):
        adapter = await self.transport()
        self.session_result_mode = True
        self.response_available = False
        self.output_response_id = "resp_runner_fixture"
        parser = cli._build_parser()
        args = parser.parse_args(["--server", SERVER, "result", "--session-id", SID, "--allow-history"])
        with (
            patch.object(cli, "_open_client", return_value=adapter.client),
            patch.object(adapter.client, "close", return_value=None),
        ):
            result = await cli._amain(args)
        self.assertEqual(result["scope"], "session")
        self.assertEqual(result["session_status"], "idle")
        self.assertFalse(result["completion_verified"])
        self.assertEqual(result["history_observation"]["text"], ANSWER)
        self.assertEqual(result["history_observation"]["response_id"], self.output_response_id)
        self.assertFalse(any(path.startswith("/v1/responses/") for _, path in self.calls))
        self.assertTrue(all(method == "GET" for method, _ in self.calls))

    async def test_result_refuses_to_fetch_history_without_explicit_access(self):
        args = cli._build_parser().parse_args(["result", "--session-id", SID, "--item-id", ITEM])
        with patch.object(cli, "_open_client") as opener:
            with self.assertRaisesRegex(cli.CtlError, "requires explicit history access"):
                await cli._amain(args)
        opener.assert_not_called()

    async def test_result_cli_preserves_opaque_ids_and_final_text(self):
        adapter = await self.transport()
        args = cli._build_parser().parse_args([
            "result", "--session-id", SID, "--item-id", ITEM, "--allow-history"
        ])
        result = await cli.cmd_result(adapter.client, args)
        self.assertTrue(result["completion_verified"])
        self.assertEqual((result["session_id"], result["item_id"], result["response_id"]), (SID, ITEM, RID))
        self.assertEqual(result["text"], ANSWER)
        self.assertNotIn(FIXTURE_TEXT, result.values())

    async def test_cli_dispatch_status_result_reuses_journal(self):
        adapter = await self.transport()
        root = Path(self.enterContext(TemporaryDirectory())) / "state"
        parser = cli._build_parser()
        def args(*values):
            return parser.parse_args(["--server", SERVER, *values])
        with (
            patch.object(cli, "state_path", return_value=root),
            patch.object(cli, "_load_auth", return_value="synthetic-fixture"),
            patch.object(cli, "_open_client", return_value=adapter.client),
            patch.object(cli, "_prompt", return_value=FIXTURE_TEXT),
            patch("omnigent_ctl.write_transport.open_client", return_value=(adapter.client, adapter.gate)),
            patch.object(adapter.client, "close", return_value=None),
        ):
            receipt = await cli._amain(args(
                "dispatch", "run", "--execute", "--operation-id", OP,
                "--host-id", HOST, "--agent-id", AGENT, "--workspace", TARGET.workspace,
            ))
            self.assertEqual(receipt["stage"], "accepted")
            status = await cli._amain(args("dispatch", "status", "--operation-id", OP, "--remote"))
            self.assertTrue(status["remote"]["binding_matches"])
            result = await cli._amain(args("result", "--operation-id", OP, "--allow-history"))
            self.assertEqual(result["text"], ANSWER)
            updated = await cli._amain(args("dispatch", "status", "--operation-id", OP))
            self.assertEqual((updated["stage"], updated["response_id"]), ("completed", RID))
        self.assertEqual(self.calls.count(("POST", "/v1/sessions")), 1)
        self.assertEqual(self.calls.count(("POST", f"{PATH}/events")), 1)

    async def test_sse_pydantic_events_and_stream_end_are_not_terminal_evidence(self):
        adapter = await self.transport()
        events = [event async for event in adapter.client.sessions.stream(SID)]
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], SessionStatusEvent)
        observed = await adapter.watch(SID, 5)
        self.assertEqual(observed["event_count"], 1)
        self.assertFalse(observed["completion_verified"])
        self.assertTrue(observed["runner_ready"])
        self.assertNotIn("runner_id", observed)
