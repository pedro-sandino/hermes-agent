import assert from 'node:assert/strict'

import { test } from 'vitest'

import {
  forceStopBackendChild,
  isLiveProcessRoot,
  requestBackendForceStop,
  requestBackendGracefulStop,
  STOP_ALREADY_EXITED,
  STOP_EXITED,
  STOP_NO_AUTHORITY,
  stopBackendChild,
  stopBackendTreesForUpdate
} from './backend-child'

const live = (pid: number, kill: (signal: NodeJS.Signals) => unknown = () => true) => ({
  exitCode: null,
  kill,
  killed: false,
  pid,
  signalCode: null
})

const exited = (pid: number, kill: (signal: NodeJS.Signals) => unknown = () => true, code = 0) => ({
  exitCode: code,
  kill,
  killed: false,
  pid,
  signalCode: null
})

const signalled = (
  pid: number,
  kill: (signal: NodeJS.Signals) => unknown = () => true,
  signalCode = 'SIGTERM'
) => ({
  exitCode: null,
  kill,
  killed: true,
  pid,
  signalCode
})

test('only an explicit live retained owner is actionable', () => {
  assert.equal(isLiveProcessRoot(live(4242)), true)
  assert.equal(isLiveProcessRoot(exited(4242)), false)
  assert.equal(isLiveProcessRoot(signalled(4242)), false)
  assert.equal(isLiveProcessRoot({ pid: 4242 }), false)
  assert.equal(isLiveProcessRoot({ exitCode: null, pid: 0, signalCode: null }), false)
  assert.equal(isLiveProcessRoot({ exitCode: null, pid: -991, signalCode: null }), false)
})

test('a reaped owner with a populated PID is never signalled', () => {
  const signals: string[] = []
  const child = exited(4242, signal => signals.push(signal))

  assert.equal(stopBackendChild(child), false)
  assert.equal(requestBackendGracefulStop(child).kind, STOP_ALREADY_EXITED)
  assert.deepEqual(signals, [])
})

test('PID-only residue has no destructive authority', () => {
  const pidOnly = { exitCode: null, pid: 9999, signalCode: null }

  assert.equal(stopBackendChild(pidOnly as any), false)
  assert.equal(requestBackendGracefulStop(pidOnly as any).kind, STOP_NO_AUTHORITY)
})

test('graceful stop signals the retained owner without a PID mutator', () => {
  const signals: string[] = []
  const child = live(1234, signal => signals.push(signal))

  assert.equal(stopBackendChild(child), true)
  assert.equal(requestBackendGracefulStop(live(1235)).kind, STOP_EXITED)
  assert.deepEqual(signals, ['SIGTERM'])
})

test('forced stop uses the retained platform authority command', () => {
  const windowsSignals: string[] = []
  const posixSignals: string[] = []

  assert.equal(forceStopBackendChild(live(1, signal => windowsSignals.push(signal)), 'win32'), true)
  assert.equal(forceStopBackendChild(live(2, signal => posixSignals.push(signal)), 'linux'), true)
  assert.equal(requestBackendForceStop(live(3), 'darwin').kind, STOP_EXITED)
  assert.deepEqual(windowsSignals, ['SIGKILL'])
  assert.deepEqual(posixSignals, ['SIGUSR2'])
})

test('child.kill failures remain typed and fail closed', () => {
  const child = live(9, () => {
    throw new Error('EPERM')
  })

  assert.equal(stopBackendChild(child), false)
  assert.match(requestBackendGracefulStop(child).detail || '', /EPERM/)
})

test('update teardown signals retained primary before stopping the pool', async () => {
  const calls: string[] = []
  const primaryChild = live(2002, signal => calls.push(`primary:${signal}`))

  const result = await stopBackendTreesForUpdate(primaryChild, {
    stopAllPoolBackends: () => calls.push('pool-stopped')
  })

  assert.equal(result.kind, STOP_EXITED)
  assert.deepEqual(calls, ['primary:SIGTERM', 'pool-stopped'])
})
