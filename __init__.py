"""Quota Guard: pause a chat before its short usage window runs out, and continue it after the reset."""

from collections.abc import Mapping

from hermes_sdk import CommandContext, HookContext, Plugin, model, session, tool, turn
from hermes_sdk.commands import RpcContext
from hermes_sdk.hooks import (
    ApiSending,
    SessionOpened,
    SessionReset,
    SessionsDeleted,
    ToolBlock,
    ToolProposed,
    TurnAction,
    TurnEnded,
    TurnInput,
)
from hermes_sdk.services import Services, SetupContext

from .guard import Guard, parse_limits

plugin = Plugin()
_guards: dict[int, Guard] = {}


def _guard(services: Services) -> Guard:
    """The guard of the profile a call serves: one gateway can run this plugin for several profiles."""
    return _guards[id(services)]


@plugin.setup
def setup(ctx: SetupContext):
    key = id(ctx.services)
    _guards[key] = Guard(ctx.services, ctx.spawn)
    return lambda: _guards.pop(key, None)


@plugin.on(turn.before_start)
def before_turn(ctx: HookContext, event: TurnInput) -> TurnAction | None:
    return _guard(ctx.services).before_turn(ctx, event)


@plugin.on(turn.end)
def turn_ended(ctx: HookContext, event: TurnEnded) -> None:
    _guard(ctx.services).turn_ended(ctx, event)


@plugin.on(tool.before_call)
def before_tool(ctx: HookContext, event: ToolProposed) -> ToolBlock | None:
    return _guard(ctx.services).before_tool(ctx, event)


@plugin.on(model.request.started)
def request_started(ctx: HookContext, event: ApiSending) -> None:
    _guard(ctx.services).request_started(ctx, event.provider, event.model or "", event.session_id)


@plugin.on(session.opened)
def session_opened(ctx: HookContext, event: SessionOpened) -> None:
    _guard(ctx.services).opened(ctx, event.session_id)


@plugin.on(session.reset)
def session_reset(ctx: HookContext, event: SessionReset) -> None:
    _guard(ctx.services).dropped(event.old_session_id or event.session_id, ctx.session.key)


@plugin.on(session.deleted)
def sessions_deleted(ctx: HookContext, event: SessionsDeleted) -> None:
    for session_id in {event.session_id, *(event.deleted_ids or ())}:
        _guard(ctx.services).dropped(session_id, "", forget=True)


@plugin.command("quota-guard", "Pause this chat before its usage limit and continue it after the reset",
                args_hint="[on|off|status|threshold <subagent%> <turn%>|refresh]", busy_policy="dispatch")
def command(ctx: CommandContext, raw_args: str) -> str:
    return _guard(ctx.services).command(ctx, raw_args)


@plugin.rpc("status")
def status(ctx: RpcContext, params: Mapping[str, object]) -> dict[str, object]:
    guard = _guard(ctx.services)
    return guard.status(guard._chat(ctx.session_id), model=str(params.get("model") or ""),
                        fresh=params.get("refresh") is True)


@plugin.rpc("set")
def configure(ctx: RpcContext, params: Mapping[str, object]) -> dict[str, object]:
    """`enabled` turns the guard on or off. `limits` is `[subagent, turn]`, or null for the settings' values."""
    guard = _guard(ctx.services)
    chat = guard._chat(ctx.session_id)
    if not chat:
        raise ValueError("Name a session")
    if isinstance(params.get("enabled"), bool):
        guard.set_enabled(chat, params["enabled"] is True)
    if "limits" in params:
        given = params["limits"]
        limits = parse_limits(list(given)) if isinstance(given, (list, tuple)) else None
        if given is not None and limits is None:
            raise ValueError("limits must be [subagent, turn], 0 to 100, subagent not above turn")
        guard.set_limits(chat, limits)
    return guard.status(chat, model=str(params.get("model") or ""))
