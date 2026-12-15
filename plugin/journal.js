// The per-job journal on the laptop: one markdown file per job, one line per wake
// in INDEX.md.  The Python side (src/wakey/journal.py) writes notes from the woken
// turn; this module writes the automatic entry when a turn ends without a note.
// Both sides share the format, the caps and the redaction rules, and a parity test
// feeds the same fixture through both.
import fs from 'node:fs'
import path from 'node:path'

export const SAFE_JOB_RE = /^[A-Za-z0-9._-]{1,128}$/
export const MAX_NOTE = 4000
export const MAX_AUTO = 2000
export const JOB_CAP = 256 * 1024
export const INDEX_CAP = 1024 * 1024
export const KEEP = 3
const UNSAFE_RE = /[^A-Za-z0-9._-]/g
const HEADER_RE = /^## (\S+) seq=([^ ]*) rule=([^ ]*) label=([^ ]*) kind=(\S+)\s*$/

export class JournalError extends Error {}

export function safeJob(job) {
  const text = String(job ?? '').trim()
  if (!text || text.includes('..') || !SAFE_JOB_RE.test(text)) {
    throw new JournalError(`invalid job name ${JSON.stringify(job)}: use [A-Za-z0-9._-] only, `
      + 'at most 128 characters, no ".."')
  }
  return text
}

function safePart(value) {
  return String(value ?? '').slice(0, 128).replace(UNSAFE_RE, '_') || 'unknown'
}

export function journalDir(home) {
  return path.join(home, 'journal')
}

export function jobPath(home, job) {
  return path.join(journalDir(home), `${safeJob(job)}.md`)
}

export function indexFile(home) {
  return path.join(journalDir(home), 'INDEX.md')
}

export function pendingFile(home, session) {
  return path.join(journalDir(home), 'pending', `${safePart(session)}.json`)
}

export function isoAt(ms) {
  return new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z')
}

// -- redaction (same rules and order as src/wakey/redact.py) -----------------

