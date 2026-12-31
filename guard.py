"""When a chat is paused, and how it continues after the reset."""

import asyncio
import hashlib
import logging
import re
import threading
import time
from collections.abc import Callable, Coroutine
from typing import Literal, NotRequired, TypedDict, cast

from hermes_sdk import CommandContext, HookContext
from hermes_sdk.hooks import AddContext, ApiSending, BlockTurn, Json, ToolBlock, ToolProposed, TurnEnded, TurnInput
from hermes_sdk.services import Services, SessionService

from .usage import Reading, short_window, without_false_full

logger = logging.getLogger(__name__)

READ_EVERY = 60
"""Seconds a usage reading is reused."""
MARGIN = 60
"""Seconds between a reset and the message that continues the chat."""
UNKNOWN_RESET = 30 * 60
"""Seconds to wait when the provider does not say when the window resets."""
FARTHEST_RESET = 6 * 60 * 60
"""A limit that lifts later than this many seconds from now, such as a weekly one, is left to the user."""
MAX_TRIES = 5
"""Automatic continues in a row that may run into a limit again."""

LOCAL_CHAT = re.compile("^agent:[^:]+:local:dm:")
GOAL_PROMPT = "[Continuing toward your standing goal"
CONTINUE = "[Quota Guard] The usage limit has reset. Continue where you left off."
HELD = "[Quota Guard] The usage limit has reset. This was held back while the chat was paused:"
PERMISSION = "hermes config set plugins.entries.quota-guard.allow_gateway_injection true"
USAGE = """Quota Guard pauses this chat before its short usage window runs out and continues it after the reset.

- `/quota-guard on` or `off`
- `/quota-guard threshold 90 95`: where new subagents stop and new turns pause, in percent. `threshold reset` undoes it
- `/quota-guard`: status"""


class Pause(TypedDict):
    phase: Literal["waiting", "sent", "refused", "stopped"]
    until: float
    provider: str
    model: str
    held: list[str]


class Chat(TypedDict):
    """What is stored per chat. A missing choice follows the settings."""

    on: NotRequired[bool]
    limits: NotRequired[list[float]]
    tries: NotRequired[int]
    pause: NotRequired[Pause]


def plain(message: Json) -> str:
    if isinstance(message, str):
        return message.strip()
    parts = message if isinstance(message, list) else []
    texts = [str(part["text"]) for part in parts if isinstance(part, dict) and part.get("type") == "text"]
    if len(texts) < len(parts):
        texts.append("(An attachment could not be kept. Ask for it again if you need it.)")
    return "\n".join(texts).strip()


def hold(held: list[str], text: str) -> list[str]:
    """Hermes repeats its goal prompt during a pause. One copy is enough, and none beside the user's words."""
    if not text or text in held or (held and text.startswith(GOAL_PROMPT)):
        return held
    return [*held, text]


def continue_text(held: list[str]) -> str:
    return "\n\n".join([HELD, *held]) if held else CONTINUE


def resume_at(reset_at: float | None) -> float:
    now = time.time()
    return max(now, reset_at or now + UNKNOWN_RESET) + MARGIN


def clock(at: float) -> str:
    return time.strftime("%H:%M", time.localtime(at))


def parse_limits(subagent: str, turn: str) -> list[float] | None:
    try:
        limits = [float(subagent.removesuffix("%")), float(turn.removesuffix("%"))]
    except ValueError:
        return None
    return limits if 0 <= limits[0] <= limits[1] <= 100 else None


def slot(chat: str) -> str:
    """The chat's key in the plugin state, which cannot hold every character a route key can."""
    return "chat." + hashlib.sha256(chat.encode()).hexdigest()


def own_turn(session: SessionService) -> bool:
    """Whether the chat itself is running, not its subagent, a background fork or a cron job."""
    return not (session.in_delegated_child() or session.fork_origin or session.cron)


