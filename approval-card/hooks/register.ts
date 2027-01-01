import type { EngineInterface, Register } from 'claude-code'
import { launcher, program } from './bridge'
import { limitCard, no, projectAnswers, projectCard, reviewCard, services } from './cards'
import type { Drawn, LimitShown, ProjectShown, ReviewShown } from './cards'

const answerHours = 24
const cardsPerChat = 20
const cardsState = { plugin: 'agent-bridge-approvals', key: 'cards' } as const
const active = new Set<string>()
let showing = false
let again = false
let lookedIn = ''

function answer(approved: boolean, message: string) { return { result: JSON.stringify({ approved, message }) } }

function typedReply(choice: unknown, options: readonly string[]): string | undefined {
  if (typeof choice !== 'string' || options.includes(choice)) return undefined
  const clean = choice.replace(/[\t\r\n]+/g, ' ').replace(/[\p{Cc}\p{Cf}]/gu, '')
  if (!clean.trim()) return undefined
  const characters = Array.from(clean)
  const typed = characters.length > 2_000 ? characters.slice(0, 2_000).join('') + ' [cut]' : clean
  return `The user typed this instead of choosing: "${typed}". That is not a refusal, and no approval was saved. Answer them or make the change they asked for, then ask again if it is still needed.`
}

async function interactive($: EngineInterface): Promise<boolean> {
  if ((await $.session.surfaces()).length > 0) return true
  const chat = await $.env.get('CLAUDE_CODE_SESSION_ID')
  return await $.env.get('CLAUDE_CODE_ENTRYPOINT') === 'claude-desktop' && (chat === undefined || chat === await $.session.id())
}

async function bridge($: EngineInterface, call: readonly string[]): Promise<any> {
  const home = await $.env.get('HOME')
  if (!home) return { error: 'HOME is not set.' }
  let why = ''
  try {
    // This folder is inside the bridge's own folder.
    const folder = $.plugin.root.replace(/\/+$/, '').split('/').slice(0, -1).join('/')
    const done = await $.process.run(['/usr/bin/env', '-i', `HOME=${home}`, 'PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin', 'LANG=en_US.UTF-8',
      '/bin/sh', '-c', launcher, 'agent-bridge-approvals', folder, ...call], { cwd: home, stdin: program, timeoutMs: 120_000 })
    if (done.exitCode === 0) return JSON.parse(done.stdout)
    why = `it ended with ${done.exitCode}: ${done.stderr.trim().split('\n').at(-1) ?? ''}`
  } catch (error) { why = String(error) }
  return { error: `Agent Bridge could not read or save that. Reason: ${why.slice(0, 300)}` }
}

/** Name each saved yes once, so one the person did not give stands out. */
async function showNew($: EngineInterface): Promise<void> {
  again = true // A phone may join while an earlier look is still running.
  if (showing) return
  showing = true
  try {
    while (again) {
      again = false
      if (await interactive($)) await logNew($)
    }
  } catch { /* The next chat tries again. */ } finally { showing = false }
}

async function logNew($: EngineInterface): Promise<void> {
  const before = String(await $.store.get('reported') ?? '')
  const found = await bridge($, ['recent', before])
  if (!Array.isArray(found?.yeses) || typeof found.mark !== 'string') return
  // Unusual characters are written as codes, so two names never look the same.
  const fresh = found.yeses.map((name: unknown) =>
    String(name).replace(/[^A-Za-z0-9._/ -]/gu, one => `%${one.codePointAt(0)!.toString(16)};`))
  while (fresh.length) {
    // A terminal cuts a long line short, and a name that was cut off would never show again.
    const line = fresh.splice(0, 1)
    while (line.length < 5 && fresh.length && [...line, fresh[0]].join(', ').length < 1_500) line.push(...fresh.splice(0, 1))
    $.ui.log(`You said yes to: ${line.join(', ')}. Not you? Tell Claude.`)
  }
  if (before !== found.mark) await $.store.set('reported', found.mark)
  // Go on only once the mark is saved, or the same part would show forever.
  if (found.more === true && await $.store.get('reported') === found.mark) again = true
}

type Card<Shown> = {
  header: string
  read: string[]
  draw: (shown: Shown) => Drawn
  save: (shown: Shown, choice: string) => string[]
  done: string
  instead: string
}

