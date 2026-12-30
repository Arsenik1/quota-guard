/**
 * Quota Guard status bar chip: shows whether the guard is on in the focused chat, and toggles it.
 * Plain ESM, loaded uncompiled, so the UI is written with jsx() calls.
 */
import {
  Button,
  host,
  Popover,
  PopoverContent,
  PopoverTrigger,
  STATUSBAR_AREAS,
  StatusDot,
  Switch,
  useMutation,
  useQuery,
  useQueryClient,
  useValue
} from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'quota-guard'
const muted = { color: 'var(--ui-text-secondary)', fontSize: '11px' }

const clock = seconds => new Date(seconds * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })

const PHASES = {
  waiting: s => `Paused. Continues at about ${clock(s.paused_until)}.`,
  sent: () => 'The continue message was sent and has not started yet.',
  ready: () => 'The limit has reset. Send a message to continue.',
  detached: () => 'The limit has reset. Open this chat again or send a message to continue.',
  stopped: () => 'Hit the limit again too often. Send a message to continue.',
  refused: () => 'Hermes did not allow the automatic continue. Run /quota-guard for the fix.'
}

function tone(s) {
  if (!s?.enabled) return 'muted'
  if (s.phase) return 'bad'
  if (s.used_percent !== null && s.used_percent >= s.subagent_threshold) return 'warn'
  return 'good'
}

function label(s) {
  if (!s?.enabled) return 'Guard off'
  if (s.phase === 'waiting') return `Paused until ${clock(s.paused_until)}`
  if (s.phase) return 'Guard paused'
  return s.used_percent === null ? 'Guard on' : `Guard on · ${Math.round(s.used_percent)}%`
}

function Chip() {
  const stored = useValue(host.state.focusedStoredSessionId)
  const focused = useValue(host.state.focusedSessionId)
  const model = useValue(host.state.model)
  const gateway = useValue(host.state.gateway)
  const client = useQueryClient()
  const [open, setOpen] = useState(false)

  const sessionId = stored || focused || null
  const key = [ID, sessionId, model || '']
  const call = (method, params) =>
    host.request(`plugin.${ID}.${method}`, { session_id: sessionId, model: model || '', ...params })

  useEffect(() => host.onEvent(`plugin.${ID}.state`, () => client.invalidateQueries({ queryKey: [ID] })), [client])

  const { data, isFetching } = useQuery({
    queryKey: key,
    enabled: Boolean(sessionId && gateway === 'open'),
    refetchInterval: 60_000,
    staleTime: 10_000,
    queryFn: () => call('status')
  })

  const change = useMutation({
    mutationFn: ({ method, params }) => call(method, params),
    onSuccess: next => client.setQueryData(key, next),
    onError: error => host.notifyError?.(error, 'Quota Guard did not answer')
  })

  if (!sessionId || !data) return null

  const usage =
    data.used_percent === null
      ? 'No short usage window is reported for this chat.'
      : `${data.window}: ${Math.round(data.used_percent)}% used` +
        (data.reset_at ? `, resets at ${clock(data.reset_at)}` : '')

  return jsxs(Popover, {
    open,
    onOpenChange: setOpen,
    children: [
      jsx(PopoverTrigger, {
        asChild: true,
        children: jsxs('button', {
          type: 'button',
          'aria-label': `Quota Guard: ${label(data)}`,
          className:
            'inline-flex h-full items-center gap-1 rounded-none px-1.5 py-0.5 text-[0.6875rem] text-(--ui-text-tertiary) ' +
            'transition-colors hover:bg-(--chrome-action-hover) hover:text-foreground',
          children: [jsx(StatusDot, { tone: tone(data) }), jsx('span', { children: label(data) })]
        })
      }),
      jsx(PopoverContent, {
        align: 'end',
        sideOffset: 6,
        style: { padding: '12px', width: '280px' },
        children: jsxs('div', {
          style: { display: 'flex', flexDirection: 'column', fontSize: '12px', gap: '8px' },
          children: [
            jsxs('div', {
              style: { alignItems: 'center', display: 'flex', justifyContent: 'space-between' },
              children: [
                jsx('span', { style: { fontWeight: 600 }, children: 'Guard this chat' }),
                jsx(Switch, {
                  'aria-label': 'Guard this chat',
                  checked: data.enabled,
                  disabled: change.isPending,
                  onCheckedChange: on => change.mutate({ method: 'set', params: { enabled: Boolean(on) } })
                })
              ]
            }),
            jsx('span', { style: muted, children: usage }),
            jsx('span', {
              style: muted,
              children: `New subagents stop at ${data.subagent_threshold}%, new turns pause at ${data.turn_threshold}%.`
            }),
            PHASES[data.phase] ? jsx('span', { children: PHASES[data.phase](data) }) : null,
            jsx('div', {
              children: jsx(Button, {
                size: 'sm',
                variant: 'ghost',
                disabled: isFetching || change.isPending,
                onClick: () => change.mutate({ method: 'status', params: { refresh: true } }),
                children: 'Refresh'
              })
            })
          ]
        })
      })
    ]
  })
}

export default {
  id: ID,
  name: 'Quota Guard',
  description: 'Shows and toggles Quota Guard for the focused chat.',
  register(ctx) {
    ctx.register({ id: 'statusbar', area: STATUSBAR_AREAS.right, order: 127, render: () => jsx(Chip, {}) })
  }
}
