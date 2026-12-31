// The status bar chip in a real Hermes Desktop: a throwaway HOME, a fake provider, real clicks.
// The user's own Hermes and ~/.hermes are not used. Screenshots go to docs/.
//   node tests/desktop.mjs        (needs Node 26 and a built Hermes checkout; HERMES_REPO=/path for another one)
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import http from 'node:http'
import { createRequire } from 'node:module'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const ROOT = path.resolve(import.meta.dirname, '..')
const REPO = process.env.HERMES_REPO ?? path.join(os.homedir(), '.hermes/hermes-agent')
const DESKTOP = path.join(REPO, 'apps/desktop')
const DOCS = path.join(ROOT, 'docs')
const load = file => import(pathToFileURL(path.join(REPO, file)).href)
const { _electron } = createRequire(path.join(DESKTOP, 'package.json'))('@playwright/test')
const { resolveElectronBinary } = await load('apps/desktop/e2e/electron-binary.ts')
const { DISCOVERY_SPLASHES_SEEN, seedUiPreferences } = await load('apps/desktop/e2e/ui-preferences-seed.ts')

const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), 'quota-guard-'))
const home = path.join(sandbox, 'home')
const hermesHome = path.join(home, '.hermes')
const userData = path.join(sandbox, 'user-data')
const world = path.join(sandbox, 'world.json')
const provider = path.join(hermesHome, 'plugins/fake-sub')
const prompts = []

const server = http.createServer((request, response) => {
  let raw = ''
  request.on('data', chunk => (raw += chunk))
  request.on('end', () => {
    const body = raw ? JSON.parse(raw) : {}
    const last = body.messages?.at(-1)?.content
    if (last) prompts.push(typeof last === 'string' ? last : JSON.stringify(last))
    const message = { role: 'assistant', content: 'Done. The parser now handles empty input.' }
    if (body.stream) {
      response.writeHead(200, { 'Content-Type': 'text/event-stream' })
      response.end(
        `data: ${JSON.stringify({ id: 'x', choices: [{ index: 0, delta: message, finish_reason: 'stop' }] })}\n\ndata: [DONE]\n\n`
      )
    } else {
      response.writeHead(200, { 'Content-Type': 'application/json' })
      response.end(
        JSON.stringify({
          id: 'x',
          data: [{ id: 'm' }],
          choices: [{ index: 0, message, finish_reason: 'stop' }],
          usage: { prompt_tokens: 1, completion_tokens: 1 }
        })
      )
    }
  })
})
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))

const report = (used, minutes) =>
  fs.writeFileSync(world, JSON.stringify({ used, reset_at: Date.now() / 1000 + minutes * 60 }))

fs.mkdirSync(provider, { recursive: true })
fs.mkdirSync(userData, { recursive: true })
fs.mkdirSync(DOCS, { recursive: true })
fs.cpSync(ROOT, path.join(hermesHome, 'plugins/quota-guard'), {
  filter: source => !/\/(tests|docs|\.git|__pycache__)(\/|$)/.test(source.slice(ROOT.length)),
  recursive: true
})
const guard = path.join(hermesHome, 'plugins/quota-guard/guard.py')
fs.writeFileSync(guard, fs.readFileSync(guard, 'utf8').replace('READ_EVERY = 60', 'READ_EVERY = 0')) // no minute to wait
fs.writeFileSync(
  path.join(provider, 'plugin.yaml'),
  'name: fake-sub\nversion: 1.0.0\ndescription: test provider\nkind: model-provider\nrequires_env: [FAKE_SUB_API_KEY]\n'
)
fs.writeFileSync(
  path.join(provider, '__init__.py'),
  `import json, time
from hermes_sdk.models import AccountUsage, UsageWindow
from providers import register_provider
from providers.base import ProviderProfile

class Profile(ProviderProfile):
    def fetch_account_usage(self, *, base_url=None, api_key=None):
        now = json.loads(open(${JSON.stringify(world)}).read())
        return AccountUsage(self.name, "Fake", time.time(), windows=(UsageWindow("Current session", now["used"], now["reset_at"]),))

register_provider(Profile(name="fake-sub", display_name="Example plan", api_mode="chat_completions", auth_type="api_key",
                          env_vars=("FAKE_SUB_API_KEY",), base_url="http://127.0.0.1:${server.address().port}/v1"))
`
)
fs.writeFileSync(
  path.join(userData, 'window-state.json'),
  JSON.stringify({ height: 760, isMaximized: false, width: 1180, x: 0, y: 0 })
)
fs.writeFileSync(path.join(hermesHome, '.env'), 'FAKE_SUB_API_KEY=not-a-real-key\n')
fs.writeFileSync(
  path.join(hermesHome, 'config.yaml'),
  `model: {default: m, provider: fake-sub, context_length: 64000}
auxiliary: {title_generation: {enabled: false}}
onboarding: {run: false}
stt: {enabled: false}
plugins:
  enabled: [fake-sub, quota-guard]
  entries:
    quota-guard:
      allow_gateway_injection: true
`
)
seedUiPreferences(hermesHome, DISCOVERY_SPLASHES_SEEN)
report(41, 130)

