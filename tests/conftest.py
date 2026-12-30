"""Load the plugin directory as a package, the way Hermes does, and give tests a small fake world."""

import importlib.util
import sys
import time
from pathlib import Path

import pytest

from hermes_sdk.models import AccountUsage, ModelRoute, UsageWindow
from hermes_sdk.testing import FakeServices, FakeSession, TestHost

ROOT = Path(__file__).resolve().parents[1]
NAME = "quota_guard_under_test"
KEY = "agent:main:local:dm:local-1"


def load():
    for name in [name for name in sys.modules if name.split(".")[0] == NAME]:
        del sys.modules[name]
    spec = importlib.util.spec_from_file_location(NAME, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[NAME] = module
    spec.loader.exec_module(module)
    return module


class Models:
    """What the provider reports."""

    def __init__(self):
        self.used, self.reset_at, self.label, self.reads, self.fail = 10.0, time.time() + 3600, "Session", 0, False

    def route(self):
        return ModelRoute("prov", "model-a")

    def account_usage(self, provider):
        self.reads += 1
        if self.fail:
            raise OSError("no network")
        return AccountUsage(provider, provider, time.time(), windows=(
            UsageWindow(self.label, self.used, self.reset_at), UsageWindow("Weekly", 99.0, time.time() + 90000)))


class Backends:
    def __init__(self):
        self.delegation = {}

    def section(self, family):
        return self.delegation


class Sessions:
    def __init__(self):
        self.last = {}

    def last_messages(self, ids, *, roles=None):
        return {i: self.last[roles[0]] for i in ids if roles[0] in self.last}


class World:
    """One chat with the plugin loaded."""

    def __init__(self, host, module, services, models, backends, sessions):
        self.host, self.module, self.services = host, module, services
        self.models, self.backends, self.sessions = models, backends, sessions
        self.session = services.session

    @property
    def guard(self):
        return next(iter(self.module._guards.values()))

    def turn(self, text="hello", **over):
        payload = {"session_id": "local-1", "user_message": text, "conversation_history": [], "is_first_turn": False,
                   "model": "model-a", "platform": "local", **over}
        return self.host.fire_hook("pre_llm_call", payload)[0]

    def end(self, **over):
        self.host.fire_hook("on_session_end", {"session_id": "local-1", "turn_id": "t", "model": "model-a",
                                               "turn_exit_reason": "x", **over})

    def tool(self, name="delegate_task", **args):
        return self.host.fire_hook("pre_tool_call", {"tool_name": name, "args": args, "session_id": "local-1"})[0]

    def run(self, args=""):
        return self.host.run_command("quota-guard", args)

    @property
    def state(self):
        return self.guard._load("local-1")

    def use(self, percent):
        """The provider now reports this much, and nothing is cached."""
        self.models.used = percent
        self.guard._usage.clear()

    def due(self):
        """Let the running pause end now."""
        state = self.state
        state["pause"]["until"] = time.time() - 1
        self.guard._save("local-1", state)


@pytest.fixture
def make():
    def build(settings=None, state=None, key=KEY):
        module, models, backends, sessions = load(), Models(), Backends(), Sessions()
        services = FakeServices(settings={"poll_interval_seconds": 1, **(settings or {})}, state=state,
                                session=FakeSession("local-1", key=key, platform="local"),
                                models=models, backends=backends, sessions=sessions)
        host = TestHost(module.plugin, services=services, plugin_id="quota-guard")
        return World(host, module, services, models, backends, sessions)

    return build
