# Quota Guard for Hermes Agent

Subscription plans have a short usage window, such as Claude's and Codex's 5 hours. Quota Guard pauses a chat before
that window runs out and continues it by itself after the reset, with the message you had sent.

![A paused chat](docs/paused.png)

## What it does

| Window used | In a chat with the guard on |
|---|---|
| 92% | New subagents are refused, so the rest of the window goes to the work in front of you |
| 95% | New turns are paused before any model request. Your message is kept |
| Limit hit in the middle of a turn | The chat waits for the reset time the provider gave |
| After the reset | Usage is read again. If there is room, the chat continues with what was held back |

It is off until you turn it on in a chat. A `/goal` waits with the chat and goes on afterwards.

## Install

Needs Hermes 1.1.1 or newer.

```sh
hermes plugins install quota-guard
hermes plugins enable quota-guard
hermes config set plugins.entries.quota-guard.allow_gateway_injection true
```

The last line lets the plugin send the message that continues a chat. Without it chats are still paused, and
`/quota-guard` tells you when to go on yourself.

For the status bar chip in Hermes Desktop, turn on Quota Guard's Desktop switch in **Capabilities → Plugins**.

![The status bar chip](docs/chip.png)

## Use

| Command | |
|---|---|
| `/quota-guard on` or `off` | For this chat |
| `/quota-guard` | Usage, thresholds and what the guard is doing |
| `/quota-guard threshold 85 90` | This chat's own limits: subagents, then turns. `threshold reset` undoes it |
| `/quota-guard refresh` | Read the usage again now |

## Settings

Under `plugins.entries.quota-guard.settings`:

| Key | Default | |
|---|---|---|
| `default_enabled` | `false` | Guard every chat unless it is turned off there |
| `subagent_threshold_percent` | `92` | |
| `turn_threshold_percent` | `95` | |
| `poll_interval_seconds` | `60` | How long a usage reading is reused |
| `reset_buffer_seconds` | `60` | Extra wait after the reset |
| `auto_resume` | `true` | When `false`, a chat stays paused until you write |

## Good to know

- **Any provider that reports a short window to Hermes works.** Providers that report only weekly or monthly limits
  are never paused. When usage cannot be read, work goes through.
- **A turn that is already running is not cut off.** The guard checks when a turn starts.
- **After a gateway restart,** a local chat continues when you open it, a messaging chat with your next message there.
  Only the last held message survives the restart.
- **Attachments of a held message are not sent again.** The chat is told that something is missing.
- **Goals with a quality gate** (`/goal gate`) can run out of gate retries while the chat is paused and then need
  `/goal resume`. See [hermes-agent#180306](https://github.com/NousResearch/hermes-agent/issues/180306).
- **With `plugins.isolation: host`** a plugin cannot continue a chat on its own. The chat continues when you open it again.
- **It stops after five automatic continues in a row** that ran into the limit again.

## What it reads, stores and sends

- Usage comes from Hermes' own account reading. The plugin never sees a credential and makes no request of its own.
- It stores the on/off choice, thresholds, provider and pause time per chat in Hermes' plugin state. Held messages stay
  in memory; after a restart the last one is read back from the chat's history.
- It sends one message into the paused chat after the reset. That starts a normal turn on your plan.

## Development

```sh
export HERMES_REPO=~/.hermes/hermes-agent
PYTHONPATH=$HERMES_REPO python -m pytest tests   # uses a throwaway Hermes home and a fake provider
node tests/desktop.mjs                           # the chip in a real, throwaway Hermes Desktop
hermes plugins validate . --require-sdk
```

`tests/test_gateway.py` runs the plugin in a real gateway and is skipped without a Hermes checkout.
