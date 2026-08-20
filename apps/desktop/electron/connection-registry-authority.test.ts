import assert from 'node:assert/strict'

import { test } from 'vitest'

import type { ConnectionRegistry, RegistryConnection } from './connection-registry'
import { REGISTRY_VERSION, resolvedConnectionId } from './connection-registry'

function registryWith(...connections: RegistryConnection[]): ConnectionRegistry {
  return {
    version: REGISTRY_VERSION,
    primary: connections[0]?.id ?? 'local',
    launchMode: 'primary',
    lastUsed: connections[0]?.id ?? 'local',
    connections
  }
}

const local: RegistryConnection = { id: 'local', kind: 'local', label: 'This device' }
const alpha: RegistryConnection = {
  id: 'alpha',
  kind: 'remote',
  label: 'Alpha',
  url: 'https://alpha.example:9443'
}
const beta: RegistryConnection = {
  id: 'beta',
  kind: 'remote',
  label: 'Beta',
  url: 'https://beta.example:9443'
}
const ssh: RegistryConnection = {
  id: 'work-ssh',
  kind: 'ssh',
  label: 'Work SSH',
  host: 'work-host',
  user: 'root'
}

test('resolvedConnectionId treats an exact registered connectionId as authoritative', () => {
  const registry = registryWith(local, alpha, beta)

  assert.equal(
    resolvedConnectionId(registry, {
      connectionId: 'beta',
      mode: 'remote',
      remoteKind: 'url',
      baseUrl: alpha.url
    }),
    'beta'
  )
})

test('resolvedConnectionId fails closed for any explicit but invalid qualification', () => {
  const registry = registryWith(local, alpha)
  const misleadingLegacyShape = {
    mode: 'remote' as const,
    remoteKind: 'url' as const,
    baseUrl: alpha.url
  }

  assert.equal(resolvedConnectionId(registry, { ...misleadingLegacyShape, connectionId: 'missing' }), null)
  assert.equal(resolvedConnectionId(registry, { ...misleadingLegacyShape, connectionId: '' }), null)
  assert.equal(resolvedConnectionId(registry, { ...misleadingLegacyShape, connectionId: null }), null)
  assert.equal(resolvedConnectionId(registry, { ...misleadingLegacyShape, connectionId: undefined }), null)
})

test('resolvedConnectionId preserves unique legacy descriptor inference', () => {
  const registry = registryWith(local, alpha, ssh)

  assert.equal(resolvedConnectionId(registry, { mode: 'local' }), 'local')
  assert.equal(
    resolvedConnectionId(registry, {
      mode: 'remote',
      remoteKind: 'url',
      baseUrl: 'https://alpha.example:9443/'
    }),
    'alpha'
  )
  assert.equal(
    resolvedConnectionId(registry, {
      mode: 'remote',
      remoteKind: 'ssh',
      remoteHost: 'ROOT@WORK-HOST'
    }),
    'work-ssh'
  )
})

test('resolvedConnectionId fails closed when a legacy URL descriptor has multiple matches', () => {
  const duplicate: RegistryConnection = {
    id: 'alpha-alias',
    kind: 'cloud',
    label: 'Alpha alias',
    url: 'https://alpha.example:9443/'
  }
  const registry = registryWith(local, alpha, duplicate)

  assert.equal(
    resolvedConnectionId(registry, {
      mode: 'remote',
      remoteKind: 'url',
      baseUrl: alpha.url
    }),
    null
  )
})

test('resolvedConnectionId fails closed when a legacy SSH or local descriptor has multiple matches', () => {
  const duplicateSsh: RegistryConnection = {
    id: 'work-ssh-alias',
    kind: 'ssh',
    label: 'Work SSH alias',
    host: 'WORK-HOST',
    user: 'ROOT'
  }
  const duplicateLocal: RegistryConnection = { id: 'local-alias', kind: 'local', label: 'Local alias' }

  assert.equal(
    resolvedConnectionId(registryWith(local, ssh, duplicateSsh), {
      mode: 'remote',
      remoteKind: 'ssh',
      remoteHost: 'root@work-host'
    }),
    null
  )
  assert.equal(resolvedConnectionId(registryWith(local, duplicateLocal), { mode: 'local' }), null)
})
