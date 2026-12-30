"""When to pause a chat, and how it continues after the reset. Everything here goes through the SDK."""

import asyncio
import hashlib
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Coroutine, Mapping

from hermes_sdk import CommandContext, HookContext
from hermes_sdk.hooks import AddContext, BlockTurn, ToolBlock, ToolProposed, TurnAction, TurnEnded, TurnInput
from hermes_sdk.services import Services, SessionService

from .usage import Reading, short_window

logger = logging.getLogger(__name__)

Spawn = Callable[[Coroutine[object, object, object], str | None], None]

UNKNOWN_RESET_WAIT = 30 * 60
"""Seconds to wait when the provider does not say when the window resets."""
MAX_WAIT = 6 * 3600
"""A limit further away than this (a weekly one) is left to the user."""
MAX_TRIES = 5
"""Automatic continues in a row that ran into a limit again before the plugin stops trying."""
UNREADABLE_CHECKS = 3
UNREADABLE_WAIT = 60
MIN_WAIT = 60
MAX_HELD = 20
GOAL_PREFIX = "[Continuing toward your standing goal"
LOCAL_KEY = re.compile(r"^agent:[^:]+:local:dm:(.+)$")

CONTINUE = "[Quota Guard] The usage limit has reset. Continue where you left off."
HELD = "[Quota Guard] The usage limit has reset. This was held back while the chat was paused:\n\n"
PAUSED = "Paused by Quota Guard"
PERMISSION = "hermes config set plugins.entries.quota-guard.allow_gateway_injection true"


def plain(message: object) -> str:
    """The text of a user message. Attachments are named, not kept."""
    if isinstance(message, str):
        return message.strip()
    if not isinstance(message, (list, tuple)):
        return ""
    texts, others = [], 0
    for part in message:
        if isinstance(part, Mapping) and part.get("type") == "text":
            texts.append(str(part.get("text") or ""))
        else:
            others += 1
    if others:
        texts.append(f"({others} attachment(s) could not be kept. Ask for them again if you need them.)")
    return "\n".join(texts).strip()


def clock(at: float) -> str:
    return time.strftime("%H:%M", time.localtime(at))


