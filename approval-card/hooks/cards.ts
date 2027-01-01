// The words on each card. A card that can't show everything clearly is not
// shown at all, so a yes never covers something the person could not see.

export const no = 'No'
export const services: Record<string, string> = { claude: 'Claude', codex: 'Codex', gemini: 'Gemini' }
export const projectAnswers: Record<string, string> = { 'Yes, my own work': 'own', 'Yes, it has client files': 'client' }
export const limitAnswer = 'Yes, keep going'
export const reviewAnswer = 'Yes, send it once'

export type Drawn = { text: string; options: string[] } | undefined
// `file` is false for the brief and other text that isn't a file.
export type Place = { kind: string; file: boolean; where: string; old: boolean; line: number }
export type ReviewShown = { seen: string; ref: string; company: string; project: string; commits: string; places: Place[] }
export type ProjectShown = { project: string; client_work_allowed: boolean; seen: string }
export type LimitShown = { service: string; used_percent: number; when: string; seen: string }

// Only names that every screen shows as they are.
const plainPart = /^[A-Za-z0-9._-]+(?: [A-Za-z0-9._-]+)*$/
const plain = (path: string) => path.split('/').every(part => plainPart.test(part))
// The app does not show a question of more than about 2,000 characters.
const questionLimit = 1_900
const kinds: Record<string, string> = { account: 'account number', ssn: 'Social Security number', ein: 'EIN', phone: 'phone number', email: 'email address' }

export function reviewCard(shown: ReviewShown): Drawn {
  if (!Array.isArray(shown.places) || !/^[0-9a-f]{8}$/.test(shown.ref)) return undefined
  if (![shown.project, ...shown.places.filter(place => place.file).map(place => place.where)].every(plain)) return undefined
  // Backticks keep the app from reading __ in a name as bold.
  const label = (place: Place) => place.file ? `\`${place.where}\`${place.old ? ' (old version)' : ''}` : place.where
  const rows = new Map<string, Map<number, string[]>>()
  for (const place of shown.places) {
    const lines = rows.get(label(place)) ?? new Map<number, string[]>()
    const kind = kinds[place.kind] ?? place.kind
    const found = lines.get(place.line) ?? []
    lines.set(place.line, found.includes(kind) ? found : [...found, kind])
    rows.set(label(place), lines)
  }
  const text = [
    'A code review was held because it may contain an ID number.',
    `Review: ${shown.ref}`,
    `Project: \`${shown.project}\``,
    'What it looks like, and where:',
    ...[...rows].map(([where, lines]) =>
      `\u2022 ${where}: ${[...lines].map(([line, found]) => `line ${line} (${found.join(' or ')})`).join(', ')}`),
    `Yes sends this exact review to ${shown.company}, once, within 7 days (changes ${shown.commits}). Choose it only if these are made-up numbers or you're fine sending them. Agent Bridge looks for ID numbers, phone numbers and email addresses. It does not look for passwords.`,
  ].join('\n')
  return text.length <= questionLimit ? { text, options: [no, reviewAnswer] } : undefined
}

export function projectCard(shown: ProjectShown): Drawn {
  if (!shown.project.startsWith('/') || !plain(shown.project.slice(1)) || shown.project.length > 400) return undefined
  return {
    text: [
      'May Claude, Codex and Gemini work on this project?',
      `Project: \`${shown.project.split('/').at(-1)}\``,
      `Folder: \`${shown.project}\``,
      'A yes lets them read its files and work on copies of it. It covers only this project, until you take it back.',
      ...(shown.client_work_allowed ? [] : ['If it has client files, choose No. Agent Bridge is set to keep those private.']),
    ].join('\n'),
    options: [no, ...Object.keys(projectAnswers).filter(one => shown.client_work_allowed || projectAnswers[one] === 'own')],
  }
}

export function limitCard(shown: LimitShown): Drawn {
  const name = services[shown.service]
  if (!name || !/^[A-Za-z0-9,:+ -]{5,60}$/.test(shown.when)) return undefined
  return {
    text: [
      `${name} has used ${Math.floor(shown.used_percent)}% and stopped at your limit.`,
      `Yes raises that limit to 100% until its usage resets on ${shown.when}.`,
      'It usually starts within about 10 minutes, and it stops at 100%. Agent Bridge never buys extra usage. If you turned on paid extra usage with the service, a little could be used before it stops.',
    ].join('\n'),
    options: [no, limitAnswer],
  }
}
