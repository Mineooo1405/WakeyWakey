/**
 * Two real DSH-side bridge processes sharing one Wakey home.
 * Only the ssh transport and the agent are fake; timers, election, pid
 * liveness, cursors, queues, IPC and delivery are real processes/disk state.
 */
import './workspace-guard.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import { fork } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const fixture = fileURLToPath(new URL('./fixtures/host-child.mjs', import.meta.url))
const tmpRoot = path.join(process.cwd(), '.tmp')

function delay(ms) { return new Promise((resolve) => setTimeout(resolve, ms)) }

async function waitFor(check, what, timeoutMs = 7_000) {
  const deadline = Date.now() + timeoutMs
  let last
  while (Date.now() < deadline) {
    try {
      last = await check()
      if (last) return last
    } catch (err) { last = err }
    await delay(20)
  }
  throw new Error(`timed out waiting for ${what}; last=${last instanceof Error ? last.stack : JSON.stringify(last)}`)
}

function spawnHost(options, label) {
  const child = fork(fixture, [JSON.stringify(options)], {
    cwd: process.cwd(),
    stdio: ['ignore', 'pipe', 'pipe', 'ipc'],
  })
  let stderr = ''
  child.stderr.on('data', (chunk) => { stderr += String(chunk) })
  child.stdout.on('data', () => {})
  let nextId = 1
  const pending = new Map()
  child.on('message', (message) => {
    if (!message || !message.reply) return
    const entry = pending.get(message.reply)
    if (!entry) return
    pending.delete(message.reply)
    entry.resolve(message)
  })
  child.on('exit', (code, signal) => {
    for (const entry of pending.values()) entry.reject(new Error(`${label} exited before reply: ${stderr}`))
    pending.clear()
  })
  function request(cmd, data = {}) {
    const id = nextId++
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(id)
        reject(new Error(`${label} did not answer ${cmd}; stderr=${stderr}`))
      }, 3_000)
      pending.set(id, {
        resolve: (value) => { clearTimeout(timer); resolve(value) },
        reject: (err) => { clearTimeout(timer); reject(err) },
      })
      child.send({ cmd, id, ...data })
    })
  }
  const status = () => request('status').catch((err) => ({ error: err.message }))
  return { child, request, status, stderr: () => stderr }
}

