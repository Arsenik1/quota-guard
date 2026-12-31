/** Status bar chip: shows and toggles Quota Guard in the focused chat. Loaded uncompiled, so jsx() and no JSX. */
import {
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
import { useEffect } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'quota-guard'

function view({ enabled, phase, until, used, warn }) {
  if (!enabled) return ['muted', 'Guard off']
  if (phase) return ['bad', phase === 'waiting' ? `Paused until ${until}` : 'Guard paused']
  return [warn ? 'warn' : 'good', used === null ? 'Guard on' : `Guard on · ${Math.round(used)}%`]
}

function Chip() {
  const stored = useValue(host.state.focusedStoredSessionId)
  const focused = useValue(host.state.focusedSessionId)
  const connected = useValue(host.state.gateway) === 'open'
  const client = useQueryClient()
  const sessionId = stored || focused
  const queryKey = [ID, sessionId]
  const call = (method, params) => host.request(`plugin.${ID}.${method}`, { session_id: sessionId, ...params })

  useEffect(() => host.onEvent(`plugin.${ID}.state`, () => client.invalidateQueries({ queryKey: [ID] })), [client])

  const { data } = useQuery({
    queryKey,
    enabled: Boolean(sessionId) && connected,
    refetchInterval: 60_000,
    queryFn: () => call('status')
  })

  const toggle = useMutation({
    mutationFn: enabled => call('toggle', { enabled }),
    onSuccess: status => client.setQueryData(queryKey, status),
    onError: error => host.notifyError(error, 'Quota Guard did not answer')
  })

  if (!data) return null

  const [tone, label] = view(data)

  return jsxs(Popover, {
    children: [
      jsx(PopoverTrigger, {
        asChild: true,
        children: jsxs('button', {
          'aria-label': `Quota Guard: ${label}`,
          className:
            'inline-flex h-full items-center gap-1 rounded-none px-1.5 text-[0.6875rem] tabular-nums transition-colors ' +
            'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground',
          type: 'button',
          children: [jsx(StatusDot, { tone }), jsx('span', { children: label })]
        })
      }),
      jsxs(PopoverContent, {
        align: 'end',
        className: 'flex w-72 flex-col gap-2 p-3 text-xs',
        children: [
          jsxs('div', {
            className: 'flex items-center justify-between font-medium',
            children: [
              'Guard this chat',
              jsx(Switch, {
                'aria-label': 'Guard this chat',
                checked: data.enabled,
                disabled: toggle.isPending,
                onCheckedChange: toggle.mutate
              })
            ]
          }),
          ...data.lines.map(line => jsx('span', { className: 'text-(--ui-text-secondary)', children: line }, line))
        ]
      })
    ]
  })
}

export default {
  id: ID,
  name: 'Quota Guard',
  register(ctx) {
    ctx.register({ id: 'chip', area: STATUSBAR_AREAS.right, order: 127, render: () => jsx(Chip, {}) })
  }
}
