/**
 * Refuse Node tests that touch live project workspaces or this checkout's real
 * .wakey state. Test fixtures belong in a fresh temporary directory.
 *
 * The public fs object is shared by the bridge, journal and tests, so wrapping
 * its path-taking methods covers synchronous, callback and promise I/O before
 * the real filesystem operation runs. Violations are recorded; the default
 * guard also marks the test process failed if production code catches one.
 */
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..')
const UNGUARDED_REALPATH = fs.realpathSync.native

export class WorkspaceAccessViolation extends Error {
  constructor(message) {
    super(message)
    this.name = 'WorkspaceAccessViolation'
  }
}

function pathText(value) {
  if (typeof value === 'string') return value
  if (Buffer.isBuffer(value) || value instanceof Uint8Array) return Buffer.from(value).toString()
  if (value instanceof URL) {
    if (value.protocol !== 'file:') return null
    try { return fileURLToPath(value) } catch { return null }
  }
  return null
}

function normalize(value, resolveLinks = false) {
  const text = pathText(value)
  if (text === null) return null
  let absolute
  try {
    absolute = path.resolve(text)
    if (resolveLinks) {
      try { absolute = UNGUARDED_REALPATH(absolute) } catch { /* nonexistent write target */ }
    }
  } catch {
    return null
  }
  let normalized = path.normalize(absolute)
  const root = path.parse(normalized).root
  while (normalized.length > root.length && /[\\/]$/.test(normalized)) {
    normalized = normalized.slice(0, -1)
  }
  return process.platform === 'win32' ? normalized.toLowerCase() : normalized
}

function contains(root, candidate) {
  if (root === candidate) return true
  const prefix = root.endsWith(path.sep) ? root : root + path.sep
  return candidate.startsWith(prefix)
}

/** The real roots configured for this checkout, not values invented by a test. */
export function discoverForbiddenRoots(repoRoot = REPO_ROOT, stateDir = path.join(repoRoot, '.wakey')) {
  const roots = new Set([normalize(stateDir, true)])
  const workspaces = new Set()
  try {
    const raw = JSON.parse(fs.readFileSync(path.join(stateDir, 'wakey-plugin-state.json'), 'utf8'))
    if (raw && typeof raw === 'object') {
      if (raw.workspaces && typeof raw.workspaces === 'object') {
        for (const value of Object.values(raw.workspaces)) {
          const item = normalize(value, true)
          if (item) workspaces.add(item)
        }
      }
      if (Array.isArray(raw.liveSessions)) {
        for (const row of raw.liveSessions) {
          const item = row && normalize(row.cwd, true)
          if (item) workspaces.add(item)
        }
      }
      if (raw.knownSessions && typeof raw.knownSessions === 'object') {
        for (const value of Object.values(raw.knownSessions)) {
          const item = normalize(value, true)
          if (item) workspaces.add(item)
        }
      }
    }
  } catch { /* no live state on a clean checkout */ }
  const repo = normalize(repoRoot, true)
  const temp = normalize(os.tmpdir(), true)
  const external = new Set([...workspaces].filter((entry) =>
    entry !== repo && !contains(repo, entry) && !contains(temp, entry)))
  for (const entry of external) roots.add(entry)
  if (external.size > 1) {
    let common = [...external][0]
    for (const entry of external) {
      while (!contains(common, entry) && common !== path.parse(common).root) {
        common = path.dirname(common)
      }
      if (common === path.parse(common).root) break
    }
    if (common !== path.parse(common).root && !contains(repo, common) && !contains(temp, common)) {
      roots.add(common)
    }
  }
  return [...roots].sort()
}

