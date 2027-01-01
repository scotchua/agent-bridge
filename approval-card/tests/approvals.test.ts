import { test, expect, mock } from 'claude-code/testing'
import { program } from '../hooks/bridge'
import { limitCard, projectCard, reviewCard } from '../hooks/cards'

const job = 'a'.repeat(32)
const review = {
  seen: 'b'.repeat(64), ref: 'aaaaaaaa', company: 'OpenAI', project: 'demo', commits: '11111111 to 22222222',
  places: [
    { kind: 'account', file: true, where: 'test_a.py', old: false, line: 7 },
    { kind: 'phone', file: true, where: 'test_a.py', old: false, line: 7 },
  ],
}
const project = { project: '/home/me/demo', client_work_allowed: true, seen: 'c'.repeat(64) }
const limit = { service: 'codex', used_percent: 95.4, when: 'Monday, January 4 at 9:00 AM PST', seen: '["codex", 1800100020]' }
const cards = [
  { name: 'ask_to_allow_review', input: { job_id: job }, shown: review, yes: 'Yes, send it once', read: ['show-review', job], save: ['approve-review', job, review.seen] },
  { name: 'ask_to_allow_project', input: { folder: '/some/link' }, shown: project, yes: 'Yes, my own work', read: ['show-project', '/some/link'], save: ['approve-project', project.project, project.seen, 'own'] },
  { name: 'ask_to_allow_project', input: { folder: '/some/link' }, shown: project, yes: 'Yes, it has client files', read: ['show-project', '/some/link'], save: ['approve-project', project.project, project.seen, 'client'] },
  { name: 'ask_to_pass_limit', input: { service: 'codex' }, shown: limit, yes: 'Yes, keep going', read: ['show-limit', 'codex'], save: ['approve-limit', 'codex', limit.seen] },
]