class Guard:
    """One activation's guard. Hooks run on many threads, so shared state sits behind one lock."""

    def __init__(self, services: Services, spawn: Spawn) -> None:
        self._services = services
        self._spawn = spawn
        self._lock = threading.RLock()
        self._chats: dict[str, str] = {}  # session ID -> chat ID, for callers that only know the session
        self._routes: dict[str, tuple[str, str]] = {}  # chat -> (provider, model) of its last request
        self._usage: dict[str, tuple[float, object]] = {}  # provider -> (read at, usage)
        self._peaks: dict[str, tuple[float, float]] = {}  # provider -> (window's reset, highest use seen in it)
        self._held: dict[str, list[str]] = {}  # chat -> messages a pause kept from the model
        self._sent: dict[str, str] = {}  # chat -> the continue message on its way
        self._armed: dict[str, str] = {}  # chat -> pause ID a task here is waiting on

    # -- settings and stored state ------------------------------------------------------------------

    def _number(self, key: str, default: float, low: float, high: float) -> float:
        value = self._services.settings.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            return default
        return float(value)

    def _chat(self, session_id: str | None, key: str = "") -> str:
        """One ID for a chat through compression and `/new`: its route key, else the session ID."""
        local = LOCAL_KEY.match(key)
        chat = local.group(1) if local else key
        with self._lock:
            if chat:
                if session_id:
                    self._chats[session_id] = chat
                return chat
            return self._chats.get(session_id or "", session_id or "")

    @staticmethod
    def _slot(chat: str) -> str:
        return "chat." + hashlib.sha256(chat.encode()).hexdigest()[:32]

    def _load(self, chat: str) -> dict[str, object]:
        value = self._services.state.get(self._slot(chat)) if chat else None
        return dict(value) if isinstance(value, Mapping) else {}

    def _save(self, chat: str, state: dict[str, object]) -> None:
        if state:
            self._services.state.set(self._slot(chat), state)
        else:
            self._services.state.delete(self._slot(chat))

    def _enabled(self, state: Mapping[str, object]) -> bool:
        on = state.get("on")
        return on if isinstance(on, bool) else self._services.settings.get("default_enabled", False) is True

    def _limits(self, state: Mapping[str, object]) -> tuple[float, float]:
        """(subagent, turn) thresholds: this chat's own, else the settings."""
        own = state.get("limits")
        if isinstance(own, (list, tuple)) and len(own) == 2:
            return float(own[0]), float(own[1])
        return (self._number("subagent_threshold_percent", 92.0, 0, 100),
                self._number("turn_threshold_percent", 95.0, 0, 100))

    @staticmethod
    def _pause(state: Mapping[str, object]) -> dict[str, object]:
        pause = state.get("pause")
        return dict(pause) if isinstance(pause, Mapping) else {}

    # -- usage --------------------------------------------------------------------------------------

    def _route(self, chat: str, model: str) -> tuple[str, str]:
        """The provider this chat spends from. Unknown is empty: a model's name is not proof of a provider."""
        with self._lock:
            provider, last = self._routes.get(chat, ("", ""))
        if not provider:
            stored = self._load(chat).get("route")
            if isinstance(stored, (list, tuple)) and len(stored) == 2:
                provider, last = str(stored[0]), str(stored[1])
        if provider and model in ("", last):
            return provider, last
        main = self._services.models.route()
        return (main.provider, main.model) if model in ("", main.model) else ("", model)

    def read(self, provider: str, model: str, *, fresh: bool = False) -> Reading | None:
        """The short window for this route, or None when it cannot be read (the guard then lets work through)."""
        if not provider:
            return None
        now = time.time()
        with self._lock:
            read_at, usage = self._usage.get(provider, (0.0, None))
        reading = short_window(usage, model)
        expired = reading is not None and reading.reset_at is not None and reading.reset_at <= now
        if fresh or expired or now - read_at >= self._number("poll_interval_seconds", 60.0, 1, 3600):
            try:
                usage = self._services.models.account_usage(provider)
            except Exception:
                logger.warning("Could not read usage for %s", provider, exc_info=True)
                usage = None
            with self._lock:
                self._usage[provider] = (now, usage)
            reading = short_window(usage, model)
        if reading is None or reading.reset_at is None:
            return reading
        if reading.reset_at <= time.time():
            return Reading(0.0, None, reading.label)  # the window is over; the endpoint has not caught up
        return self._settled(provider, reading, reading.reset_at)

    def _settled(self, provider: str, reading: Reading, reset_at: float) -> Reading:
        """Hermes reads Anthropic's 1% as 100% (hermes-agent#139916). Believe a full window only after seeing
        it climb. If it really is full, the provider refuses the turn and `turn_ended` takes over."""
        if provider != "anthropic":
            return reading
        with self._lock:
            window, peak = self._peaks.get(provider, (0.0, 0.0))
            if abs(window - reset_at) > 300:
                peak = 0.0
            if reading.used == 100 and peak <= 1:
                return Reading(1.0, reset_at, reading.label)
            self._peaks[provider] = (reset_at, max(peak, reading.used))
        return reading

    # -- hooks --------------------------------------------------------------------------------------

    @staticmethod
    def _own_turn(session: SessionService) -> bool:
        """A turn of the chat itself, not of a subagent, a background fork or a cron job."""
        return not (session.in_delegated_child() or session.fork_origin or session.cron)

    def request_started(self, ctx: HookContext, provider: str, model: str, session_id: str | None) -> None:
        if not self._own_turn(ctx.session):
            return
        chat = self._chat(session_id, ctx.session.key)
        with self._lock:
            if self._routes.get(chat) == (provider, model):
                return
            self._routes[chat] = (provider, model)
            state = self._load(chat)
            if self._enabled(state):
                state["route"] = [provider, model]
                self._save(chat, state)

    def before_turn(self, ctx: HookContext, event: TurnInput) -> TurnAction | None:
        if not self._own_turn(ctx.session):
            return None
        chat = self._chat(event.session_id, ctx.session.key)
        if not self._enabled(self._load(chat)):
            return None
        text = plain(event.user_message)
        provider, model = self._route(chat, event.model or "")
        reading = self.read(provider, model)
        with self._lock:
            state = self._load(chat)
            pause = self._pause(state)
            ours = bool(text) and self._sent.get(chat) == text
            _, limit = self._limits(state)
            if reading is None or reading.used < limit:
                held = self._held.pop(chat, [])
                self._sent.pop(chat, None)
                if pause:
                    state.pop("pause")
                    if ours:  # counted until a turn finishes, so a limit loop ends
                        state["tries"] = int(pause.get("tries") or 0)
                    self._save(chat, state)
                    self._emit(chat)
                if held and not ours:
                    return AddContext("Quota Guard held these earlier messages back while the chat was paused, so "
                                      "you have not seen them:\n\n" + "\n\n".join(held))
                return None
            if not ours:  # someone else's turn: the row of automatic continues is broken
                state.pop("tries", None)
                pause.pop("tries", None)
                if text:
                    self._hold(chat, text)
            until = self._until(reading.reset_at)
            if pause:
                state["pause"] = pause
            pause = self._begin(chat, state, until, event.session_id, provider, model)
            self._arm(ctx.session, chat, str(pause["id"]))
        self._emit(chat)
        return BlockTurn(self._message(reading, until))

    def before_tool(self, ctx: HookContext, event: ToolProposed) -> ToolBlock | None:
        if event.tool_name != "delegate_task":
            return None
        action = event.args.get("action") or "spawn"
        if action not in ("spawn", "continue"):
            return None
        chat = self._chat(event.conversation_id or event.session_id, ctx.session.key)
        state = self._load(chat)
        if not self._enabled(state):
            return None
        provider, model = self._route(chat, "")
        section = self._services.backends.section("delegation")
        if section.get("provider"):
            provider, model = str(section["provider"]), str(section.get("model") or "")
        reading = self.read(provider, model)
        limit, _ = self._limits(state)
        if reading is None or reading.used < limit:
            return None
        return ToolBlock(
            f"Quota Guard: the usage limit subagents would use ({provider}, {reading.label}) is at "
            f"{reading.used:.0f}%, so no new subagent was started. Finish the current step yourself and save "
            "anything important to disk.")

    def turn_ended(self, ctx: HookContext, event: TurnEnded) -> None:
        """A running turn hit the limit: continue it after the reset. A finished turn clears the retry count."""
        if not self._own_turn(ctx.session):
            return
        chat = self._chat(event.session_id, ctx.session.key)
        with self._lock:
            state = self._load(chat)
            if not self._enabled(state):
                return
            resets_at = event.failure_resets_at
            if not event.failed or not resets_at or not 0 < resets_at - time.time() <= MAX_WAIT:
                if event.completed and not self._pause(state) and state.pop("tries", None) is not None:
                    self._save(chat, state)
                return
            provider, model = self._route(chat, event.model or "")
            pause = self._begin(chat, state, self._until(float(resets_at)), event.session_id, provider, model)
            self._arm(ctx.session, chat, str(pause["id"]))
        self._emit(chat)

    def opened(self, ctx: HookContext, session_id: str) -> None:
        """A client opened the chat. After a gateway restart this is where its wait starts again."""
        chat = self._chat(session_id, ctx.session.key)
        with self._lock:
            state = self._load(chat)
            pause = self._pause(state)
            if not pause or not self._enabled(state) or pause.get("phase") not in ("waiting", "refused", "detached"):
                return
            if pause["phase"] != "waiting":
                state["pause"] = {**pause, "phase": "waiting"}
                self._save(chat, state)
        # A pause that is over continues inside this call, where the chat is bound in every isolation mode.
        if float(pause["until"]) <= time.time() and self._armed.get(chat) != pause["id"]:
            self._check(ctx.session, chat, str(pause["id"]))
        with self._lock:
            if self._current(chat, str(pause["id"])):
                self._arm(ctx.session, chat, str(pause["id"]))

    def dropped(self, session_id: str | None, key: str, *, forget: bool = False) -> None:
        """The conversation is gone (`/new` or deleted): never send its held messages into another one."""
        chat = self._chat(session_id, key)
        with self._lock:
            self._held.pop(chat, None)
            self._sent.pop(chat, None)
            self._armed.pop(chat, None)
            state = {} if forget else self._load(chat)
            state.pop("pause", None)
            state.pop("tries", None)
            self._save(chat, state)
        self._emit(chat)

    # -- pausing and continuing ---------------------------------------------------------------------

    def _until(self, reset_at: float | None) -> float:
        now = time.time()
        if reset_at is None:
            return now + UNKNOWN_RESET_WAIT
        return max(now + MIN_WAIT, reset_at + self._number("reset_buffer_seconds", 60, 0, 3600))

    def _hold(self, chat: str, text: str) -> None:
        held = self._held.setdefault(chat, [])
        # Hermes repeats its own goal prompt. One copy is enough, and none beside the user's words.
        if text in held or (text.startswith(GOAL_PREFIX) and held):
            return
        held.append(text)
        del held[:-MAX_HELD]

    def _begin(self, chat: str, state: dict[str, object], until: float, session_id: str | None,
               provider: str, model: str) -> dict[str, object]:
        """Start a pause, or move the running one. Its ID stays, so its task keeps waiting."""
        old = self._pause(state)
        pause = {
            "id": old.get("id") if old.get("phase") == "waiting" else uuid.uuid4().hex,
            "until": until, "phase": "waiting", "session": session_id or "",
            "tries": int(old.get("tries") or state.get("tries") or 0), "route": [provider, model],
        }
        state["pause"] = pause
        self._save(chat, state)
        self._sent.pop(chat, None)
        return pause

    def _message(self, reading: Reading, until: float) -> str:
        if self._services.settings.get("auto_resume", True) is False:
            then = f"The limit resets at about {clock(until)}. Send a message then to continue."
        else:
            then = f"Your message is kept, and the chat continues by itself at about {clock(until)}."
        # The last line is for Hermes' goal judge, which reads this reply: it parks a goal whose agent says it is
        # rate-limited for a number of seconds. The goal wakes just before the chat continues.
        wait = max(1, int(until - time.time()) - 30)
        return (f"\u23f8 **{PAUSED}**: {reading.label} is at {reading.used:.0f}% of its limit. {then}\n\n"
                f"No work was done in this turn. I am rate-limited and must wait {wait} seconds before I can act again.")

    def _arm(self, session: SessionService, chat: str, pause_id: str) -> None:
        """Wait in the background. The task inherits this call's session, which is how `inject` finds the chat."""
        if self._armed.get(chat) == pause_id:
            return
        self._armed[chat] = pause_id
        self._spawn(self._wait(session, chat, pause_id), None)

    def _current(self, chat: str, pause_id: str) -> dict[str, object]:
        with self._lock:
            state = self._load(chat)
            pause = self._pause(state)
            live = self._enabled(state) and pause.get("id") == pause_id and pause.get("phase") == "waiting"
            return pause if live else {}

    async def _wait(self, session: SessionService, chat: str, pause_id: str) -> None:
        try:
            while pause := self._current(chat, pause_id):
                left = float(pause["until"]) - time.time()
                if left > 0:  # short naps: a laptop that sleeps does not stretch the wait
                    await asyncio.sleep(min(left, 20))
                    continue
                await asyncio.to_thread(self._check, session, chat, pause_id)
        finally:
            with self._lock:
                if self._armed.get(chat) == pause_id:
                    del self._armed[chat]

    def _check(self, session: SessionService, chat: str, pause_id: str) -> None:
        """The wait is over: continue the chat, wait longer, or stop, by what the provider reports now."""
        pause = self._current(chat, pause_id)
        if not pause:
            return
        provider, model = pause["route"]
        reading = self.read(provider, model, fresh=True)
        unreadable = int(pause.get("unreadable") or 0)
        if reading is None and provider and unreadable < UNREADABLE_CHECKS:
            self._phase(chat, pause_id, "waiting", until=time.time() + UNREADABLE_WAIT, unreadable=unreadable + 1)
        elif reading is not None and reading.used >= self._limits(self._load(chat))[1]:
            self._phase(chat, pause_id, "waiting", until=self._until(reading.reset_at))
        elif int(pause.get("tries") or 0) >= MAX_TRIES:
            self._phase(chat, pause_id, "stopped")
        elif self._services.settings.get("auto_resume", True) is False:
            self._phase(chat, pause_id, "ready")
        elif not session.key:
            self._phase(chat, pause_id, "detached")
        else:
            self._continue(session, chat, pause_id)

    def _phase(self, chat: str, pause_id: str, phase: str, **changes: object) -> bool:
        with self._lock:
            state = self._load(chat)
            pause = self._pause(state)
            if pause.get("id") != pause_id:
                return False
            state["pause"] = {**pause, "phase": phase, **changes}
            self._save(chat, state)
        self._emit(chat)
        return True

    def _continue(self, session: SessionService, chat: str, pause_id: str) -> None:
        """Send the one continue message. `True` from Hermes is only an acceptance: the pause ends when
        `before_turn` sees the message arrive. An accepted message is never sent again."""
        with self._lock:
            pause = self._current(chat, pause_id)
            if not pause:
                return
            held = list(self._held.get(chat, ()))
            if not held and (last := self._withheld(str(pause.get("session") or ""))):
                held = [last]
            text = HELD + "\n\n".join(held) if held else CONTINUE
            self._sent[chat] = text
            self._phase(chat, pause_id, "sent", tries=int(pause.get("tries") or 0) + 1, sent_at=time.time())
        try:
            accepted = session.inject(text)
        except Exception:
            logger.warning("Could not continue the chat", exc_info=True)
            accepted = False
        if not accepted:
            with self._lock:
                self._sent.pop(chat, None)
                self._phase(chat, pause_id, "refused", tries=pause.get("tries") or 0)
            logger.warning("Hermes refused to continue a paused chat. Allow it with: %s", PERMISSION)

    def _withheld(self, session_id: str) -> str:
        """After a restart the held text is gone from memory. Hermes still knows what the user typed last."""
        if not session_id:
            return ""
        try:
            last = self._services.sessions.last_messages([session_id], roles=("user",)).get(session_id)
            shown = self._services.sessions.last_messages([session_id], roles=("assistant",)).get(session_id)
        except Exception:
            logger.warning("Could not read the held message", exc_info=True)
            return ""
        blocked = shown is not None and PAUSED in shown.text
        return last.text.strip() if last is not None and blocked else ""

    # -- controls -----------------------------------------------------------------------------------

    def set_enabled(self, chat: str, on: bool) -> None:
        with self._lock:
            state = self._load(chat)
            state["on"] = on
            if on and (route := self._routes.get(chat)):
                state["route"] = list(route)
            if not on:
                state.pop("pause", None)
                state.pop("tries", None)
                self._sent.pop(chat, None)
            self._save(chat, state)
        self._emit(chat)

    def set_limits(self, chat: str, limits: tuple[float, float] | None) -> None:
        with self._lock:
            state = self._load(chat)
            state.pop("limits", None)
            if limits is not None:
                state["limits"] = list(limits)
            self._save(chat, state)
        self._emit(chat)

    def status(self, chat: str, *, model: str = "", fresh: bool = False) -> dict[str, object]:
        state = self._load(chat)
        provider, model = self._route(chat, model)
        reading = self.read(provider, model, fresh=fresh)
        pause = self._pause(state)
        subagent, turn = self._limits(state)
        return {
            "enabled": self._enabled(state), "subagent_threshold": subagent, "turn_threshold": turn,
            "provider": provider, "model": model,
            "window": reading.label if reading else "", "used_percent": reading.used if reading else None,
            "reset_at": reading.reset_at if reading else None,
            "phase": pause.get("phase") or "", "paused_until": pause.get("until"),
        }

    def _emit(self, chat: str) -> None:
        """Tell an open Desktop window to refresh. The payload names no chat content."""
        try:
            self._services.events.emit("state", {"chat": chat})
        except Exception:
            logger.debug("Could not notify Desktop", exc_info=True)

    def command(self, ctx: CommandContext, raw: str) -> str:
        chat = self._chat(ctx.session_id, ctx.session_key)
        if not chat:
            return "Quota Guard works per chat. Open a chat and try again."
        words = raw.split()
        verb = words[0].lower() if words else "status"
        if verb in ("on", "off"):
            self.set_enabled(chat, verb == "on")
        elif verb == "threshold" and words[1:] == ["reset"]:
            self.set_limits(chat, None)
        elif verb == "threshold":
            limits = parse_limits(words[1:])
            if limits is None:
                return ("Use `/quota-guard threshold <subagent%> <turn%>`, for example `threshold 90 95`. Both are "
                        "0 to 100, and the first cannot be higher than the second.")
            self.set_limits(chat, limits)
        elif verb not in ("status", "refresh"):
            return USAGE
        return render(self.status(chat, fresh=verb == "refresh"))