const REDACTED = '<redacted>'
const REDACTIONS = [
  [/hf_[A-Za-z0-9]{20,}/g, `hf_${REDACTED}`],
  [/sk-[A-Za-z0-9_-]{16,}/g, `sk-${REDACTED}`],
  [/gh[pousr]_[A-Za-z0-9]{20,}/g, `gh_${REDACTED}`],
  [/github_pat_[A-Za-z0-9_]{20,}/g, `github_pat_${REDACTED}`],
  [/AKIA[0-9A-Z]{16}/g, `AKIA${REDACTED}`],
  [/xox[abpr]-[A-Za-z0-9-]{10,}/g, `xox${REDACTED}`],
  [/AIza[0-9A-Za-z_-]{30,}/g, `AIza${REDACTED}`],
  [/\b(bearer)\s+[A-Za-z0-9._-]{8,}/gi, `$1 ${REDACTED}`],
  [/\b([A-Za-z0-9_.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|auth[_-]?token))\b(\s*[=:]\s*)("?)([^\s"',;]+)/gi,
    `$1$2$3${REDACTED}`],
  [/-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/g,
    `${REDACTED}-private-key`],
  [/\b([a-z][a-z0-9+.-]*:\/\/)[^/\s:@]+:[^/\s@]+@/gi, `$1${REDACTED}@`],
]

export function redact(text) {
  let out = String(text ?? '')
  if (!out) return out
  for (const [pattern, replacement] of REDACTIONS) out = out.replace(pattern, replacement)
  return out
}

// -- storage ---------------------------------------------------------------

function rotate(file, cap) {
  let size = 0
  try {
    size = fs.statSync(file).size
  } catch {
    return
  }
  if (size < cap) return
  const base = file.replace(/\.md$/, '')
  for (let number = KEEP - 1; number >= 1; number -= 1) {
    const source = `${base}.${number}.md`
    if (!fs.existsSync(source)) continue
    fs.renameSync(source, `${base}.${number + 1}.md`)
  }
  fs.renameSync(file, `${base}.2.md`)
}

function append(file, text, cap) {
  fs.mkdirSync(path.dirname(file), { recursive: true })
  rotate(file, cap)
  fs.appendFileSync(file, text)
}

function read(file) {
  try {
    return fs.readFileSync(file, 'utf8')
  } catch {
    return ''
  }
}

function blocks(text) {
  return text.split(/(?=^## )/m).filter((part) => part.trim() !== '')
}

function header(block) {
  const first = block.split('\n')[0] ?? ''
  const match = HEADER_RE.exec(first)
  return match ? { iso: match[1], seq: match[2], rule: match[3], label: match[4], kind: match[5] } : null
}

function entry(iso, seq, rule, label, kind, text) {
  return `## ${iso} seq=${seq} rule=${safePart(rule) || '-'} label=${safePart(label) || '-'} `
    + `kind=${safePart(kind)}\n${String(text ?? '').trim() || '-'}\n\n`
}

function clean(text, kind) {
  const limit = kind.startsWith('note') ? MAX_NOTE : MAX_AUTO
  return redact(String(text ?? '').trim()).slice(0, limit)
}

export function hasNote(home, job, seqs) {
  const wanted = new Set(seqs.map((seq) => String(Number(seq))))
  return blocks(read(jobPath(home, job))).some((block) => {
    const found = header(block)
    return found && found.kind.split('-')[0] === 'note' && wanted.has(found.seq)
  })
}

export function notesFor(home, job, seqs) {
  const wanted = new Set(seqs.map((seq) => String(Number(seq))))
  const found = []
  for (const block of blocks(read(jobPath(home, job)))) {
    const head = header(block)
    if (!head || head.kind.split('-')[0] !== 'note' || !wanted.has(head.seq)) continue
    const body = block.split('\n').slice(1).join('\n').trim()
    if (body && body !== '-') found.push(body)
  }
  return found
}

export function appendEntry({ home, job, seq, rule = '', label = '', kind = 'note', text = '',
                              now = Date.now(), session = '' }) {
  safeJob(job)
  const entryKind = ['note', 'note-steer', 'note-copy', 'auto', 'auto-steer', 'auto-digest',
    'none'].includes(kind) ? kind : 'note'
  const body = clean(text, entryKind)
  const file = jobPath(home, job)
  const iso = isoAt(now)
  const block = entry(iso, seq, rule, label, entryKind, body)
  let replaced = false
  if (entryKind.startsWith('note')) {
    const kept = []
    for (const candidate of blocks(read(file))) {
      const head = header(candidate)
      const same = head && head.seq === String(Number(seq))
      if (same && ['auto', 'auto-steer', 'none'].includes(head.kind)) {
        replaced = true
        kept.push(block)
        continue
      }
      kept.push(candidate)
    }
    if (replaced) {
      rotate(file, JOB_CAP)
      fs.mkdirSync(path.dirname(file), { recursive: true })
      fs.writeFileSync(file, kept.map((part) => (part.endsWith('\n\n') ? part
        : `${part.replace(/\n+$/, '')}\n\n`)).join(''))
    } else {
      append(file, block, JOB_CAP)
    }
  } else {
    append(file, block, JOB_CAP)
  }
  if (!replaced) {
    let line = `${iso} seq=${seq} ${job} rule=${safePart(rule) || '-'} `
      + `label=${safePart(label) || '-'} kind=${entryKind}`
    if (session) line += ` session=${safePart(session)}`
    append(indexFile(home), `${line}\n`, INDEX_CAP)
  }
  return { job, seq: Number(seq), kind: entryKind, path: file, replaced }
}

export function autoEntry({ home, job, seq, rule = '', label = '', text = '', steered = false,
                            now = Date.now(), session = '' }) {
  const kind = String(text ?? '').trim()
    ? (steered ? 'auto-steer' : 'auto')
    : 'none'
  const body = String(text ?? '').trim() || 'no reply (turn interrupted or no assistant message)'
  return appendEntry({ home, job, seq, rule, label, kind, text: body, now, session })
}

export function copyNote({ home, job, seq, rule = '', label = '', text = '', now = Date.now(),
                           session = '' }) {
  return appendEntry({ home, job, seq, rule, label, kind: 'note-copy', text, now, session })
}

export const PENDING_MAX_JOBS = 200

/**
 * Merge this wake's jobs into the session's pending file instead of replacing it.
 *
 * A later wake used to overwrite the file, so a note for a job of the earlier
 * wake found nothing (`wakey_note` was refused). The file now keeps the union,
 * newest seq per job, bounded to PENDING_MAX_JOBS jobs.
 */
export function writePending({ home, session, jobs, steered = false, now = Date.now() }) {
  const file = pendingFile(home, session)
  fs.mkdirSync(path.dirname(file), { recursive: true })
  const previous = readPending({ home, session })
  const merged = {}
  const old = previous && previous.jobs && typeof previous.jobs === 'object' ? previous.jobs : {}
  for (const [job, entry] of Object.entries(old)) {
    if (entry && typeof entry === 'object') merged[job] = entry
  }
  for (const [job, entry] of Object.entries(jobs || {})) {
    if (!entry || typeof entry !== 'object') continue
    const kept = merged[job]
    if (!kept || Number(entry.seq) >= Number(kept.seq)) merged[job] = entry
  }
  const bounded = Object.fromEntries(
    Object.entries(merged)
      .sort((a, b) => Number(a[1].seq) - Number(b[1].seq))
      .slice(-PENDING_MAX_JOBS))
  const tmp = `${file}.tmp`
  fs.writeFileSync(tmp, JSON.stringify({ session, at: now, steered: Boolean(steered),
    jobs: bounded }))
  fs.renameSync(tmp, file)
  return file
}

export function readPending({ home, session }) {
  try {
    const raw = JSON.parse(read(pendingFile(home, session)) || '{}')
    return raw && typeof raw === 'object' ? raw : {}
  } catch {
    return {}
  }
}

/** The last settled assistant text of a session, or '' when the turn said nothing. */
export function lastAssistantText(agent) {
  const session = agent && agent.session
  if (!session || typeof session.deriveMessages !== 'function') return ''
  let messages = []
  try {
    messages = session.deriveMessages() || []
  } catch {
    return ''
  }
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index]
    if (!message || message.role !== 'assistant') continue
    const content = Array.isArray(message.content) ? message.content : []
    const text = content
      .filter((block) => block && block.type === 'text' && typeof block.text === 'string')
      .map((block) => block.text)
      .join('\n')
      .trim()
    if (text) return text
  }
  return ''
}
