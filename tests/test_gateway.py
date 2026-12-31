"""The plugin in a real, throwaway Hermes gateway with a fake model provider. Uses no account and no network.

Needs a Hermes checkout with its tests: HERMES_REPO, else ~/.hermes/hermes-agent. Skipped without one.
"""

import asyncio
import json
import os
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO = Path(os.environ.get("HERMES_REPO") or Path.home() / ".hermes/hermes-agent").resolve()
if not (REPO / "tests/gateway/fixtures/local_recovery_probe.py").is_file():
    pytest.skip("needs a Hermes checkout", allow_module_level=True)
sys.path.insert(0, str(REPO))
from tests.gateway.fixtures.local_recovery_probe import child_env, daemon, rpc, websocket

PROVIDER = """
import json, time
from pathlib import Path
from hermes_sdk.models import AccountUsage, UsageWindow
from providers import register_provider
from providers.base import ProviderProfile

class Profile(ProviderProfile):
    def fetch_account_usage(self, *, base_url=None, api_key=None):
        now = json.loads(Path(WORLD).read_text())
        return AccountUsage(self.name, "Fake", time.time(), windows=(
            UsageWindow("Session", now["used"], now["reset_at"]), UsageWindow("Weekly", 99.0, time.time() + 9e5)))

register_provider(Profile(name="fake-sub", display_name="Fake", api_mode="chat_completions", auth_type="api_key",
                          env_vars=("FAKE_SUB_API_KEY",), base_url=URL))
"""


FAKE_USAGE = """

def _fake_usage(provider):
    import json
    from hermes_sdk.models import AccountUsage, UsageWindow
    now = json.loads(open({world!r}).read())
    return AccountUsage(provider, "Fake", time.time(), windows=(UsageWindow("Session", now["used"], now["reset_at"]),))
"""


