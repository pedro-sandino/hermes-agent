/**
 * Fail-closed lifecycle control for desktop-owned backend children.
 *
 * A numeric PID is observation, never destructive authority. This module only
 * signals a retained ChildProcess-style owner whose lifecycle fields still say
 * it is live. Persisted or reconstructed `{ pid }` records are intentionally
 * rejected. If no owner survives, callers must leave residue and abort the
 * operation rather than rediscovering and killing by PID (#89614).
 *
 * Tree-wide teardown is owned by the generation-bound Windows Job Object
 * installed inside each Desktop backend at Python startup. Closing that job
 * handle terminates the backend and every descendant without any later PID
 * lookup. The retained ChildProcess remains the Electron-side root authority.
 */

export interface BackendProcessRoot {
  pid?: number | null
  exitCode?: null | number
  signalCode?: null | string
}

export interface KillableChild extends BackendProcessRoot {
  killed?: boolean
  /** Accepts NodeJS.Signals (e.g. 'SIGTERM', 'SIGKILL') to match ChildProcess.kill. */
  kill: (signal?: NodeJS.Signals | number | null) => unknown
}

export interface StopBackendTreesForUpdateDeps {
  /** Stops pooled backends through their retained ChildProcess owners. */
  stopAllPoolBackends: () => Promise<void> | void
}

/**
 * True only for a retained owner with a positive PID and explicit live
 * lifecycle state. Missing lifecycle fields mean there is no authority, not
 * that a legacy PID should be trusted.
 */
export function isLiveProcessRoot(root: BackendProcessRoot | null | undefined): boolean {
  return Boolean(
    root &&
      Number.isInteger(root.pid) &&
      (root.pid as number) > 0 &&
      root.exitCode === null &&
      root.signalCode === null
  )
}

function signalRetainedChild(child: KillableChild | null | undefined, signal: NodeJS.Signals): boolean {
  if (!child || !isLiveProcessRoot(child) || typeof child.kill !== 'function') {
    return false
  }

  try {
    return child.kill(signal) !== false
  } catch {
    return false
  }
}

/** Graceful stop through the retained owner only. */
export function stopBackendChild(child: KillableChild | null | undefined): boolean {
  if (!child || child.killed) {
    return false
  }

  return signalRetainedChild(child, 'SIGTERM')
}

/** Forced direct-child stop through the same retained owner only. */
export function forceStopBackendChild(child: KillableChild | null | undefined): boolean {
  return signalRetainedChild(child, 'SIGKILL')
}

/**
 * Begin update teardown without ever converting ownership into a PID.
 * The primary and every pooled backend own generation-bound Job Objects, so
 * terminating their retained roots closes the corresponding job handles and
 * reaps descendants. If a root cannot be signalled, the caller's shim-lock
 * check still aborts the update rather than rediscovering a PID.
 */
export async function stopBackendTreesForUpdate(
  primary: KillableChild | null | undefined,
  deps: StopBackendTreesForUpdateDeps
): Promise<void> {
  stopBackendChild(primary)
  await deps.stopAllPoolBackends()
}
