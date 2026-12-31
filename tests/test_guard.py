import asyncio
import time
from importlib import import_module
from types import SimpleNamespace

import pytest

from hermes_sdk.models import AccountUsage, UsageWindow


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """The waiting task naps for no time, but still gives other tasks their turn."""
    real = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: real(0.01))


def live(test):
    return lambda make: asyncio.run(asyncio.wait_for(test(make), 10))


async def until(check, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        await asyncio.sleep(0)
    return False


async def paused(world, *messages):
    world.run("on")
    world.use(97)
    for message in messages or ("work",):
        world.turn(message)


def test_off_by_default_and_reads_nothing(make):
    world = make()
    with world.host:
        world.use(99)
        assert world.turn() is None and world.tool() is None and world.models.reads == 0


@live
async def test_pauses_at_the_limit_and_tells_the_goal_judge_how_long(make):
    world = make()
    async with world.host:
        world.run("on")
        world.use(94.9)
        assert world.turn() is None
        world.use(95)
        block = world.turn("fix the bug")
        assert block["action"] == "block" and "Session is at 95%" in block["message"]
        seconds = int(block["message"].split("I am rate-limited and must wait ")[1].split()[0])
        assert 0 < seconds < world.state["pause"]["until"] - time.time()  # the goal is awake when the chat continues


@live
async def test_continues_once_with_everything_held(make):
    world = make()
    async with world.host:
        await paused(world, "first", "second", "second")
        world.use(2)
        world.due()
        assert await until(lambda: world.session.injected)
        (sent,) = world.session.injected
        assert sent.endswith("first\n\nsecond") and world.state["pause"]["phase"] == "sent"
        assert world.turn(sent) is None and "pause" not in world.state
        world.end(completed=True)
        assert world.state == {"on": True}
        assert world.turn("next") is None and len(world.session.injected) == 1


@live
async def test_an_accepted_message_that_never_starts_is_not_sent_again(make):
    world = make()
    async with world.host:
        await paused(world)
        world.use(1)
        world.due()
        assert await until(lambda: world.session.injected)
        world.open()
        await until(lambda: False, 0.1)
        assert len(world.session.injected) == 1 and "has not started yet" in world.run()


@pytest.mark.parametrize("cause", ["permission", "isolation"])
def test_a_refused_continue_says_why_and_is_retried_on_open(make, cause):
    async def scene():
        world = make()
        async with world.host:
            accept = world.session._inject
            if cause == "permission":
                world.session._inject = lambda text: False
                world.host._session = world.session.to_session_service()
            await paused(world)
            if cause == "isolation":
                world.session.key = ""  # the plugin host forgets the chat once the hook has returned
            world.use(1)
            world.due()
            assert await until(lambda: world.state["pause"]["phase"] == "refused")
            assert not world.session.injected and "allow_gateway_injection" in world.run()
            world.session._inject, world.session.key = accept, "agent:main:local:dm:local-1"
            world.host._session = world.session.to_session_service()
            world.open()
            assert world.session.injected

    asyncio.run(asyncio.wait_for(scene(), 10))


@live
async def test_waits_on_while_the_window_is_still_full(make):
    world = make()
    async with world.host:
        await paused(world)
        world.models.reset_at = time.time() + 9000
        world.due()
        assert await until(lambda: world.state["pause"]["until"] > time.time() + 8000)
        assert not world.session.injected


@live
async def test_a_message_after_the_reset_brings_the_held_ones_along(make):
    world = make()
    async with world.host:
        await paused(world, "old request")
        world.use(3)
        assert "old request" in world.turn("new request")["context"] and "pause" not in world.state
        await until(lambda: False, 0.1)
        assert not world.session.injected


@live
async def test_limit_in_the_middle_of_a_turn(make):
    world = make()
    async with world.host:
        world.run("on")
        world.end(failed=True)
        world.end(failed=True, failure_resets_at=time.time() + 3 * 86400)
        assert "pause" not in world.state  # a plain error and a weekly limit are left alone
        world.end(failed=True, failure_resets_at=time.time() + 600)
        world.due()
        assert await until(lambda: world.session.injected)
        assert "Continue where you left off" in world.session.injected[0]


@live
async def test_stops_after_running_into_the_limit_again_and_again(make):
    world = make()
    async with world.host:
        world.run("on")
        for count in range(1, 6):
            world.end(failed=True, failure_resets_at=time.time() + 600)
            world.due()
            assert await until(lambda: len(world.session.injected) == count)
            assert world.turn(world.session.injected[-1]) is None
        world.end(failed=True, failure_resets_at=time.time() + 600)
        world.due()
        assert await until(lambda: world.state["pause"]["phase"] == "stopped")
        assert len(world.session.injected) == 5 and "5 times in a row" in world.run()
        world.turn("try again")
        assert "tries" not in world.state


@pytest.mark.parametrize("stop", ["off", "new", "deleted"])
def test_nothing_is_sent_after(make, stop):
    async def scene():
        world = make()
        async with world.host:
            await paused(world)
            world.use(1)
            if stop == "off":
                world.run("off")
            elif stop == "new":
                world.host.fire_hook(
                    "on_session_reset",
                    {"session_id": "x", "old_session_id": "local-1", "new_session_id": "x", "platform": "local"},
                )
            else:
                world.host.fire_hook("on_session_delete", {"session_id": "local-1", "reason": "delete"})
            await until(lambda: not world.guard._waiting)
            assert not world.session.injected
            assert world.state == {"off": {"on": False}, "new": {"on": True}, "deleted": {}}[stop]

    asyncio.run(asyncio.wait_for(scene(), 10))


@live
async def test_a_pause_from_before_a_restart_goes_on_when_the_chat_is_opened(make):
    pause = {
        "phase": "waiting",
        "until": time.time() - 5,
        "provider": "prov",
        "model": "model-a",
        "held": ["typed before"],
    }
    make()
    slot = import_module("quota_guard_under_test.guard").slot("local-1")
    world = make(state={slot: {"on": True, "pause": pause}})
    async with world.host:
        world.open()
        assert world.session.injected[0].endswith("typed before")


@live
async def test_goal_prompts_are_held_once_and_never_beside_the_users_words(make):
    world = make()
    goal = "[Continuing toward your standing goal]\nGoal: x"
    async with world.host:
        await paused(world, goal, goal + " (attempt 2)")
        assert world.state["pause"]["held"] == [goal]


def test_attachments_are_named_not_kept(make):
    make()
    plain = import_module("quota_guard_under_test.guard").plain
    assert plain([{"type": "text", "text": "look"}, {"type": "image_url"}]).startswith("look\n(An attachment")
    assert plain(None) == ""


def test_unreadable_usage_never_blocks(make):
    world = make()
    with world.host:
        world.run("on")
        world.use(None)
        assert world.turn() is None and world.tool() is None and "reports no short usage window" in world.run()


def test_subagents_are_refused_first_and_by_the_provider_they_use(make):
    world = make()
    with world.host:
        world.run("on")
        world.use(93)
        assert world.turn() is None
        assert world.tool(tasks=[])["action"] == "block" and world.tool(action="continue")["action"] == "block"
        assert world.tool(action="list") is None and world.tool("terminal") is None
        world.backends.delegation = {"provider": "other", "model": "cheap"}
        assert "of other" in world.tool()["message"]


def test_subagents_forks_and_unknown_providers_are_not_paused(make):
    world = make(settings={"default_enabled": True})
    with world.host:
        world.use(99)
        assert world.turn(model="some-other-model") is None
        world.session.delegated_child = True
        assert world.turn() is None
        world.session.delegated_child, world.session.fork_origin = False, "background_review"
        assert world.turn() is None


def test_provider_is_the_one_of_the_last_request(make):
    world = make()
    with world.host:
        route = world.guard._route
        assert route("local-1") == ("prov", "model-a") and route("local-1", "never-seen") == ("", "never-seen")
        ctx = SimpleNamespace(session=world.session.to_session_service())
        world.guard.request_started(ctx, SimpleNamespace(session_id="local-1", provider="p2", model="m2"))
        assert route("local-1") == route("local-1", "m2") == ("p2", "m2")
        assert route("local-1", "model-a") == ("prov", "model-a")


def test_anthropic_one_percent_is_not_a_full_window(make):
    world = make()
    with world.host:

        def read(used, provider="anthropic"):
            world.models.used = used
            return world.guard._read(provider, "claude", fresh=True).used

        assert [read(100), read(60), read(100), read(100)] == [1, 60, 100, 100]
        world.models.reset_at += 18000  # a new window begins
        assert read(100) == 1 and read(100, "openai-codex") == 100


def test_window_choice(make):
    make()
    short_window = import_module("quota_guard_under_test.usage").short_window

    def pick(model, *rows):
        reading = short_window(AccountUsage("p", "p", 0, windows=tuple(UsageWindow(*row) for row in rows)), model)
        return reading and (reading.label, reading.used)

    both = (("Gemini (5h)", 90.0), ("Gemini (weekly)", 99.0), ("Claude/GPT (5h)", 20.0))
    assert pick("gemini-4-neon", *both) == ("Gemini (5h)", 90)
    assert pick("claude-opus-5-6", *both) == ("Claude/GPT (5h)", 20)
    assert pick("mystery", *both) == ("Gemini (5h)", 90)
    assert pick("x", ("Current session", 5.0), ("Current week", 80.0)) == ("Current session", 5)
    assert pick("x", ("Weekly", 80.0), ("Monthly allowance", 99.0)) is None
    assert pick("x", ("Session", 80.0, None, "", "model")) is None
    assert short_window(None, "x") is None


def test_command_and_rpc(make):
    world = make()
    with world.host:
        assert "is off" in world.run() and "is on" in world.run("ON") and "is on" in world.run("status")
        assert "stop at 80%, new turns pause at 85%" in world.run("threshold 80 85%")
        for wrong in ("threshold 95 90", "threshold a b", "threshold 5", "help"):
            assert world.run(wrong).startswith("Quota Guard pauses")
        assert "stop at 92%" in world.run("threshold reset")
        rpc = {item.name: item.callback for item in world.module.plugin.extensions}
        call = SimpleNamespace(session_id="local-1")
        assert (
            rpc["status"](call, {})["enabled"] is True and rpc["toggle"](call, {"enabled": False})["enabled"] is False
        )