function fixture($: any, on: any, attended = true) {
  const state = new Map<string, any>()
  const store = new Map<string, any>()
  const asks: { question: string; options: string[] }[] = []
  const runs: string[][] = []
  const folders: string[] = []
  const answers: (string | Error)[] = []
  const replies: any[] = []
  const lines: string[] = []
  const surfaces: 'mobile'[] = []
  const chat = { id: 'session-a' }
  const clock = { now: 1_800_000_000_000, wait: 0 }
  on('clock.now', () => ({ value: clock.now }))
  mock.env(on, attended ? { CLAUDE_CODE_ENTRYPOINT: 'claude-desktop', HOME: '/home/me' } : { HOME: '/home/me' })
  on('session.id', () => ({ value: chat.id }))
  on('session.surfaces', () => ({ value: [...surfaces] }))
  on('state.get', ($: any, e: any) => ({ value: { value: state.get(e.key), version: 0 } }))
  on('state.set', ($: any, e: any) => { state.set(e.key, e.value); return { value: { isSet: true, version: 1 } } })
  on('store.get', ($: any, e: any) => ({ value: store.get(e.key) }))
  on('store.set', ($: any, e: any) => { store.set(e.key, e.value); return { value: undefined } })
  on('tool.register', ($: any, e: any) => ({ value: { tool: e.name } }))
  on('session.start', ($: any, e: any) => ({ cwd: e.cwd }))
  on('session.attach', ($: any, e: any) => ({ clientId: e.clientId }))
  on('prompt.submit', ($: any, e: any) => ({ text: e.text }))
  on('ui.log', ($: any, e: any) => { lines.push(e.text); return { value: undefined } })
  on('tool.call', { tool: 'AskUserQuestion' }, ($: any, e: any) => {
    const row = e.questions[0]
    asks.push({ question: row.question, options: row.options.map((option: any) => option.label) })
    clock.now += clock.wait
    const choice = answers.shift() ?? 'No'
    if (choice instanceof Error) return { deny: choice.message }
    return { result: { questions: e.questions, answers: { [row.question]: choice } } }
  })
  on('process.run', async ($: any, e: any) => {
    expect(e.init.stdin).toBe(program)
    const at = e.argv.indexOf('agent-bridge-approvals')
    folders.push(e.argv[at + 1])
    runs.push(e.argv.slice(at + 2))
    const reply = replies.shift()
    return { value: { exitCode: reply === undefined ? 1 : 0, stdout: JSON.stringify(reply ?? ''), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  const ask = async (name: string, input: any) => JSON.parse((await $.tool.call({ tool: `mcp__agent-bridge-approvals__${name}`, ...input })).result)
  const settle = async () => { for (let turn = 0; turn < 1_000; turn++) await Promise.resolve() }
  const start = async () => { await $.session.start({ source: 'startup', cwd: '/' } as any); await settle() }
  return { asks, runs, folders, answers, replies, clock, ask, state, store, surfaces, chat, lines, settle, start }
}

for (const { name, input, shown, yes, read, save } of cards) {
  test(`${name}: "${yes}" saves exactly what was shown`, async ($, on) => {
    const f = fixture($, on)
    f.replies.push(shown, { approved: true })
    f.answers.push(yes)
    expect((await f.ask(name, input)).approved).toBe(true)
    expect(f.runs).toEqual([read, save])
    expect(f.asks[0]?.options[0]).toBe('No')
    expect(f.folders.every(folder => folder.startsWith('/') && !folder.endsWith('approval-card'))).toBe(true)
  })

  test(`${name}: nothing but that yes saves anything ("${yes}")`, async ($, on) => {
    const f = fixture($, on)
    for (const end of ['No', 'yes', 'why?', new Error('dismissed')]) {
      f.replies.push(shown)
      f.answers.push(end)
      const reply = await f.ask(name, input)
      expect(reply.approved).toBe(false)
      if (end === 'yes' || end === 'why?') {
        expect(reply.message).toContain(`The user typed this instead of choosing: "${end}"`)
        expect(reply.message).toContain('not a refusal')
      }
    }
    f.replies.push(shown)
    f.answers.push(yes)
    f.clock.wait = 25 * 3_600_000
    expect((await f.ask(name, input)).message).toContain('after a day')
    expect(f.asks).toHaveLength(5)
    expect(f.runs).toEqual(Array(5).fill(read))
  })

  test(`${name}: a refused read or save is not an approval ("${yes}")`, async ($, on) => {
    const f = fixture($, on)
    f.replies.push({ error: 'It changed.' })
    expect(await f.ask(name, input)).toEqual({ approved: false, message: 'It changed.' })
    expect((await f.ask(name, input)).message).toContain('could not read')
    expect(f.asks).toHaveLength(0)
    f.replies.push(shown, { error: 'It changed.' })
    f.answers.push(yes)
    expect(await f.ask(name, input)).toEqual({ approved: false, message: 'It changed.' })
  })

  test(`${name}: a chat with nobody in it asks nothing ("${yes}")`, async ($, on) => {
    const f = fixture($, on, false)
    expect((await f.ask(name, input)).message).toContain('nobody is in this chat')
    expect(f.runs).toHaveLength(0)
  })
}

// The app refuses a helper program that repeats a call it has not allowed yet, so
// a card answers only after the permission check.
test('a call the app does not allow never reaches the bridge or the user', async ($, on) => {
  const f = fixture($, on)
  on('tool.check', () => ({ decision: 'deny', reason: 'not allowed' }))
  for (const { name, input } of cards) {
    expect(String((await $.tool.call({ tool: `mcp__agent-bridge-approvals__${name}`, ...input } as any)).result)).toContain('not allowed')
  }
  expect(f.runs).toHaveLength(0)
  expect(f.asks).toHaveLength(0)
})

test('bad input never reaches the bridge', async ($, on) => {
  const f = fixture($, on)
  for (const job_id of ['', 'x', `${job}; true`, job.toUpperCase(), 7]) expect((await f.ask('ask_to_allow_review', { job_id })).approved).toBe(false)
  for (const folder of ['', 'demo', 7, '/a\0b']) expect((await f.ask('ask_to_allow_project', { folder })).approved).toBe(false)
  for (const service of ['', 'local', 'constructor', 7]) expect((await f.ask('ask_to_pass_limit', { service })).approved).toBe(false)
  expect(f.runs).toHaveLength(0)
})

test('a chat can show twenty cards', async ($, on) => {
  const f = fixture($, on)
  for (let count = 0; count < 20; count++) { f.replies.push(limit); await f.ask('ask_to_pass_limit', { service: 'codex' }) }
  expect((await f.ask('ask_to_allow_project', { folder: '/a' })).message).toContain('20 of these')
  expect(f.asks).toHaveLength(20)
})

const place = { kind: 'account', file: true, where: 'src/config.py', old: false, line: 9 }

test('the review card names every place, and never the text', () => {
  const text = reviewCard({ ...review, places: [...review.places, place, { ...place, line: 12 }, { ...place, old: true }, { ...place, file: false, where: 'the review brief', line: 3, kind: 'email' }] })!.text
  expect(text).toContain('Review: aaaaaaaa\n')
  expect(text).toContain('It does not look for passwords.')
  expect(text).toContain('\u2022 `test_a.py`: line 7 (account number or phone number)\n')
  expect(text).toContain('\u2022 `src/config.py`: line 9 (account number), line 12 (account number)\n')
  expect(text).toContain('\u2022 `src/config.py` (old version): line 9 (account number)\n')
  expect(text).toContain('\u2022 the review brief: line 3 (email address)\n')
})

test('what cannot be shown exactly has no card', async ($, on) => {
  for (const name of ['', 'a  b.py', ' a.py', 'a.py ', 'a/ b.py', '**a**.py', 'a`b.py', 'a\nb.py', 'a\u202Eb.py', '\u0430.py', '<redacted path>']) {
    expect(reviewCard({ ...review, places: [{ ...place, where: name }] })).toBeUndefined()
    expect(reviewCard({ ...review, project: name })).toBeUndefined()
  }
  expect(reviewCard({ ...review, places: [{ ...place, where: 'my work/a b.py' }] })!.text).toContain('`my work/a b.py`')
  for (const ref of ['', 'AAAAAAAA', 'aaaaaaa', 'aaaaaaaa\n']) expect(reviewCard({ ...review, ref })).toBeUndefined()
  const long = Array.from({ length: 19 }, (_, line) => ({ ...place, where: `${line}${'/long'.repeat(20)}`, line }))
  expect(reviewCard({ ...review, places: long })).toBeUndefined()
  for (const name of ['/a  b', '/a\u202Eb', '/a`b', '/a\nb', '/**a**', 'a/b', '/a ']) expect(projectCard({ ...project, project: name })).toBeUndefined()
  expect(projectCard({ ...project, project: '/home/me/My Work/demo' })?.text).toContain('`/home/me/My Work/demo`')
  expect(limitCard({ ...limit, when: 'Monday\nYes' })).toBeUndefined()
  expect(limitCard({ ...limit, used_percent: 99.6 })!.text).toContain('has used 99%')
  const f = fixture($, on)
  f.replies.push({ ...project, project: '/a`b' })
  expect((await f.ask('ask_to_allow_project', { folder: '/a' })).approved).toBe(false)
  expect(f.asks).toHaveLength(0)
})

test('client files are offered only where client work is allowed', () => {
  const card = projectCard({ ...project, client_work_allowed: false })!
  expect(card.options).toEqual(['No', 'Yes, my own work'])
  expect(card.text).toContain('If it has client files, choose No.')
})

test('each saved yes is named once, in parts, with odd characters spelled out', async ($, on) => {
  const f = fixture($, on)
  f.replies.push({ yeses: ['demo', 'a', 'b', 'c', 'd', '/\u0430'], mark: '6:a', more: true }, { yeses: ['last'], mark: '7:b', more: false })
  await f.start()
  f.replies.push({ yeses: [], mark: '7:b' })
  await f.start()
  expect(f.runs).toEqual([['recent', ''], ['recent', '6:a'], ['recent', '7:b']])
  expect(f.lines.map(text => text.split('. Not')[0])).toEqual(['You said yes to: demo, a, b, c, d', 'You said yes to: /%430;', 'You said yes to: last'])
})

test('long names are split over lines, so none is cut off', async ($, on) => {
  const f = fixture($, on)
  const names = ['a', 'b', 'c', 'd', 'e'].map(one => `/${one.repeat(399)}`)
  f.replies.push({ yeses: names, mark: '5:a', more: false })
  await f.start()
  expect(f.lines).toHaveLength(2)
  expect(f.lines.every(line => line.length < 2_000)).toBe(true)
  for (const name of names) expect(f.lines.join('\n')).toContain(name)
})

test('a phone that joins later, and a cleared chat, are shown the new yeses', async ($, on) => {
  const f = fixture($, on, false)
  await f.start()
  expect(f.runs).toHaveLength(0)
  f.surfaces.push('mobile')
  f.replies.push({ yeses: ['demo'], mark: '1:a' }, { yeses: ['next'], mark: '2:b' })
  await $.session.attach({ surface: 'mobile', clientId: 'phone' } as any)
  await f.settle()
  f.chat.id = 'session-b'
  await $.prompt.submit({ text: 'hi' } as any)
  await f.settle()
  await $.prompt.submit({ text: 'hi' } as any)
  await f.settle()
  expect(f.runs).toHaveLength(2)
  expect(f.lines.map(text => text.split('. Not')[0])).toEqual(['You said yes to: demo', 'You said yes to: next'])
})

test('the program holds no control character, which Python would refuse', () => {
  expect(/[\x00-\x08\x0B-\x1F]/.test(program)).toBe(false)
})
