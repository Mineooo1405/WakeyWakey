import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import {
  REPO_ROOT, WorkspaceAccessViolation, WorkspaceFsGuard, discoverForbiddenRoots, guard,
} from './workspace-guard.mjs'

test('workspace guard covers live state and discovers real project workspaces', () => {
  assert.equal(guard.covers(path.join(REPO_ROOT, '.wakey')), true)
  assert.equal(guard.covers(path.join(REPO_ROOT, '.wakey', 'jobs', 'anything')), true)
  assert.equal(guard.covers(path.join(REPO_ROOT, 'src', 'wakey', 'cli.py')), false)

  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'wakey-guard-home-'))
  const state = {
    workspaces: { dense: 'D:\\RealProjects\\DenseAnalysis' },
    knownSessions: { old: 'D:\\RealProjects\\OtherProject' },
  }
  fs.writeFileSync(path.join(home, 'wakey-plugin-state.json'), JSON.stringify(state))
  const synthetic = new WorkspaceFsGuard({
    roots: discoverForbiddenRoots(REPO_ROOT, home),
  })
  assert.equal(synthetic.covers('D:\\RealProjects\\DenseAnalysis\\.wakey\\session.json'), true)
  assert.equal(synthetic.covers('D:\\RealProjects\\OtherProject\\script.py'), true)
  assert.equal(synthetic.covers(path.join(home, 'wakey-plugin-state.json')), true)
})

test('workspace guard blocks read, write, list, mutate, callback and promise I/O', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'wakey-guard-test-'))
  const secret = path.join(root, 'result.txt')
  const written = path.join(root, 'written.txt')
  const moved = path.join(root, 'moved.txt')
  fs.writeFileSync(secret, 'original')
  fs.mkdirSync(path.join(root, 'subdir'))

  const synthetic = new WorkspaceFsGuard({ roots: [root] })
  synthetic.install()
  try {
    assert.throws(() => fs.readFileSync(secret, 'utf8'), WorkspaceAccessViolation)
    assert.throws(() => fs.writeFileSync(written, 'new'), WorkspaceAccessViolation)
    assert.throws(() => fs.readdirSync(root), WorkspaceAccessViolation)
    assert.throws(() => fs.renameSync(secret, moved), WorkspaceAccessViolation)
    assert.throws(() => fs.existsSync(secret), WorkspaceAccessViolation)
    assert.throws(() => fs.readFile(secret, 'utf8', () => {}), WorkspaceAccessViolation)
    await assert.rejects(async () => fs.promises.readFile(secret, 'utf8'), WorkspaceAccessViolation)
    assert.equal(synthetic.violations.length, 7)
    assert.ok(synthetic.violations.every((line) => line.includes('forbidden real project path')))
  } finally {
    synthetic.uninstall()
  }
  assert.equal(fs.readFileSync(secret, 'utf8'), 'original')
  assert.deepEqual(fs.readdirSync(root).sort(), ['result.txt', 'subdir'])
  assert.equal(fs.existsSync(written), false)
})