USAGE = """**/quota-guard** pauses this chat before its short usage window runs out and continues it after the reset.

- `/quota-guard`: status of this chat
- `/quota-guard on` or `off`
- `/quota-guard threshold <subagent%> <turn%>`, or `threshold reset`
- `/quota-guard refresh`: read the usage again now"""


def parse_limits(words: list[object]) -> tuple[float, float] | None:
    if len(words) != 2:
        return None
    try:
        subagent, turn = (float(str(word).rstrip("%")) for word in words)
    except ValueError:
        return None
    return (subagent, turn) if 0 <= subagent <= turn <= 100 else None


def render(status: Mapping[str, object]) -> str:
    lines = [f"**Quota Guard is {'on' if status['enabled'] else 'off'}** in this chat"]
    used, reset_at = status["used_percent"], status["reset_at"]
    if used is not None:
        reset = f", resets at {clock(float(reset_at))}" if reset_at else ""
        lines.append(f"- {status['window']}: {used:.0f}% used{reset} (`{status['provider']}`)")
    elif status["provider"]:
        lines.append(f"- `{status['provider']}` reports no short usage window right now, so nothing is paused")
    else:
        lines.append("- Usage is known after this chat's first model request")
    lines.append(f"- New subagents stop at {status['subagent_threshold']:.0f}%, "
                 f"new turns pause at {status['turn_threshold']:.0f}%")
    until = float(status["paused_until"] or 0)
    phase = {
        "waiting": f"Paused. Continues at about {clock(until)}",
        "sent": "The continue message was sent and has not started yet",
        "ready": "The limit has reset. Send a message to continue",
        "stopped": f"Hit the limit again {MAX_TRIES} times in a row, so automatic continue stopped. Send a message",
        "detached": "The limit has reset. Plugins run in a separate process here (`plugins.isolation: host`), where a "
                    "plugin cannot continue a chat on its own. Open this chat again or send a message",
        "refused": f"Hermes did not allow the automatic continue. Run `{PERMISSION}`, then open this chat again",
    }.get(str(status["phase"]))
    if phase:
        lines.append(f"- {phase}")
    return "\n".join(lines)