test('two bridge hosts: one stream owner, union of live sessions, once-only cross-host delivery, takeover', { timeout: 30_000 }, async () => {
  fs.mkdirSync(tmpRoot, { recursive: true })
  const root = fs.mkdtempSync(path.join(tmpRoot, 'hosts-test-'))
  const home = path.join(root, 'wakey')
  const workspaceA = path.join(root, 'workspace-a')
  const workspaceB = path.join(root, 'workspace-b')
  fs.mkdirSync(home, { recursive: true })
  fs.mkdirSync(workspaceA)
  fs.mkdirSync(workspaceB)
  const sessions = ['session-host-a-0001', 'session-host-b-0002']
  fs.writeFileSync(path.join(home, 'registrations.json'), JSON.stringify({
    alpha: { session: sessions[0], workspace: workspaceA },
    beta: { session: sessions[1], workspace: workspaceB },
  }))
  const logPath = path.join(home, 'fake-remote-events.jsonl')
  fs.writeFileSync(logPath, '')
  const shared = { home, workspaceA }
  const a = spawnHost({ ...shared, hostId: 'host-a', sessionId: sessions[0], cwd: workspaceA }, 'host-a')
  const b = spawnHost({ ...shared, hostId: 'host-b', sessionId: sessions[1], cwd: workspaceB }, 'host-b')
  const append = (seq, project, workspace, job) => {
    const event = {
      id: `host-test-${job}`,
      seq, type: 'finished', job, project, status: 'failure', label: 'exception',
      digest: `[wakey] ${job} failed`,
      target: `workspace:${workspace}`,
    }
    const line = JSON.stringify(event)
    fs.appendFileSync(logPath, `${line}\n`)
    return line
  }
  let aWasOwner = false
  try {
    await waitFor(async () => {
      const [sa, sb] = await Promise.all([a.status(), b.status()])
      const ids = new Set([...(sa.live || []), ...(sb.live || [])].map((item) => item.id))
      return Number(sa.children) + Number(sb.children) === 1
        && ids.size === 2 && sessions.every((id) => ids.has(id))
        && (Boolean(sa.owner) !== Boolean(sb.owner))
    }, 'one owner and both live sessions in the merged snapshot')
    const [sa0, sb0] = await Promise.all([a.status(), b.status()])
    aWasOwner = Boolean(sa0.owner)
    const owner = aWasOwner ? a : b
    const other = aWasOwner ? b : a
    const owner0 = aWasOwner ? sa0 : sb0
    const other0 = aWasOwner ? sb0 : sa0
    assert.equal(owner0.children, 1)
    assert.equal(other0.children, 0, 'non-owner has no lab stream')

    // beta is registered to session B. The owner may host session A; it must
    // still ingest and persist beta's event for host B to deliver.
    const line1 = append(1, 'beta', workspaceB, 'job-beta-1')
    const sent1 = await owner.request('emit', { line: line1 })
    assert.equal(sent1.ok, true)
    const bAfter1 = await waitFor(async () => {
      const s = await b.status()
      return s.messages?.length === 1 ? s : null
    }, 'event beta delivered by its registered host')
    assert.match(bAfter1.messages[0], /job-beta-1/)
    assert.equal((await a.status()).messages.length, 0,
      'the owner host must not deliver beta to its own unrelated session A')

    // alpha belongs to the other host. Same owner process accepts and routes it.
    const line2 = append(2, 'alpha', workspaceA, 'job-alpha-2')
    assert.equal((await owner.request('emit', { line: line2 })).ok, true)
    const aAfter2 = await waitFor(async () => {
      const s = await a.status()
      return s.messages?.some((text) => text.includes('job-alpha-2')) ? s : null
    }, 'event alpha delivered by its registered host')
    assert.equal(aAfter2.messages.length, 1)
    await delay(120)
    assert.equal((await b.status()).messages.filter((text) => text.includes('job-alpha-2')).length, 0)

    // Persist event 3 in the server log, hand it to the owner, then terminate
    // that owner immediately. The surviving host must take over and get it
    // from the persisted cursor exactly once (whether or not owner acked it).
    // The surviving host must be the one that hosts event 3's session.
    // Otherwise killing the only host that can receive it would make the
    // expected delivery impossible (the test must not assume which host wins).
    const survivorProject = aWasOwner ? 'beta' : 'alpha'
    const survivorWorkspace = aWasOwner ? workspaceB : workspaceA
    const survivorJob3 = 'job-survivor-3-after-kill'
    const line3 = append(3, survivorProject, survivorWorkspace, survivorJob3)
    const handed = await owner.request('emit', { line: line3 })
    assert.equal(handed.ok, true)
    const deadOwner = owner.child
    const survivor = other
    deadOwner.kill()
    const bAfter3 = await waitFor(async () => {
      const s = await survivor.status()
      return s.owner && s.children === 1
        && s.messages?.some((text) => text.includes(survivorJob3)) ? s : null
    }, 'takeover and delivery of event 3', 12_000)
    assert.equal(bAfter3.messages.filter((text) => text.includes(survivorJob3)).length, 1)
    if (aWasOwner) assert.equal(bAfter3.messages.length, 2)
    else assert.equal(bAfter3.messages.filter((text) => /job-alpha-2/.test(text)).length, 1)
    await delay(300)
    const settled = await survivor.status()
    assert.equal(settled.owner, true)
    assert.equal(settled.messages.filter((text) => text.includes(survivorJob3)).length, 1,
      'takeover replays or resumes without losing or duplicating the event')
    assert.deepEqual(
      settled.delivered.filter((id) => id === `host-test-${survivorJob3}`),
      [`host-test-${survivorJob3}`],
    )
  } finally {
    for (const host of [a, b]) {
      if (host.child.exitCode === null && host.child.signalCode === null) host.child.kill()
    }
    await delay(80)
  }
})
