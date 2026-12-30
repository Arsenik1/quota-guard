import asyncio
import time
from types import SimpleNamespace

import pytest

from hermes_sdk.models import AccountUsage, UsageWindow


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """Naps in the waiting task take no time, but still give other tasks their turn."""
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


def test_off_by_default_and_reads_nothing(make):
    world = make()
    with world.host:
        world.use(99)
        assert world.turn() is None and world.tool() is None and world.models.reads == 0


@live
async def test_pauses_at_the_limit_and_says_so_to_the_goal_judge(make):
    world = make()
    async with world.host:
        world.run("on")
        world.use(94.9)
        assert world.turn() is None
        world.use(95)
        block = world.turn("fix the bug")
        assert block["action"] == "block"
        assert "I am rate-limited and must wait" in block["message"] and "95%" in block["message"]
        seconds = int(block["message"].split("must wait ")[1].split()[0])
        assert world.state["pause"]["until"] - time.time() > seconds  # the goal wakes before the message arrives


@live
async def test_continues_once_with_the_held_messages(make):
    world = make()
    async with world.host:
        world.run("on")
        world.use(97)
        world.turn("first")
        world.turn("second")
        world.turn("second")
        world.use(2)
        world.due()
        assert await until(lambda: world.session.injected)
        sent, = world.session.injected
        assert sent.endswith("first\n\nsecond") and world.state["pause"]["phase"] == "sent"
        assert world.turn(sent) is None  # it arrived: the pause is over
        assert "pause" not in world.state
        world.end(completed=True)
        assert "tries" not in world.state
        assert world.turn("next") is None and len(world.session.injected) == 1


@live
async def test_accepted_but_lost_message_keeps_the_pause_and_is_not_sent_twice(make):
    world = make()
    async with world.host:
        world.run("on")
        world.use(97)
        world.turn("work")
        world.use(1)
        world.due()
        assert await until(lambda: world.session.injected)
        world.host.fire_hook("on_session_open", {"session_id": "local-1", "platform": "desktop", "reason": "resume"})
        await until(lambda: False, 0.1)
        assert len(world.session.injected) == 1
        assert "has not started yet" in world.run()


@live
async def test_refused_continue_explains_the_permission_and_retries_on_open(make):
    world = make()
    async with world.host:
        accept, world.session._inject = world.session._inject, lambda text: False
        world.host._session = world.session.to_session_service()
        world.run("on")
        world.use(97)
        world.turn("work")
        world.use(1)
        world.due()
        assert await until(lambda: world.state["pause"]["phase"] == "refused")
        assert "allow_gateway_injection" in world.run()
        world.session._inject = accept
        world.host._session = world.session.to_session_service()
        assert await until(lambda: not world.guard._armed)
        world.host.fire_hook("on_session_open", {"session_id": "local-1", "platform": "desktop", "reason": "resume"})
        assert await until(lambda: world.session.injected)


@live
async def test_waits_again_while_usage_is_still_high(make):
    world = make()
    async with world.host:
        world.run("on")
        world.use(97)
        world.turn("work")
        world.models.reset_at = time.time() + 9000
        world.due()
        assert await until(lambda: world.state["pause"]["until"] > time.time() + 8000)
        assert not world.session.injected


@live
async def test_own_message_during_a_pause_that_is_over_brings_the_held_ones_along(make):
    world = make()
    async with world.host:
        world.run("on")
        world.use(97)
        world.turn("old request")
        world.use(3)
        answer = world.turn("new request")
        assert "old request" in answer["context"] and "pause" not in world.state
        await until(lambda: False, 0.1)
        assert not world.session.injected


@live
async def test_limit_in_the_middle_of_a_turn(make):
    world = make()
    async with world.host:
        world.run("on")
        world.end(failed=True, failure_resets_at=time.time() + 600)
        world.due()
        assert await until(lambda: world.session.injected)
        assert "Continue where you left off" in world.session.injected[0]


@live
async def test_weekly_limit_and_plain_errors_are_left_alone(make):
    world = make()
    async with world.host:
        world.run("on")
        world.end(failed=True, failure_resets_at=time.time() + 3 * 86400)
        world.end(failed=True)
        assert "pause" not in world.state


@live
async def test_stops_after_hitting_the_limit_again_and_again(make):
    world = make()
    async with world.host:
        world.run("on")
        for round_ in range(world.module.guard.MAX_TRIES):
            world.end(failed=True, failure_resets_at=time.time() + 600)
            world.due()
            assert await until(lambda: len(world.session.injected) == round_ + 1)
            assert world.turn(world.session.injected[-1]) is None
        world.end(failed=True, failure_resets_at=time.time() + 600)
        world.due()
        assert await until(lambda: world.state["pause"]["phase"] == "stopped")
        assert len(world.session.injected) == 5 and "stopped" in world.run()


