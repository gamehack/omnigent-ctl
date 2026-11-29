import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from omnigent_ctl.dispatch import DispatchError
from omnigent_ctl.reconcile import reconcile
from omnigent_ctl.write_transport import WriteGate, reject_write_redirect

SID = "conv_fixture"
ITEM = "item_fixture"
RID = "resp_fixture"
SECRET = "runner_token_synthetic"


def page(rows, more=False, last=None):
    return SimpleNamespace(data=rows, has_more=more,
                           last_id=last if last else (rows[-1]["id"] if rows else None))


def user():
    return {"id": ITEM, "type": "message", "role": "user",
            "response_id": RID, "content": SECRET}


def assistant(rid=RID, **kwargs):
    row = {"id": "msg_fixture", "type": "message", "role": "assistant",
           "response_id": rid, "status": "completed", "content": [{"type": "output_text", "text": "fixture answer"}]}
    row.update(kwargs)
    return row


class ReconcileTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = Mock()
        self.client.sessions.list_items = AsyncMock(return_value=page([user(), assistant()]))
        self.client.responses.get = AsyncMock(return_value=SimpleNamespace(
            id=RID, status="completed", conversation=SimpleNamespace(id=SID)))

    async def test_terminal_response_exact_binding(self):
        result = await reconcile(self.client, SID, ITEM)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["completion_verified"])
        self.assertEqual(result["assistant_messages"], 1)
        self.assertNotIn(SECRET, str(result))
        self.client.responses.get.assert_awaited_once_with(RID)

    async def test_paginated_input_and_output(self):
        self.client.sessions.list_items.side_effect = [
            page([user()], True), page([assistant()])]
        result = await reconcile(self.client, SID, ITEM, limit=1)
        self.assertEqual(result["pages"], 2)
        self.assertEqual(result["assistant_messages"], 1)
        self.assertEqual(self.client.sessions.list_items.await_args.kwargs["after"], ITEM)

    async def test_unrelated_output_not_counted(self):
        self.client.sessions.list_items.return_value = page([
            user(), assistant("resp_other")])
        result = await reconcile(self.client, SID, ITEM)
        self.assertEqual(result["assistant_messages"], 0)

    async def test_interrupted_or_commentary_not_counted(self):
        self.client.sessions.list_items.return_value = page([
            user(), assistant(interrupted=True),
            assistant(id="msg_other", phase="commentary")])
        self.assertEqual((await reconcile(self.client, SID, ITEM))["assistant_messages"], 0)

    async def test_final_text_is_bounded_and_excludes_other_roles(self):
        chunks = [{"type": "reasoning", "text": SECRET}, {"type": "output_text", "text": "a" * 9000}]
        self.client.sessions.list_items.return_value = page([
            user(), assistant(phase="commentary"),
            assistant(id="msg_final", content=chunks, phase="final_answer"),
        ])
        result = await reconcile(self.client, SID, ITEM)
        self.assertTrue(result["text_truncated"])
        self.assertEqual(len(result["text"]), 8192)
        self.assertNotIn(SECRET, result["text"])

    async def test_credentials_withhold_final_text(self):
        self.client.sessions.list_items.return_value = page([
            user(), assistant(content=[{"type": "output_text", "text": SECRET}]),
        ])
        result = await reconcile(self.client, SID, ITEM)
        self.assertTrue(result["completion_verified"])
        self.assertIsNone(result["text"])
        self.assertEqual(result["reason"], "sensitive_output_withheld")

    async def test_missing_input_no_response_lookup(self):
        self.client.sessions.list_items.return_value = page([assistant()])
        self.assertFalse((await reconcile(self.client, SID, ITEM))["completion_verified"])
        self.client.responses.get.assert_not_awaited()

    async def test_wrong_input_role(self):
        self.client.sessions.list_items.return_value = page([dict(user(), role="assistant")])
        self.assertEqual((await reconcile(self.client, SID, ITEM))["reason"],
                         "input_correlation_unverified")
        self.client.responses.get.assert_not_awaited()

    async def test_wrong_response_conversation(self):
        self.client.responses.get.return_value.conversation.id = "conv_other"
        result = await reconcile(self.client, SID, ITEM)
        self.assertFalse(result["completion_verified"])
        self.assertEqual(result["reason"], "response_binding_unverified")

    async def test_queued_is_not_terminal(self):
        self.client.responses.get.return_value.status = "queued"
        result = await reconcile(self.client, SID, ITEM)
        self.assertEqual(result["status"], "queued")
        self.assertFalse(result["completion_verified"])

    async def test_failure_is_verified_terminal_not_success(self):
        self.client.responses.get.return_value.status = "failed"
        result = await reconcile(self.client, SID, ITEM)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["completion_verified"])

    async def test_page_budget(self):
        self.client.sessions.list_items.return_value = page([user()], True)
        result = await reconcile(self.client, SID, ITEM, max_pages=1)
        self.assertEqual(result["reason"], "history_page_budget_exhausted")
        self.client.responses.get.assert_not_awaited()

    async def test_duplicate_cursor(self):
        self.client.sessions.list_items.return_value = page([user()], True)
        result = await reconcile(self.client, SID, ITEM)
        self.assertFalse(result["completion_verified"])
        self.assertEqual(result["pages"], 2)

    async def test_raw_error_redacted(self):
        self.client.sessions.list_items.side_effect = RuntimeError(SECRET)
        self.assertNotIn(SECRET, str(await reconcile(self.client, SID, ITEM)))

    async def test_legacy_404_returns_matching_history_without_claiming_completion(self):
        self.client.responses.get.side_effect = RuntimeError("fixture")
        self.client.responses.get.side_effect.status_code = 404
        result = await reconcile(self.client, SID, ITEM)
        self.assertFalse(result["completion_verified"])
        self.assertIsNone(result["text"])
        self.assertEqual(result["history_observation"]["relation"], "same_response_id")
        self.assertEqual(result["history_observation"]["text"], "fixture answer")

    async def test_distinct_runner_response_observed_but_not_attributed(self):
        error = RuntimeError("fixture")
        error.status_code = 404
        self.client.responses.get.side_effect = error
        self.client.sessions.list_items.side_effect = [
            page([user()], True), page([assistant("resp_runner", phase="final_answer")])]
        result = await reconcile(self.client, SID, ITEM, limit=1)
        self.assertFalse(result["completion_verified"])
        self.assertIsNone(result["text"])
        self.assertEqual(result["response_id"], RID)
        observed = result["history_observation"]
        self.assertEqual(observed["response_id"], "resp_runner")
        self.assertEqual(observed["relation"], "session_history_only")
        self.assertEqual(observed["text"], "fixture answer")

    async def test_404_does_not_observe_output_of_later_input(self):
        error = RuntimeError("fixture")
        error.status_code = 404
        self.client.responses.get.side_effect = error
        self.client.sessions.list_items.return_value = page([
            user(), dict(user(), id="item_later", response_id="resp_later"),
            assistant("resp_later")])
        result = await reconcile(self.client, SID, ITEM)
        self.assertIsNone(result["history_observation"])

    async def test_history_fallback_excludes_partial_and_sensitive_output(self):
        error = RuntimeError("fixture")
        error.status_code = 404
        self.client.responses.get.side_effect = error
        self.client.sessions.list_items.return_value = page([
            user(), assistant("resp_other", interrupted=True),
            assistant("resp_runner", id="msg_final", phase="final_answer",
                      content=[{"type": "output_text", "text": SECRET}])])
        result = await reconcile(self.client, SID, ITEM)
        self.assertTrue(result["history_observation"]["text_withheld"])
        self.assertIsNone(result["history_observation"]["text"])
        self.assertNotIn(SECRET, str(result))

    async def test_session_result_uses_only_session_api_and_latest_input(self):
        self.client.sessions.get = AsyncMock(return_value=SimpleNamespace(id=SID, status="idle"))
        self.client.sessions.list_items.return_value = page([
            user(), assistant(), dict(user(), id="item_later", response_id="resp_later"),
            assistant("resp_runner", id="msg_latest", phase="final_answer",
                      content=[{"type": "output_text", "text": "latest answer"}])])
        result = await reconcile(self.client, SID, None)
        self.assertEqual(result["scope"], "session")
        self.assertEqual(result["session_status"], "idle")
        self.assertFalse(result["completion_verified"])
        self.assertEqual(result["history_observation"]["text"], "latest answer")
        self.client.responses.get.assert_not_awaited()

    async def test_session_result_does_not_return_previous_turn_while_waiting(self):
        self.client.sessions.get = AsyncMock(return_value=SimpleNamespace(id=SID, status="running"))
        self.client.sessions.list_items.return_value = page([
            user(), assistant(), dict(user(), id="item_later", response_id="resp_later")])
        result = await reconcile(self.client, SID, None)
        self.assertEqual(result["session_status"], "running")
        self.assertIsNone(result["history_observation"])
        self.client.responses.get.assert_not_awaited()

    async def test_history_observation_requires_full_pagination(self):
        self.client.sessions.list_items.return_value = page([user(), assistant()], True)
        result = await reconcile(self.client, SID, ITEM, max_pages=1)
        self.assertIsNone(result["history_observation"])
        self.assertFalse(result["completion_verified"])

    async def test_invalid_id_no_read(self):
        with self.assertRaises(DispatchError):
            await reconcile(self.client, SID, SECRET)
        self.client.sessions.list_items.assert_not_awaited()


class GateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.gate = WriteGate("https://example.invalid")
        self.body = {"agent_id": "ag_fixture", "host_id": "host_fixture",
                     "workspace": "/tmp/fixture"}

    def request(self, method="POST", path="/v1/sessions", body=None):
        return SimpleNamespace(method=method, url="https://example.invalid"+path,
                               content=json.dumps(self.body if body is None else body).encode())

    async def test_exact_write_once(self):
        with self.gate.permit("/v1/sessions", self.body):
            await self.gate(self.request())
            with self.assertRaises(DispatchError):
                await self.gate(self.request())

    async def test_unarmed_write(self):
        with self.assertRaises(DispatchError):
            await self.gate(self.request())

    async def test_wrong_body_consumes_permit(self):
        with self.gate.permit("/v1/sessions", self.body):
            with self.assertRaises(DispatchError):
                await self.gate(self.request(body=dict(self.body, host_id="host_other")))
            with self.assertRaises(DispatchError):
                await self.gate(self.request())

    async def test_wrong_destination(self):
        with self.gate.permit("/v1/sessions", self.body):
            with self.assertRaises(DispatchError):
                await self.gate(self.request(path="/v1/sessions?x=1"))

    async def test_cross_origin_get(self):
        request = self.request(method="GET")
        request.url = "https://other.example.invalid/v1/info"
        with self.assertRaises(DispatchError):
            await self.gate(request)

    async def test_delete_blocked(self):
        with self.assertRaises(DispatchError):
            await self.gate(self.request(method="DELETE"))

    async def test_redirect_on_post_blocked(self):
        with self.assertRaises(DispatchError):
            await reject_write_redirect(SimpleNamespace(request=self.request(), status_code=307))

    async def test_get_allowed(self):
        await self.gate(self.request(method="GET", path="/v1/info"))