const PATH_METHODS = [
  'access', 'accessSync', 'appendFile', 'appendFileSync', 'chmod', 'chmodSync',
  'chown', 'chownSync', 'copyFile', 'copyFileSync', 'cp', 'cpSync',
  'createReadStream', 'createWriteStream', 'exists', 'existsSync', 'glob', 'globSync',
  'lchown', 'lchownSync', 'link', 'linkSync', 'lstat', 'lstatSync', 'lutimes', 'lutimesSync',
  'mkdir', 'mkdirSync', 'mkdtemp', 'mkdtempDisposableSync', 'mkdtempSync', 'open', 'openAsBlob',
  'openAsBlobSync', 'openSync', 'opendir', 'opendirSync', 'readFile', 'readFileSync',
  'readdir', 'readdirSync', 'readlink', 'readlinkSync', 'realpath', 'realpathSync',
  'rename', 'renameSync', 'rm', 'rmSync', 'rmdir', 'rmdirSync', 'stat', 'statSync',
  'statfs', 'statfsSync', 'symlink', 'symlinkSync', 'truncate', 'truncateSync',
  'unlink', 'unlinkSync', 'unwatchFile', 'utimes', 'utimesSync', 'watch', 'watchFile',
  'writeFile', 'writeFileSync',
]
const TWO_PATH_METHODS = new Set([
  'copyFile', 'copyFileSync', 'cp', 'cpSync', 'link', 'linkSync',
  'rename', 'renameSync', 'symlink', 'symlinkSync',
])
const PROMISE_METHODS = [
  'access', 'appendFile', 'chmod', 'chown', 'copyFile', 'cp', 'glob', 'lchmod', 'lchown',
  'link', 'lstat', 'lutimes', 'mkdir', 'mkdtemp', 'mkdtempDisposable', 'open', 'opendir',
  'readFile', 'readdir', 'readlink', 'realpath', 'rename', 'rm', 'rmdir', 'stat', 'statfs',
  'symlink', 'truncate', 'unlink', 'utimes', 'watch', 'writeFile',
]

export class WorkspaceFsGuard {
  constructor({ fsImpl = fs, roots, autoExit = false } = {}) {
    this.fs = fsImpl
    this.autoExit = autoExit
    this.roots = [...new Set((roots || []).map((root) => normalize(root, true)).filter(Boolean))].sort()
    this.violations = []
    this._saved = []
    this._installed = false
  }

  covers(value) {
    return this._forbidden(normalize(value, false)) || this._forbidden(normalize(value, true))
  }

  _forbidden(candidate) {
    return candidate !== null && this.roots.some((root) => contains(root, candidate))
  }

  _check(operation, value) {
    const display = this.covers(value)
    if (!display) return
    const where = normalize(value, false) || String(value)
    const message = `${operation} touched forbidden real project path ${JSON.stringify(where)}; `
      + 'use a fresh temporary directory, never a live project workspace or the real .wakey'
    this.violations.push(message)
    if (this.autoExit) {
      process.exitCode = 1
      process.stderr.write(`[workspace-guard] ${message}\n`)
    }
    throw new WorkspaceAccessViolation(message)
  }

  install() {
    if (this._installed) return
    for (const name of PATH_METHODS) {
      const original = this.fs[name]
      if (typeof original !== 'function') continue
      const guard = this
      const count = TWO_PATH_METHODS.has(name) ? 2 : 1
      const wrapped = function wrappedFsPath(...args) {
        for (let index = 0; index < Math.min(count, args.length); index += 1) {
          if (typeof args[index] !== 'function') guard._check(name, args[index])
        }
        return original.apply(this, args)
      }
      if (name === 'realpathSync' && typeof original.native === 'function') {
        wrapped.native = function wrappedNativeRealpath(...args) {
          guard._check('realpathSync.native', args[0])
          return original.native.apply(original, args)
        }
      }
      this._saved.push([this.fs, name, original])
      this.fs[name] = wrapped
    }
    if (this.fs.promises) {
      for (const name of PROMISE_METHODS) {
        const original = this.fs.promises[name]
        if (typeof original !== 'function') continue
        const guard = this
        const count = TWO_PATH_METHODS.has(name) ? 2 : 1
        const wrapped = function wrappedPromisePath(...args) {
          for (let index = 0; index < Math.min(count, args.length); index += 1) {
            if (typeof args[index] !== 'function') guard._check(`promises.${name}`, args[index])
          }
          return original.apply(this, args)
        }
        this._saved.push([this.fs.promises, name, original])
        this.fs.promises[name] = wrapped
      }
    }
    this._installed = true
  }

  uninstall() {
    for (const [target, name, original] of this._saved.reverse()) target[name] = original
    this._saved = []
    this._installed = false
  }
}

export const guard = new WorkspaceFsGuard({ roots: discoverForbiddenRoots(), autoExit: true })
guard.install()
