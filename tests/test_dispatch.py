"""Offline dispatch tests. No SDK, network, secrets or real agents."""
import asyncio
import sqlite3
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from omnigent_ctl.dispatch import DispatchError, Engine, Journal, Target, _SDKTransport

OP = "11111111111111111111111111111111"
HOST = "host_fixture"
AGENT = "ag_fixture"
SID = "conv_fixture"
ITEM = "item_fixture"
RUNNER = "runner_token_synthetic"
TARGET = Target(OP, HOST, AGENT, "codex", "fixture-model", "/tmp/fixture")


def snapshot(**changes):
    data = dict(id=SID, host_id=HOST, agent_id=AGENT, harness="codex",
                llm_model="fixture-model", archived=False, status="idle",
                host_online=True, runner_ready=True)
    data.update(changes)
    return data


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.journal = Journal(self.db)
        self.transport = Mock()
        self.host = dict(host_id=HOST, status="online", sandbox_provider=None,
                         configured_harnesses={"codex": True})
        self.transport.hosts = AsyncMock(return_value=[self.host])
        self.transport.agents = AsyncMock(return_value=[
            SimpleNamespace(id=AGENT, harness="codex")])
        self.transport.create = AsyncMock(return_value=SID)
        self.transport.snapshot = AsyncMock(return_value=snapshot())
        self.transport.send = AsyncMock(return_value={"queued": True, "item_id": ITEM})
        allowed = {TARGET, replace(TARGET, operation_id="22222222222222222222222222222222")}
        self.policy = AsyncMock(
            side_effect=lambda target, phase: target in allowed and phase in {"create", "send", "continue"}
        )
        self.engine = Engine(self.transport, self.journal, self.policy,
                             timeout=0.1, ready_timeout=0.02, poll_interval=0.001)

    async def run_task(self, **kwargs):
        return await self.engine.dispatch(TARGET, "fixture prompt", execute=True, **kwargs)

    async def test_create_send_once(self):
        result = await self.run_task()
        self.assertEqual((result.stage, result.session_id, result.item_id),
                         ("accepted", SID, ITEM))
        self.transport.create.assert_awaited_once_with(TARGET)
        self.transport.send.assert_awaited_once_with(SID, "fixture prompt")
        self.assertEqual(self.policy.await_args_list[0].args, (TARGET, "create"))
        self.assertEqual(self.policy.await_args_list[1].args, (TARGET, "send"))
        self.assertEqual(self.journal.get(OP), result)
        self.assertNotIn(RUNNER, str(result))

    async def test_explicit_intent_required(self):
        with self.assertRaisesRegex(DispatchError, "execution intent"):
            await self.engine.dispatch(TARGET, "fixture")
        self.policy.assert_not_awaited()
        self.transport.create.assert_not_awaited()

    async def test_unknown_cost_prevents_create(self):
        self.policy.side_effect = [False]
        with self.assertRaisesRegex(DispatchError, "cost unverified"):
            await self.run_task()
        self.assertIsNone(self.journal.get(OP))
        self.transport.create.assert_not_awaited()

    async def test_offline_prevents_create(self):
        self.host["status"] = "offline"
        with self.assertRaisesRegex(DispatchError, "not available"):
            await self.run_task()
        self.transport.create.assert_not_awaited()

    async def test_managed_prevents_create(self):
        self.host["sandbox_provider"] = "fixture"
        with self.assertRaisesRegex(DispatchError, "external"):
            await self.run_task()
        self.transport.create.assert_not_awaited()

    async def test_duplicate_host_prevents_create(self):
        self.transport.hosts.return_value = [self.host, self.host]
        with self.assertRaisesRegex(DispatchError, "not uniquely"):
            await self.run_task()
        self.transport.create.assert_not_awaited()

    async def test_harness_not_ready(self):
        self.host["configured_harnesses"]["codex"] = "needs-auth"
        with self.assertRaisesRegex(DispatchError, "not configured"):
            await self.run_task()
        self.transport.create.assert_not_awaited()

    async def test_wrong_binding_blocks_send_and_retains_session(self):
        self.transport.snapshot.return_value = snapshot(host_id="host_other")
        with self.assertRaisesRegex(DispatchError, "pre-send"):
            await self.run_task()
        self.transport.send.assert_not_awaited()
        self.assertEqual(self.journal.get(OP).stage, "blocked")
        self.assertEqual(self.journal.get(OP).session_id, SID)

    async def test_wrong_model_blocks_send(self):
        self.transport.snapshot.return_value = snapshot(llm_model="other-model")
        with self.assertRaisesRegex(DispatchError, "pre-send"):
            await self.run_task()
        self.transport.send.assert_not_awaited()

    async def test_offline_runner_timeout(self):
        self.transport.snapshot.return_value = snapshot(runner_ready=False)
        with self.assertRaisesRegex(DispatchError, "pre-send"):
            await self.run_task()
        self.transport.create.assert_awaited_once()
        self.transport.send.assert_not_awaited()
        self.assertEqual(self.journal.get(OP).stage, "blocked")

    async def test_recheck_binding_before_send(self):
        self.transport.snapshot.side_effect = [
            snapshot(), snapshot(agent_id="ag_other")]
        with self.assertRaisesRegex(DispatchError, "pre-send"):
            await self.run_task()
        self.transport.send.assert_not_awaited()

    async def test_policy_rechecked_after_launch(self):
        self.policy.side_effect = [True, False]
        with self.assertRaisesRegex(DispatchError, "pre-send"):
            await self.run_task()
        self.transport.send.assert_not_awaited()

    async def test_write_ahead_and_unknown_create_no_retry(self):
        async def fail(_target):
            self.assertEqual(self.journal.get(OP).stage, "creating")
            raise TimeoutError(RUNNER)
        self.transport.create.side_effect = fail
        with self.assertRaisesRegex(DispatchError, "create outcome unknown") as ctx:
            await self.run_task()
        self.assertNotIn(RUNNER, str(ctx.exception))
        self.assertEqual(self.journal.get(OP).stage, "unknown_create")
        with self.assertRaisesRegex(DispatchError, "already recorded"):
            await self.run_task()
        self.transport.create.assert_awaited_once()
        self.transport.send.assert_not_awaited()

    async def test_unknown_send_never_replayed(self):
        async def fail(_sid, _prompt):
            self.assertEqual(self.journal.get(OP).stage, "sending")
            raise TimeoutError(RUNNER)
        self.transport.send.side_effect = fail
        with self.assertRaisesRegex(DispatchError, "message outcome unknown"):
            await self.run_task()
        self.assertEqual(self.journal.get(OP).stage, "unknown_send")
        self.assertEqual(self.journal.get(OP).session_id, SID)
        with self.assertRaisesRegex(DispatchError, "already recorded"):
            await self.run_task()
        self.transport.send.assert_awaited_once()

    async def test_unverified_ack_is_not_success(self):
        self.transport.send.return_value = {"queued": True, "item_id": RUNNER}
        with self.assertRaisesRegex(DispatchError, "message outcome unknown"):
            await self.run_task()
        self.assertEqual(self.journal.get(OP).stage, "unknown_send")

    async def test_continuation_does_not_create(self):
        result = await self.run_task(session_id=SID)
        self.assertEqual(result.stage, "accepted")
        self.transport.create.assert_not_awaited()
        self.transport.send.assert_awaited_once_with(SID, "fixture prompt")
        self.assertEqual(self.policy.await_args_list[0].args, (TARGET, "continue"))

    async def test_crash_record_prevents_replay(self):
        self.journal.claim(OP)
        self.journal.advance(self.journal.get(OP), "creating")
        # Reconstruct the engine against the existing journal.
        journal = Journal(self.db)
        self.engine = Engine(self.transport, journal, self.policy)
        with self.assertRaisesRegex(DispatchError, "already recorded"):
            await self.run_task()
        self.transport.create.assert_not_awaited()

    async def test_duplicate_accepted_operation_is_not_replayed(self):
        await self.run_task()
        with self.assertRaisesRegex(DispatchError, "already recorded"):
            await self.run_task()
        self.transport.create.assert_awaited_once()
        self.transport.send.assert_awaited_once()


    async def test_distinct_operation_cannot_send_to_reserved_session(self):
        first = await self.run_task(session_id=SID)
        second = replace(TARGET, operation_id="22222222222222222222222222222222")
        with self.assertRaisesRegex(DispatchError, "pre-send"):
            await self.engine.dispatch(second, "other prompt", execute=True, session_id=SID)
        self.transport.send.assert_awaited_once()
        self.assertEqual(first.stage, "accepted")
        self.assertEqual(self.journal.get(second.operation_id).stage, "blocked")

    async def test_reservation_survives_journal_reopen(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "journal.sqlite"
            db = sqlite3.connect(path)
            journal = Journal(db)
            journal.claim(OP)
            receipt = journal.advance(journal.get(OP), "created", session_id=SID)
            journal.reserve_session(receipt)
            db.close()
            db = sqlite3.connect(path)
            try:
                journal = Journal(db)
                other = "22222222222222222222222222222222"
                journal.claim(other)
                receipt = journal.advance(journal.get(other), "created", session_id=SID)
                with self.assertRaisesRegex(DispatchError, "already reserved"):
                    journal.reserve_session(receipt)
            finally:
                db.close()

    async def test_other_process_cannot_claim_reserved_session(self):
        import subprocess
        import sys
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as root:
            path = Path(root) / "test-journal.sqlite"
            with sqlite3.connect(path) as db:
                journal = Journal(db)
                journal.claim(OP)
                receipt = journal.advance(journal.get(OP), "created", session_id=SID)
                journal.reserve_session(receipt)
                child = """
import sqlite3
import sys
from omnigent_ctl.dispatch import DispatchError, Journal

with sqlite3.connect(sys.argv[1]) as db:
    journal = Journal(db)
    op = "22222222222222222222222222222222"
    journal.claim(op)
    receipt = journal.advance(journal.get(op), "created", session_id=sys.argv[2])
    try:
        journal.reserve_session(receipt)
    except DispatchError:
        sys.exit(0)
    sys.exit(1)
"""
                proc = await asyncio.to_thread(
                    subprocess.run, [sys.executable, "-c", child, str(path), SID],
                    capture_output=True, timeout=5,
                )
                self.assertEqual(proc.returncode, 0)
            db.close()

    async def test_verified_terminal_only_releases_matching_reservation(self):
        first = await self.run_task(session_id=SID)
        client = Mock()
        client.sessions.list_items = AsyncMock(return_value=SimpleNamespace(
            data=[{"id": ITEM, "role": "user", "type": "message", "response_id": "resp_fixture"}],
            has_more=False,
        ))
        client.responses.get = AsyncMock(return_value=SimpleNamespace(
            id="resp_fixture", conversation=SimpleNamespace(id=SID), status="in_progress",
        ))
        with self.assertRaises(DispatchError):
            await self.journal.release_terminal(first, client)
        client.responses.get.return_value.status = "completed"
        client.responses.get.return_value.conversation.id = "conv_wrong"
        with self.assertRaises(DispatchError):
            await self.journal.release_terminal(first, client)
        client.responses.get.return_value.conversation.id = SID
        await self.journal.release_terminal(first, client)
        second = replace(TARGET, operation_id="22222222222222222222222222222222")
        result = await self.engine.dispatch(second, "next prompt", execute=True, session_id=SID)
        self.assertEqual(result.stage, "accepted")
        self.assertEqual(self.transport.send.await_count, 2)


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_sdk_arguments_and_wire_payload(self):
        client = Mock()
        client.sessions.create_from_agent_id = AsyncMock(
            return_value=SimpleNamespace(id=SID))
        client.sessions.post_event = AsyncMock(return_value={"queued": True, "item_id": ITEM})
        adapter = _SDKTransport(client, "https://example.invalid")
        self.assertEqual(await adapter.create(TARGET), SID)
        client.sessions.create_from_agent_id.assert_awaited_once_with(
            AGENT, host_id=HOST, host_type="external", workspace="/tmp/fixture")
        await adapter.send(SID, "fixture")
        client.sessions.post_event.assert_awaited_once_with(SID, {
            "type": "message", "data": {
                "role": "user", "content": [{"type": "input_text", "text": "fixture"}]}})

    async def test_sse_disconnect_reconciles_but_never_claims_completion(self):
        async def events(_sid):
            yield SimpleNamespace(type="fixture", data={"secret": RUNNER})
            raise RuntimeError(RUNNER)
        client = Mock()
        client.sessions.stream = events
        adapter = _SDKTransport(client, "https://example.invalid")
        with patch.object(adapter, "snapshot", new=AsyncMock(return_value=snapshot())):
            result = await adapter.watch(SID)
        self.assertEqual(result["event_count"], 1)
        self.assertTrue(result["disconnected"])
        self.assertFalse(result["completion_verified"])
        self.assertNotIn(RUNNER, str(result))
