import assert from 'node:assert/strict'
import path from 'node:path'

import { test } from 'vitest'

import {
  buildDesktopBackendEnv,
  desktopProcessAuthorityBootstrapDirs
} from './backend-env'

const GENERATION = 'e2f531e4-14b1-47ff-9f87-bc278cfa816d'

test('Windows backend launch carries a generation-bound process authority envelope', () => {
  const root = 'C:\\repo\\hermes-agent'
  const env = buildDesktopBackendEnv({
    authorityGeneration: GENERATION,
    currentEnv: { Path: 'C:\\Windows\\System32' },
    hermesHome: 'C:\\Users\\test\\AppData\\Local\\hermes',
    parentPid: 4242,
    parentStartedAtMs: 1_700_000_000_123,
    pathModule: path.win32,
    platform: 'win32',
    pythonPathEntries: [root],
    venvRoot: 'C:\\Users\\test\\AppData\\Local\\hermes\\hermes-agent\\venv'
  })

  assert.equal(env.HERMES_DESKTOP_PROCESS_AUTHORITY, 'windows-job-v1')
  assert.equal(env.HERMES_DESKTOP_PROCESS_GENERATION, GENERATION)
  assert.equal(env.HERMES_DESKTOP_PARENT_PID, '4242')
  assert.equal(env.HERMES_DESKTOP_PARENT_STARTED_AT_MS, '1700000000123')
  assert.deepEqual(
    desktopProcessAuthorityBootstrapDirs([root], {
      pathModule: path.win32,
      platform: 'win32'
    }),
    ['C:\\repo\\hermes-agent\\hermes_cli\\desktop_bootstrap']
  )
  assert.equal(
    env.PYTHONPATH.split(';')[0],
    'C:\\repo\\hermes-agent\\hermes_cli\\desktop_bootstrap',
    'the scoped sitecustomize must run before Hermes imports or spawns descendants'
  )
  assert.equal(env.PYTHONPATH.split(';')[1], root)
})

test('non-Windows backends do not receive Windows authority or a sitecustomize path', () => {
  const env = buildDesktopBackendEnv({
    authorityGeneration: GENERATION,
    currentEnv: { PATH: '/usr/bin' },
    hermesHome: '/Users/test/.hermes',
    parentPid: 4242,
    parentStartedAtMs: 1_700_000_000_123,
    pathModule: path.posix,
    platform: 'darwin',
    pythonPathEntries: ['/repo/hermes-agent'],
    venvRoot: '/Users/test/.hermes/hermes-agent/venv'
  })

  assert.equal(env.HERMES_DESKTOP_PROCESS_AUTHORITY, undefined)
  assert.equal(env.HERMES_DESKTOP_PROCESS_GENERATION, undefined)
  assert.equal(env.HERMES_DESKTOP_PARENT_PID, undefined)
  assert.equal(env.HERMES_DESKTOP_PARENT_STARTED_AT_MS, undefined)
  assert.deepEqual(
    desktopProcessAuthorityBootstrapDirs(['/repo/hermes-agent'], {
      pathModule: path.posix,
      platform: 'darwin'
    }),
    []
  )
  assert.equal(env.PYTHONPATH, '/repo/hermes-agent')
})