/** Show one card. Only one of its own yes choices saves anything. */
async function card<Shown extends { seen: string }>($: EngineInterface, one: Card<Shown>) {
  const session = await $.session.id()
  if (active.has(session)) return answer(false, 'Another question is still open.')
  active.add(session)
  try {
    if (!await interactive($)) return answer(false, 'This needs the user, and nobody is in this chat.')
    const asks = (await $.state.get(cardsState)).value ?? 0
    if (asks >= cardsPerChat) return answer(false, `This chat has asked ${cardsPerChat} of these already.`)
    const shown = await bridge($, one.read)
    if (typeof shown?.seen !== 'string') return answer(false, shown?.error ?? 'Agent Bridge could not read that.')
    const drawn = one.draw(shown)
    if (!drawn) return answer(false, `That can't be shown clearly on a card. Tell the user. ${one.instead}`)
    await $.state.set(cardsState, asks + 1)
    const askedAt = await $.clock.now()
    let choice: string
    try { choice = await $.ui.ask(drawn.text, { header: one.header, options: drawn.options }) }
    catch { return answer(false, 'The question closed without an answer. Nothing was approved.') }
    const typed = typedReply(choice, drawn.options)
    if (typed) return answer(false, typed)
    if (choice === no || !drawn.options.includes(choice)) return answer(false, 'The user said no. Nothing was approved.')
    if (await $.clock.now() - askedAt > answerHours * 3_600_000) return answer(false, 'The answer came after a day. Ask again.')
    const saved = await bridge($, one.save(shown, choice))
    if (saved?.approved !== true) return answer(false, saved?.error ?? 'The approval could not be saved.')
    return answer(true, one.done)
  } finally { active.delete(session) }
}

const terminal = (command: string) => `They can run this in their own terminal, in the Agent Bridge folder: ./bin/agent-bridge-admin ${command}`

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.tool.register({
      name: 'ask_to_allow_project',
      description: 'When Agent Bridge refused work with project_not_listed, ask the user whether Claude, Codex and Gemini may work on that project. The card reaches the user on any device. Never answer it for them, and never guess whether a project has client files. After a yes, send the same work again.',
      inputSchema: { type: 'object', properties: { folder: { type: 'string', description: "The project's full folder path." } }, required: ['folder'] },
    })
    await $.tool.register({
      name: 'ask_to_pass_limit',
      description: "When a service is stopped by the user's own usage limit, ask the user whether it may keep going until its usage resets. The card reaches the user on any device. Never answer it for them. It cannot help once the service has no usage left.",
      inputSchema: { type: 'object', properties: { service: { type: 'string', enum: Object.keys(services) } }, required: ['service'] },
    })
    await $.tool.register({
      name: 'ask_to_allow_review',
      description: 'When a code review was refused with identifiers_need_exception, ask the user to allow that exact review once. First tell the user what the review is and the first 8 characters of its job id, because the card shows those. The card reaches the user on any device. Never answer it for them. After a yes, send the same review again: same brief, commits and reviewer, with a new idempotency key.',
      inputSchema: { type: 'object', properties: { job_id: { type: 'string', description: "The refused review's job id." } }, required: ['job_id'] },
    })
    const started = await next(e)
    try { lookedIn = await $.session.id() } catch { /* The first prompt looks again. */ }
    void showNew($)
    return started
  })

  // Clearing a chat starts a new one without a session.start.
  on('prompt.submit', async ($, e, next) => {
    try {
      const id = await $.session.id()
      if (id !== lookedIn) { lookedIn = id; void showNew($) }
    } catch { /* The prompt goes on either way. */ }
    return next(e)
  })

  // A phone can open a chat that started with nobody there.
  on('session.attach', async ($, e, next) => {
    const joined = await next(e)
    void showNew($)
    return joined
  })

  // Answer after the app's permission check. Before it, the app refuses a program
  // that repeats what the chat typed, so no card could ever show.
  on('tool.run', { tool: 'mcp__agent-bridge-approvals__ask_to_allow_project' }, async ($, e) => {
    const folder = typeof e.folder === 'string' ? e.folder : ''
    if (!folder.startsWith('/') || folder.includes('\0')) return answer(false, "Give the project's full folder path.")
    return card<ProjectShown>($, {
      header: 'New project', read: ['show-project', folder], draw: projectCard,
      save: (shown, choice) => ['approve-project', shown.project, shown.seen, projectAnswers[choice] ?? ''],
      done: 'The user said yes to this project. Send the same work again.',
      instead: terminal("approve-project, then the project's folder"),
    })
  })

  on('tool.run', { tool: 'mcp__agent-bridge-approvals__ask_to_pass_limit' }, async ($, e) => {
    const service = typeof e.service === 'string' && Object.hasOwn(services, e.service) ? e.service : ''
    if (!service) return answer(false, 'Choose claude, codex or gemini.')
    return card<LimitShown>($, {
      header: 'Usage limit', read: ['show-limit', service], draw: limitCard,
      save: shown => ['approve-limit', service, shown.seen],
      done: `The user said yes. ${services[service]} can keep going after the next usage check, usually within about 10 minutes, until its usage resets. It still stops at 100%.`,
      instead: terminal(`approve-limit ${service}`),
    })
  })

  on('tool.run', { tool: 'mcp__agent-bridge-approvals__ask_to_allow_review' }, async ($, e) => {
    const job = typeof e.job_id === 'string' ? e.job_id : ''
    if (!/^[0-9a-f]{32}$/.test(job)) return answer(false, 'That is not a job id. It should be 32 letters and numbers.')
    return card<ReviewShown>($, {
      header: 'Held review', read: ['show-review', job], draw: reviewCard,
      save: shown => ['approve-review', job, shown.seen],
      done: 'The user approved it once. Send the same review again: same brief, commits and reviewer, with a new idempotency key.',
      instead: terminal(`approve-review ${job}`),
    })
  })
}