/** Hermes Desktop leaves its gateway running as a launchd job. Remove the one this sandbox made. */
function stopSandboxGateway() {
  if (process.platform !== 'darwin') return
  const launchctl = (...args) => spawnSync('launchctl', args, { encoding: 'utf8' }).stdout ?? ''
  const domain = `gui/${process.getuid()}`
  for (const label of new Set(launchctl('list').match(/com\.nousresearch\.hermes\.runtime\.\w+/g) ?? [])) {
    if (
      /^\s*path = (.*)$/m.exec(launchctl('print', `${domain}/${label}`))?.[1].includes(`/${path.basename(sandbox)}/`)
    ) {
      spawnSync('launchctl', ['bootout', `${domain}/${label}`])
    }
  }
}

const env = Object.fromEntries(
  Object.entries(process.env).filter(
    ([key]) => !/^_?HERMES_|(_KEY|_TOKEN|_SECRET|_PASSWORD|_BASE_URL)$|^VIRTUAL_ENV$/.test(key)
  )
)
const log = []
let app
try {
  app = await _electron.launch({
    args: [DESKTOP, '--disable-gpu', '--no-sandbox'],
    cwd: DESKTOP,
    env: {
      ...env,
      GIT_NO_LAZY_FETCH: '1',
      HERMES_DESKTOP_APP_NAME: `QuotaGuardE2E-${process.pid}`,
      HERMES_DESKTOP_CDP_PORT: 'off',
      HERMES_DESKTOP_HERMES_ROOT: REPO,
      HERMES_DESKTOP_IGNORE_EXISTING: '1',
      HERMES_DESKTOP_SKIP_PROTOCOL_REGISTRATION: '1',
      HERMES_DESKTOP_SKIP_QUIT_CONFIRM: '1',
      HERMES_DESKTOP_USER_DATA_DIR: userData,
      HERMES_HOME: hermesHome,
      HOME: home
    },
    executablePath: resolveElectronBinary([DESKTOP, REPO])
  })
  for (const stream of [app.process().stdout, app.process().stderr])
    stream?.on('data', chunk => log.push(String(chunk)))
  const page = await app.firstWindow()
  // The Desktop half of a package starts off. This is what its switch in Capabilities -> Plugins saves.
  await page.evaluate(() => localStorage.setItem('hermes.desktop.pluginDecisions.v2', '{"quota-guard":true}'))
  await page.reload()
  const errors = []
  page.on('pageerror', error => errors.push(String(error)))
  page.on(
    'console',
    message => message.type() === 'error' && /quota-guard/i.test(message.text()) && errors.push(message.text())
  )

  const input = page.locator('[data-slot="composer-root"] [contenteditable="true"]').first()
  const chip = page.getByRole('button', { name: /^Quota Guard:/ })
  const send = async text => {
    await input.click()
    await page.keyboard.type(text)
    await page.keyboard.press('Enter')
  }

  await input.click({ timeout: 200_000 }) // a cover hides the input until the first gateway start is done
  await send('Make the parser handle empty input')
  await page.getByText('The parser now handles empty input').first().waitFor({ timeout: 90_000 })
  await chip.waitFor({ timeout: 30_000 })
  assert.match(await chip.innerText(), /Guard off/)

  await chip.click()
  await page.getByRole('switch', { name: 'Guard this chat' }).click()
  await page.getByText('Current session: 41% used').waitFor()
  await until(async () => /Guard on · 41%/.test(await chip.innerText()))
  await page.screenshot({ path: path.join(DOCS, 'chip.png') })
  await page.keyboard.press('Escape')

  report(96, 90)
  const before = prompts.length
  await send('Now add tests for it')
  await page.getByText('Paused by Quota Guard').first().waitFor({ timeout: 30_000 })
  await until(async () => /Paused until/.test(await chip.innerText()))
  await page.screenshot({ path: path.join(DOCS, 'paused.png') })
  assert.equal(prompts.length, before, 'nothing reached the model while paused')
  assert.deepEqual(errors, [])
  console.log('ok')
} catch (error) {
  await app
    ?.windows()[0]
    ?.screenshot({ path: path.join(sandbox, 'failed.png') })
    .catch(() => {})
  console.error(error, log.join('').slice(-3000), `\nsandbox: ${sandbox}`)
  process.exitCode = 1
} finally {
  await app?.close().catch(() => {})
  stopSandboxGateway()
  server.close()
  if (!process.exitCode) fs.rmSync(sandbox, { force: true, maxRetries: 5, recursive: true })
}

async function until(check, timeout = 20_000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    if (await check()) return
    await new Promise(resolve => setTimeout(resolve, 150))
  }
  throw new Error(`timed out: ${check}`)
}
