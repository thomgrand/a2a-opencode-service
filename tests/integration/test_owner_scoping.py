"""Owner-scoped conversation isolation against a mock OpenCode server.

The context-to-session map and the task lookups are keyed by the caller - the
API key's owner. One test per boundary: a foreign key's context id starts a
fresh session, the same key continues its own conversation, the keyless scope
is one shared scope, and a foreign key can neither read nor cancel another
key's task. The registry's owner-scoped lookups are checked directly below.
"""

import pytest
from a2a.types import TaskState

from a2a_opencode.registry import TaskRegistry
from tests.conftest import _bearer, _message, _scenario, _start_a_held_task, _task_of, make_sidecar
from tests.mock_oc.app import hold_turn, text_turn

# -- the context map -------------------------------------------------------


@pytest.mark.asyncio
async def test_a_foreign_context_id_starts_a_fresh_session() -> None:
    """Key B's send on key A's context id opens a new session, not A's."""
    async with make_sidecar(_scenario(), api_keys=["key-a", "key-b"]) as sidecar:
        await sidecar.mock.wait_for_stream()
        first = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}, headers=_bearer("key-a")))
        assert len(sidecar.mock.state.sessions) == 1

        _task_of(
            await sidecar.result(
                "SendMessage",
                {"message": _message("from b", context_id=first["contextId"])},
                headers=_bearer("key-b"),
            )
        )
        prompts = sidecar.mock.state.prompts
        assert len(sidecar.mock.state.sessions) == 2
        assert prompts[-1]["session_id"] != prompts[0]["session_id"], prompts

        foreign = await sidecar.rpc("GetTask", {"id": first["id"]}, headers=_bearer("key-b"))
        assert foreign.json()["error"]["code"] == -32001, foreign.json()
        own = await sidecar.result("GetTask", {"id": first["id"]}, headers=_bearer("key-a"))
        assert own["id"] == first["id"]
        assert own["status"]["state"] == "TASK_STATE_COMPLETED"


@pytest.mark.asyncio
async def test_the_same_key_continues_its_own_conversation() -> None:
    """A second send on the same context id reuses the key's own session."""
    async with make_sidecar(_scenario(turns=[text_turn(), text_turn()]), api_keys=["key-a", "key-b"]) as sidecar:
        await sidecar.mock.wait_for_stream()
        first = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}, headers=_bearer("key-a")))
        _task_of(
            await sidecar.result(
                "SendMessage",
                {"message": _message("again", context_id=first["contextId"])},
                headers=_bearer("key-a"),
            )
        )
        assert len(sidecar.mock.state.sessions) == 1
        prompts = sidecar.mock.state.prompts
        assert len(prompts) == 2
        assert prompts[0]["session_id"] == prompts[1]["session_id"], prompts


@pytest.mark.asyncio
async def test_without_keys_every_caller_shares_one_scope() -> None:
    """Without API keys every caller maps its context id to the same session."""
    async with make_sidecar(_scenario(turns=[text_turn(), text_turn()])) as sidecar:
        await sidecar.mock.wait_for_stream()
        first = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
        _task_of(await sidecar.result("SendMessage", {"message": _message("again", context_id=first["contextId"])}))
        assert len(sidecar.mock.state.sessions) == 1
        prompts = sidecar.mock.state.prompts
        assert len(prompts) == 2
        assert prompts[0]["session_id"] == prompts[1]["session_id"], prompts


# -- task-id lookups -------------------------------------------------------


@pytest.mark.asyncio
async def test_a_foreign_key_cannot_cancel_another_keys_task() -> None:
    """A foreign cancel is a TaskNotFound - the held turn keeps running."""
    async with make_sidecar(_scenario(turns=[hold_turn()]), api_keys=["key-a", "key-b"]) as sidecar:
        await sidecar.mock.wait_for_stream()
        task_id, reader = await _start_a_held_task(sidecar, headers=_bearer("key-a"))
        try:
            response = await sidecar.rpc("CancelTask", {"id": task_id}, headers=_bearer("key-b"))
            body = response.json()
            assert body["error"]["code"] == -32001, body
            assert sidecar.mock.state.interrupts == [], sidecar.mock.state.interrupts

            listed = await sidecar.result("ListTasks", {}, headers=_bearer("key-a"))
            assert len(listed["tasks"]) == 1
            assert listed["tasks"][0]["id"] == task_id
            assert listed["tasks"][0]["status"]["state"] == "TASK_STATE_WORKING"
        finally:
            reader.cancel()


# -- the registry ----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_registry_scopes_its_lookups_by_owner() -> None:
    """Task-id and context-id lookups honor the owner of a binding."""
    registry = TaskRegistry()
    binding = await registry.create("task-1", "ses-1", "build", "ctx-1", owner="a")
    assert registry.find("task-1", owner="b") is None
    assert registry.find("task-1", owner="a") is binding
    with pytest.raises(KeyError):
        registry.get("task-1", owner="b")

    await registry.set_state("task-1", TaskState.TASK_STATE_WORKING)
    own = registry.find("task-1", owner="a")
    assert own is not None
    assert own.state == TaskState.TASK_STATE_WORKING

    registry.bind_context("a", "ctx-1", "ses-1")
    assert registry.context_session("a", "ctx-1") == "ses-1"
    assert registry.context_session("b", "ctx-1") is None

    registry.bind_context("b", "ctx-1", "ses-2")
    assert registry.context_session("a", "ctx-1") == "ses-1"
    assert registry.context_session("b", "ctx-1") == "ses-2"


@pytest.mark.asyncio
async def test_removing_a_registry_binding_forgets_the_task() -> None:
    """A removed binding is unknown again - owner or not."""
    registry = TaskRegistry()
    await registry.create("task-1", "ses-1", "build", "ctx-1", owner="a")
    await registry.remove("task-1")
    assert registry.find("task-1") is None
