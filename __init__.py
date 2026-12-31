"""Quota Guard: pause a chat before its short usage window runs out, and continue it after the reset."""

from collections.abc import Mapping

from hermes_sdk import CommandContext, HookContext, Plugin, SetupContext, model, session, tool, turn
from hermes_sdk.commands import RpcContext
from hermes_sdk.hooks import (
    AddContext,
    ApiSending,
    BlockTurn,
    SessionOpened,
    SessionReset,
    SessionsDeleted,
    ToolBlock,
    ToolProposed,
    TurnEnded,
    TurnInput,
)

from .guard import Guard

plugin = Plugin()
_guard: Guard  # set by `setup`. Hermes imports this module once per profile


@plugin.setup
def setup(ctx: SetupContext) -> None:
    global _guard
    _guard = Guard(ctx.services, ctx.spawn)


@plugin.on(turn.before_start)
def before_turn(ctx: HookContext, event: TurnInput) -> BlockTurn | AddContext | None:
    return _guard.before_turn(ctx, event)


@plugin.on(turn.end)
def turn_ended(ctx: HookContext, event: TurnEnded) -> None:
    _guard.turn_ended(ctx, event)


@plugin.on(tool.before_call)
def before_tool(ctx: HookContext, event: ToolProposed) -> ToolBlock | None:
    return _guard.before_tool(ctx, event)


@plugin.on(model.request.started)
def request_started(ctx: HookContext, event: ApiSending) -> None:
    _guard.request_started(ctx, event)


@plugin.on(session.opened)
def session_opened(ctx: HookContext, event: SessionOpened) -> None:
    _guard.opened(ctx, event.session_id)


@plugin.on(session.reset)
def session_reset(ctx: HookContext, event: SessionReset) -> None:
    _guard.reset(event.old_session_id or event.session_id, ctx.session.key)


@plugin.on(session.deleted)
def sessions_deleted(ctx: HookContext, event: SessionsDeleted) -> None:
    for session_id in event.deleted_ids or [event.session_id]:
        _guard.deleted(session_id)


@plugin.command(
    "quota-guard",
    "Pause this chat before its usage limit and continue it after the reset",
    args_hint="[on|off|status|threshold <subagent%> <turn%>]",
    busy_policy="dispatch",
)
def command(ctx: CommandContext, raw_args: str) -> str:
    return _guard.command(ctx, raw_args)


@plugin.rpc("status")
def status(ctx: RpcContext, params: Mapping[str, object]) -> dict[str, object]:
    return _guard.status(ctx.session_id)


@plugin.rpc("toggle")
def toggle(ctx: RpcContext, params: Mapping[str, object]) -> dict[str, object]:
    _guard.set_enabled(_guard.chat(ctx.session_id), params["enabled"] is True)
    return _guard.status(ctx.session_id)