@live
async def test_off_new_and_auto_resume_false_send_nothing(make):
    for stop in ("off", "new", "setting"):
        world = make(settings={"auto_resume": False} if stop == "setting" else None)
        async with world.host:
            world.run("on")
            world.use(97)
            world.turn("work")
            world.use(1)
            if stop == "off":
                world.run("off")
            elif stop == "new":
                world.host.fire_hook("on_session_reset", {"session_id": "local-1", "old_session_id": "local-1",
                                                          "new_session_id": "x", "platform": "local"})
            else:
                world.due()
                assert await until(lambda: world.state["pause"]["phase"] == "ready")
            await until(lambda: False, 0.1)
            assert not world.session.injected
            assert stop != "new" or world.state == {"on": True}


@live
async def test_after_a_restart_the_wait_starts_on_open_and_finds_the_message(make):
    pause = {"id": "p", "until": time.time() - 5, "phase": "waiting", "session": "s9", "tries": 0,
             "route": ["prov", "model-a"]}
    slot = make().module.guard.Guard._slot("local-1")
    world = make(state={slot: {"on": True, "pause": pause}})
    world.sessions.last = {"user": SimpleNamespace(text="typed before the restart"),
                           "assistant": SimpleNamespace(text="x **Paused by Quota Guard**: x")}
    async with world.host:
        world.host.fire_hook("on_session_open", {"session_id": "local-1", "platform": "desktop", "reason": "resume"})
        assert await until(lambda: world.session.injected)
        assert world.session.injected[0].endswith("typed before the restart")


@live
async def test_goal_prompts_are_held_once_and_never_beside_the_users_words(make):
    world = make()
    async with world.host:
        world.run("on")
        world.use(97)
        goal = "[Continuing toward your standing goal]\nGoal: x"
        world.turn(goal)
        world.turn(goal + " (attempt 2)")
        assert world.guard._held["local-1"] == [goal]


def test_unreadable_usage_never_blocks(make):
    world = make()
    with world.host:
        world.run("on")
        world.models.fail = True
        world.guard._usage = {}
        assert world.turn() is None and world.tool() is None


def test_subagents_are_refused_first_and_by_the_provider_they_use(make):
    world = make()
    with world.host:
        world.run("on")
        world.use(93)
        assert world.turn() is None
        assert world.tool(tasks=[])["action"] == "block" and world.tool(action="continue")["action"] == "block"
        assert world.tool(action="list") is None and world.tool("terminal") is None
        asked = []
        world.guard.read = lambda provider, model, **_: asked.append((provider, model))
        world.backends.delegation = {"provider": "other", "model": "cheap"}
        assert world.tool() is None and asked == [("other", "cheap")]


def test_subagents_forks_and_unknown_routes_are_not_paused(make):
    world = make(settings={"default_enabled": True})
    with world.host:
        world.use(99)
        assert world.turn(model="some-other-model") is None  # provider not known yet
        world.session.delegated_child = True
        assert world.turn() is None
        world.session.delegated_child, world.session.fork_origin = False, "background_review"
        assert world.turn() is None


def test_provider_comes_from_the_last_request_and_survives_a_restart(make):
    world = make()
    with world.host:
        world.run("on")
        world.guard.request_started(SimpleNamespace(session=world.session.to_session_service()), "p2", "m2", "local-1")
        assert world.guard._route("local-1", "m2") == ("p2", "m2")
        world.guard._routes.clear()
        assert world.guard._route("local-1", "m2") == ("p2", "m2")
        assert world.guard._route("local-1", "model-a") == ("prov", "model-a")
        assert world.guard._route("local-1", "never-seen") == ("", "never-seen")


def test_anthropic_one_percent_is_not_a_full_window(make):
    world = make()
    with world.host:
        world.use(100)
        assert world.guard.read("anthropic", "claude", fresh=True).used == 1
        world.use(60)
        assert world.guard.read("anthropic", "claude", fresh=True).used == 60
        world.use(100)
        assert world.guard.read("anthropic", "claude", fresh=True).used == 100
        world.models.reset_at += 18000  # a new window begins
        assert world.guard.read("anthropic", "claude", fresh=True).used == 1
        assert world.guard.read("openai-codex", "gpt", fresh=True).used == 100


def test_window_choice():
    from quota_guard_under_test.usage import short_window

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
        assert "is off" in world.run() and "is on" in world.run("on")
        assert "stop at 80%" in world.run("threshold 80 85%")
        for wrong in ("threshold 95 90", "threshold a b", "threshold 5"):
            assert "Use `/quota-guard threshold" in world.run(wrong)
        assert "stop at 92%" in world.run("threshold reset")
        assert world.run("help").startswith("**/quota-guard**")
        rpc = {item.name: item.callback for item in world.module.plugin.extensions if hasattr(item, "callback")}
        call = SimpleNamespace(session_id="local-1", services=world.services.to_services())
        assert rpc["status"](call, {})["enabled"] is True
        changed = rpc["set"](call, {"enabled": False, "limits": [50, 60]})
        assert (changed["enabled"], changed["turn_threshold"]) == (False, 60)
        with pytest.raises(ValueError):
            rpc["set"](call, {"limits": [60, 50]})