class Guard:
    """One profile's guard. Hooks, commands and the waiting tasks call it from different threads."""

    def __init__(self, services: Services, spawn: Callable[[Coroutine[object, object, object]], None]) -> None:
        self._services = services
        self._spawn = spawn
        self._lock = threading.RLock()  # around every change of a stored chat
        self._chats: dict[str, str] = {}  # session ID -> chat ID, for callers that have no route key
        self._routes: dict[str, tuple[str, str]] = {}  # chat ID -> (provider, model) of its last request
        self._readings: dict[tuple[str, str], tuple[float, Reading | None]] = {}  # route -> (read at, reading)
        self._waiting: set[str] = set()  # chats a task here is waiting for

    # Stored chats

    def chat(self, session_id: str | None, key: str = "") -> str:
        """One ID per chat. Its route key stays the same through compression and `/new`, and ends in the session ID
        Desktop knows a local chat by. A caller without a key gets the chat its session last ran in."""
        return LOCAL_CHAT.sub("", key) or self._chats.get(session_id or "", session_id or "")

    def _load(self, chat: str) -> Chat:
        return cast(Chat, self._services.state.get(slot(chat), {}))

    def _save(self, chat: str, stored: Chat) -> None:
        self._services.state.set(slot(chat), stored)
        self._services.events.emit("state")  # an open Desktop window reads the status again

    def _enabled(self, stored: Chat) -> bool:
        return stored.get("on", self._services.settings.get("default_enabled", False) is True)

    def _limits(self, stored: Chat) -> list[float]:
        """Where new subagents stop and where new turns pause."""
        get = self._services.settings.get
        settings = [get("subagent_threshold_percent", 92.0), get("turn_threshold_percent", 95.0)]
        return stored.get("limits", cast(list[float], settings))

    # Usage

    def _route(self, chat: str, model: str = "") -> tuple[str, str]:
        """The chat's provider and model. The provider is empty until known: a model name does not prove one."""
        route = self._routes.get(chat, ("", ""))
        if not route[0] or model not in ("", route[1]):
            main = self._services.models.route()
            route = (main.provider if model in ("", main.model) else "", model or main.model)
        return route

    def _read(self, provider: str, model: str, *, fresh: bool = False) -> Reading | None:
        """None when there is no short window or it cannot be read. The guard then lets work through."""
        if not provider:
            return None
        read_at, last = self._readings.get((provider, model), (0.0, None))
        if not fresh and time.time() - read_at < READ_EVERY:
            return last
        reading = short_window(self._services.models.account_usage(provider), model)
        if reading and provider == "anthropic":
            reading = without_false_full(reading, last)
        self._readings[provider, model] = (time.time(), reading)
        return reading

    # Hooks

    def request_started(self, ctx: HookContext, event: ApiSending) -> None:
        if own_turn(ctx.session):
            self._routes[self.chat(event.session_id, ctx.session.key)] = (event.provider, event.model or "")

    def before_turn(self, ctx: HookContext, event: TurnInput) -> BlockTurn | AddContext | None:
        chat = self.chat(event.session_id, ctx.session.key)
        if not own_turn(ctx.session) or not self._enabled(self._load(chat)):
            return None
        self._chats[event.session_id or chat] = chat
        provider, model = self._route(chat, event.model or "")
        reading = self._read(provider, model)
        text = plain(event.user_message)
        with self._lock:
            stored = self._load(chat)
            pause = stored.pop("pause", None)
            held = pause["held"] if pause else []
            ours = pause is not None and pause["phase"] == "sent" and text == continue_text(held)
            if not ours:
                stored.pop("tries", None)
            if reading is None or reading.used < self._limits(stored)[1]:
                if pause:
                    self._save(chat, stored)
                if ours or not held:
                    return None
                return AddContext(
                    "\n\n".join(["You have not seen this. It was held back while the chat was paused:", *held])
                )
            until = resume_at(reading.reset_at)
            held = held if ours else hold(held, text)
            self._pause(ctx.session, chat, stored, until, (provider, model), held)
        # Hermes' goal judge reads this reply. It parks a goal whose agent is rate-limited for a number of seconds,
        # and the goal has to be awake again when the chat continues.
        wait = int(until - time.time()) - MARGIN // 2
        return BlockTurn(
            f"\u23f8 **Paused by Quota Guard**: {reading.label} is at {reading.used:.0f}% of its limit. Your message "
            f"is kept, and the chat continues by itself at about {clock(until)}.\n\nNo work was done in this turn. "
            f"I am rate-limited and must wait {wait} seconds before I can act again."
        )

    def before_tool(self, ctx: HookContext, event: ToolProposed) -> ToolBlock | None:
        if event.tool_name != "delegate_task" or event.args.get("action", "spawn") not in ("spawn", "continue"):
            return None
        chat = self.chat(event.session_id, ctx.session.key)
        stored = self._load(chat)
        if not self._enabled(stored):
            return None
        delegation = self._services.backends.section("delegation")
        provider, model = self._route(chat)
        if delegation.get("provider"):
            provider, model = str(delegation["provider"]), str(delegation.get("model") or "")
        reading = self._read(provider, model)
        if reading is None or reading.used < self._limits(stored)[0]:
            return None
        return ToolBlock(
            f"Quota Guard: {reading.label} of {provider}, which subagents would use, is at {reading.used:.0f}% of its "
            "limit, so none was started. Finish the current step yourself and save anything important to disk."
        )

    def turn_ended(self, ctx: HookContext, event: TurnEnded) -> None:
        chat = self.chat(event.session_id, ctx.session.key)
        resets_at = event.failure_resets_at
        with self._lock:
            stored = self._load(chat)
            if not own_turn(ctx.session) or not self._enabled(stored):
                return
            if event.failed and resets_at and resets_at - time.time() <= FARTHEST_RESET:
                self._pause(ctx.session, chat, stored, resume_at(resets_at), self._route(chat, event.model or ""), [])
            elif event.completed and "pause" not in stored and stored.pop("tries", None):
                self._save(chat, stored)

    def opened(self, ctx: HookContext, session_id: str) -> None:
        """Take up a pause that lost its task in a restart, or whose message Hermes refused."""
        chat = self.chat(session_id, ctx.session.key)
        pause = self._load(chat).get("pause")
        if pause is None or pause["phase"] not in ("waiting", "refused") or chat in self._waiting:
            return
        if pause["until"] <= time.time():
            self._check(ctx.session, chat)
        self._wait_for(ctx.session, chat)

    def reset(self, session_id: str | None, key: str) -> None:
        """`/new` keeps the chat but starts another conversation, which must not get the held messages."""
        chat = self.chat(session_id, key)
        with self._lock:
            stored = self._load(chat)
            if stored.pop("pause", None):
                self._save(chat, stored)

    def deleted(self, session_id: str) -> None:
        self._services.state.delete(slot(self.chat(session_id)))

    # Pausing and continuing

    def _pause(
        self, session: SessionService, chat: str, stored: Chat, until: float, route: tuple[str, str], held: list[str]
    ) -> None:
        stored["pause"] = {"phase": "waiting", "until": until, "provider": route[0], "model": route[1], "held": held}
        self._save(chat, stored)
        self._wait_for(session, chat)

    def _wait_for(self, session: SessionService, chat: str) -> None:
        with self._lock:
            if chat not in self._waiting:
                self._waiting.add(chat)
                self._spawn(self._wait(session, chat))

    async def _wait(self, session: SessionService, chat: str) -> None:
        """Runs in the context of the call that paused the chat, which is what lets `inject` reach it later."""
        while True:
            with self._lock:
                pause = self._load(chat).get("pause")
                if pause is None or pause["phase"] != "waiting":
                    self._waiting.discard(chat)
                    return
            left = pause["until"] - time.time()
            if left > 0:
                await asyncio.sleep(min(left, 20))  # in steps, because a sleep stands still while a laptop sleeps
            else:
                await asyncio.to_thread(self._check, session, chat)

    def _check(self, session: SessionService, chat: str) -> None:
        """The wait is over: wait again if the window is still full, else continue the chat."""
        pause = self._load(chat).get("pause")
        reading = self._read(pause["provider"], pause["model"], fresh=True) if pause else None
        with self._lock:
            stored = self._load(chat)
            pause = stored.get("pause")
            if pause is None:
                return
            if reading and reading.used >= self._limits(stored)[1]:
                pause.update(phase="waiting", until=resume_at(reading.reset_at))
            elif stored.get("tries", 0) >= MAX_TRIES:
                pause["phase"] = "stopped"
            else:
                stored["tries"] = stored.get("tries", 0) + 1
                pause["phase"] = "sent"
            self._save(chat, stored)
        if pause["phase"] != "sent":
            return
        # An accepted message is not sent again: `before_turn` ends the pause when it arrives. Without a route key
        # Hermes would pick a chat itself.
        if not (session.key and session.inject(continue_text(pause["held"]))):
            logger.warning("Hermes refused to continue a paused chat. Allow it with: %s", PERMISSION)
            with self._lock:
                stored = self._load(chat)
                if pause := stored.get("pause"):
                    pause["phase"] = "refused"
                    self._save(chat, stored)

    # Controls

    def set_enabled(self, chat: str, on: bool) -> None:
        with self._lock:
            stored = self._load(chat)
            stored["on"] = on
            if not on:
                stored.pop("pause", None)
            self._save(chat, stored)

    def set_limits(self, chat: str, limits: list[float] | None) -> None:
        with self._lock:
            stored = self._load(chat)
            stored.pop("limits", None)
            if limits:
                stored["limits"] = limits
            self._save(chat, stored)

    def status(self, session_id: str, key: str = "") -> dict[str, object]:
        """The state of a chat, for the command and for Desktop. `lines` say it in words."""
        chat = self.chat(session_id, key)
        stored = self._load(chat)
        subagent, turn = self._limits(stored)
        provider, model = self._route(chat)
        reading = self._read(provider, model)
        pause = stored.get("pause")
        lines = [f"{provider} reports no short usage window, so nothing is paused"]
        if reading:
            reset = f", resets at {clock(reading.reset_at)}" if reading.reset_at else ""
            lines = [f"{reading.label}: {reading.used:.0f}% used{reset} ({provider})"]
        lines.append(f"New subagents stop at {subagent:g}%, new turns pause at {turn:g}%")
        if pause:
            lines.append(
                {
                    "waiting": f"Paused. Continues at about {clock(pause['until'])}",
                    "sent": "The message that continues the chat was sent and has not started yet",
                    "refused": f"Hermes refused to continue the chat. Allow it with {PERMISSION} and open the chat again. "
                    "With plugins.isolation: host, opening it is always needed",
                    "stopped": f"Ran into the limit {MAX_TRIES} times in a row. Send a message to continue",
                }[pause["phase"]]
            )
        return {
            "enabled": self._enabled(stored),
            "used": reading.used if reading else None,
            "warn": bool(reading and reading.used >= subagent),
            "phase": pause["phase"] if pause else "",
            "until": clock(pause["until"]) if pause else "",
            "lines": lines,
        }

    def command(self, ctx: CommandContext, raw_args: str) -> str:
        chat = self.chat(ctx.session_id, ctx.session_key)
        match raw_args.lower().split():
            case [] | ["status"]:
                pass
            case ["on" | "off" as choice]:
                self.set_enabled(chat, choice == "on")
            case ["threshold", "reset"]:
                self.set_limits(chat, None)
            case ["threshold", subagent, turn] if limits := parse_limits(subagent, turn):
                self.set_limits(chat, limits)
            case _:
                return USAGE
        status = self.status(ctx.session_id, ctx.session_key)
        title = f"**Quota Guard is {'on' if status['enabled'] else 'off'}** in this chat"
        return "\n- ".join([title, *cast(list[str], status["lines"])])