class Model(BaseHTTPRequestHandler):
    """An OpenAI-style endpoint that also plays the goal judge."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.answer(200, {"object": "list", "data": [{"id": "m", "object": "model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "messages" not in body:
            return self.answer(404, {})  # Hermes asks a custom endpoint what kind of server it is
        now, seen = self.server.gateway.now(), [str(m.get("content")) for m in body["messages"]]
        judge = "strict judge" in seen[0]
        if now.get("limit") and not judge:
            return self.answer(
                429,
                {
                    "error": {
                        "type": "usage_limit_reached",
                        "resets_at": now["reset_at"],
                        "message": "The usage limit has been reached",
                    }
                },
            )
        text = "Did some work."
        if judge:
            wait = seen[-1].split("must wait ")
            text = json.dumps(
                {"verdict": "wait", "wait_for_seconds": int(wait[1].split()[0]), "reason": "limit"}
                if len(wait) > 1
                else {"verdict": "done", "reason": "finished"}
            )
        self.server.gateway.seen.append((judge, seen[-1]))
        message = {"role": "assistant", "content": text}
        if body.get("stream"):
            chunk = {"id": "x", "choices": [{"index": 0, "delta": message, "finish_reason": "stop"}]}
            return self.answer(200, f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n", "text/event-stream")
        self.answer(
            200,
            {
                "id": "x",
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
            },
        )

    def answer(self, status, body, kind="application/json"):
        data = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Gateway:
    def __init__(self, tmp_path, isolation="in_process", allow=True):
        self.home, self.user, self.world = (tmp_path / name for name in ("home", "user", "world"))
        for path in (self.home, self.user, self.world):
            path.mkdir(mode=0o700)
        plugin = self.home / "plugins/quota-guard"
        shutil.copytree(ROOT, plugin, ignore=shutil.ignore_patterns("tests", ".git", "__pycache__", ".*"))
        guard = plugin / "guard.py"
        # The tests cannot wait minutes.
        source = (
            guard.read_text().replace("READ_EVERY = 60\n", "READ_EVERY = 0\n").replace("MARGIN = 60\n", "MARGIN = 5\n")
        )
        hosted = isolation == "host"
        if hosted:  # a fake provider plugin needs the installed runtime there, so only the reading is faked
            source = source.replace("self._services.models.account_usage(provider)", "_fake_usage(provider)")
            source += FAKE_USAGE.format(world=str(self.world / "world.json"))
        guard.write_text(source)
        provider = self.home / "plugins/fake-sub"
        if not hosted:
            provider.mkdir()
            (provider / "plugin.yaml").write_text(
                "name: fake-sub\nversion: 1.0.0\ndescription: test provider\nkind: model-provider\nrequires_env: [FAKE_SUB_API_KEY]\n"
            )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.server.gateway, self.seen = self, []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.server.server_port}/v1"
        if not hosted:
            (provider / "__init__.py").write_text(
                f"URL, WORLD = {url!r}, {str(self.world / 'world.json')!r}\n" + PROVIDER
            )
        (self.home / "config.yaml").write_text(
            json.dumps(
                {
                    "gateway": {"multiplex_profiles": False},
                    "model": {"provider": "custom", "default": "m", "base_url": url}
                    if hosted
                    else {"provider": "fake-sub", "default": "m"},
                    "auxiliary": {
                        "title_generation": {"enabled": False},
                        "goal_judge": {"provider": "fake-sub", "model": "m"},
                    },
                    "agent": {"api_max_retries": 1},
                    "platform_toolsets": {"cli": []},
                    "plugins": {
                        "isolation": isolation,
                        "enabled": ["quota-guard"] if hosted else ["fake-sub", "quota-guard"],
                        "entries": {"quota-guard": {"allow_gateway_injection": allow}},
                    },
                }
            )
        )
        (self.home / ".env").write_text("FAKE_SUB_API_KEY=not-a-real-key\n")
        self.env = child_env()
        self.env.update(
            HOME=str(self.user),
            USERPROFILE=str(self.user),
            HERMES_HOME=str(self.home),
            PYTHONPATH=str(REPO),
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONUNBUFFERED="1",
            OPENAI_API_KEY="not-a-real-key",
        )
        self.set(used=10.0, reset_at=time.time() + 9000)

    def now(self):
        return json.loads((self.world / "world.json").read_text())

    def set(self, **changes):
        path = self.world / "world.json"
        path.with_suffix(".new").write_text(json.dumps({**(self.now() if path.exists() else {}), **changes}))
        path.with_suffix(".new").replace(path)

    def calls(self, judge=False):
        return [text for by_judge, text in self.seen if by_judge is judge]

    def run(self, *lives):
        """One gateway process per argument, on the same home, so a second one is a restart. A tuple gives
        each of its scenes a client connection of its own."""
        for life in lives:
            with daemon(REPO, self.home, self.env, barrier=False) as (_, desc):

                async def play(life=life, desc=desc):
                    for scene in life if isinstance(life, tuple) else (life,):
                        async with websocket(self.home, desc) as ws:
                            await scene(Chat(ws, self))

                try:
                    asyncio.run(play())
                except (AssertionError, TimeoutError, KeyError) as exc:
                    log = (self.home / "restart.log").read_text()[-5000:]
                    raise AssertionError(f"{exc!r}\ncalls: {self.calls()}\n{log}") from exc


class Chat:
    def __init__(self, ws, gateway):
        self.ws, self.gateway = ws, gateway

    async def ask(self, method, **params):
        reply = await rpc(self.ws, method, **params)
        assert "result" in reply, reply
        return reply["result"]

    async def create(self):
        made = await self.ask("session.create", request_id="c", source="gui", toolsets=[], cwd=str(self.gateway.user))
        self.gateway.sid = made["session_id"]
        return self

    async def say(self, text):
        await self.ask("prompt.submit", session_id=self.gateway.sid, input_id=text[:40], text=text)

    async def guard(self, method="status", **params):
        return await self.ask(f"plugin.quota-guard.{method}", session_id=self.gateway.sid, **params)

    async def slash(self, command):
        return json.dumps(
            await self.ask("slash.exec", session_id=self.gateway.sid, command=command), ensure_ascii=False
        )

    async def until(self, check, seconds=25):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            value = check()
            if value := (await value if asyncio.iscoroutine(value) else value):
                return value
            await asyncio.sleep(0.2)
        raise AssertionError(f"timed out: {await self.guard()}")

    async def phase(self, wanted):
        async def check():
            return (await self.guard())["phase"] == wanted

        await self.until(check)

    async def history(self):
        return json.dumps(
            (await self.ask("session.resume", session_id=self.gateway.sid))["messages"], ensure_ascii=False
        )


def paused_on_second(gateway):
    async def scene(chat):
        await chat.create()
        assert "is on" in await chat.slash("quota-guard on")
        await chat.say("first request")
        await chat.until(lambda: gateway.calls() == ["first request"])
        assert (await chat.guard())["enabled"] is True  # Desktop and the slash command mean the same chat
        gateway.set(used=97.0, reset_at=time.time() + 6)
        await chat.say("second request")
        await chat.phase("waiting")
        assert len(gateway.calls()) == 1 and "I am rate-limited" in await chat.history()
        gateway.set(used=2.0, reset_at=time.time() + 9000)

    return scene


async def continued_once(chat, gateway):
    await chat.until(lambda: len(gateway.calls()) == 2)
    assert gateway.calls()[1].endswith("second request")
    await chat.phase("")
    await asyncio.sleep(2)
    assert len(gateway.calls()) == 2


def test_pause_and_continue(tmp_path):
    gateway = Gateway(tmp_path)

    async def scene(chat):
        await paused_on_second(gateway)(chat)
        await continued_once(chat, gateway)

    gateway.run(scene)


def test_plugin_host_continues_when_the_chat_is_opened_again(tmp_path):
    gateway = Gateway(tmp_path, "host")

    async def scene(chat):
        await paused_on_second(gateway)(chat)
        await chat.phase("refused")
        assert "open the chat again" in await chat.slash("quota-guard") and len(gateway.calls()) == 1
        await chat.ws.close()

    async def reopened(chat):
        await chat.history()
        await continued_once(chat, gateway)

    gateway.run((scene, reopened))


def test_goal_waits_and_goes_on(tmp_path):
    gateway = Gateway(tmp_path)

    async def scene(chat):
        await chat.create()
        await chat.guard("toggle", enabled=True)
        gateway.set(used=97.0, reset_at=time.time() + 40)
        await chat.slash("goal Fix the lint errors")
        await chat.say("Fix the lint errors")
        await chat.phase("waiting")
        await chat.until(lambda: len(gateway.calls(judge=True)) == 1)
        assert (
            "parked" in (await chat.slash("goal status")).lower() or "wait" in (await chat.slash("goal status")).lower()
        )
        await asyncio.sleep(3)
        assert not gateway.calls() and len(gateway.calls(judge=True)) == 1  # nothing spins while paused
        gateway.set(used=1.0, reset_at=time.time() + 9000)
        await chat.until(lambda: gateway.calls(), 60)
        await chat.until(lambda: len(gateway.calls(judge=True)) == 2)

        async def achieved():
            return "done" in (await chat.slash("goal status")).lower() or "achieved" in await chat.history()

        await chat.until(achieved)

    gateway.run(scene)


def test_restart_while_paused(tmp_path):
    gateway = Gateway(tmp_path)

    async def before(chat):
        await chat.create()
        await chat.guard("toggle", enabled=True)
        gateway.set(used=97.0, reset_at=time.time() + 45)
        await chat.say("typed before the restart")
        await chat.phase("waiting")

        async def answered():
            return "I am rate-limited" in await chat.history()

        await chat.until(answered)
        await asyncio.sleep(1)  # Hermes locks a chat whose turn was cut off by a kill

    async def after(chat):
        gateway.set(used=2.0, reset_at=time.time() + 9000)
        await chat.history()  # the client opens the chat again
        await chat.until(lambda: gateway.calls(), 60)
        assert gateway.calls()[0].endswith("typed before the restart")

    gateway.run(before, after)


def test_limit_in_the_middle_of_work(tmp_path):
    gateway = Gateway(tmp_path)

    async def scene(chat):
        await chat.create()
        await chat.guard("toggle", enabled=True)
        gateway.set(limit=True, used=60.0, reset_at=time.time() + 8)
        await chat.say("long job")
        await chat.phase("waiting")
        gateway.set(limit=False, used=1.0, reset_at=time.time() + 9000)
        await chat.until(lambda: any("Continue where you left off" in call for call in gateway.calls()))

    gateway.run(scene)


def test_without_permission_it_says_how_to_allow_it(tmp_path):
    gateway = Gateway(tmp_path, allow=False)

    async def scene(chat):
        await chat.create()
        await chat.guard("toggle", enabled=True)
        gateway.set(used=97.0, reset_at=time.time() + 5)
        await chat.say("work")
        await chat.phase("waiting")
        gateway.set(used=2.0, reset_at=time.time() + 9000)
        await chat.phase("refused")
        assert "allow_gateway_injection true" in await chat.slash("quota-guard")
        assert not gateway.calls()

    gateway.run(scene)


def test_a_new_conversation_does_not_get_the_held_message(tmp_path):
    gateway = Gateway(tmp_path)

    async def scene(chat):
        await chat.create()
        await chat.guard("toggle", enabled=True)
        gateway.set(used=97.0, reset_at=time.time() + 15)
        await chat.say("belongs to the old conversation")
        await chat.phase("waiting")
        view = await chat.ask("session.resume", session_id=gateway.sid)
        await chat.ask(
            "session.detach", session_id=gateway.sid, subscription_id=view["subscription_id"], end_reason="new_session"
        )  # what `/new` does in the CLI and the TUI
        await chat.phase("")
        gateway.set(used=2.0, reset_at=time.time() + 9000)
        await asyncio.sleep(22)
        assert not gateway.calls() and (await chat.guard())["enabled"] is True

    gateway.run(scene)
