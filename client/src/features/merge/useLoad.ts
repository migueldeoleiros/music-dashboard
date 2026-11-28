import { useEffect, useState } from 'react'

export type Load<T> = { status: 'loading' } | { status: 'ready'; data: T } | { status: 'error'; error: unknown }
type Done<T> = { load: unknown; nonce: number; outcome: Load<T> }

/**
 * Abortable one-shot load keyed by the identity of `load` and `nonce` (bump `nonce` to reload).
 * Late responses of an older key are ignored; null `load` means idle. Nothing is cached across mounts.
 */
export function useLoad<T>(load: ((signal: AbortSignal) => Promise<T>) | null, nonce = 0): Load<T> | null {
  const [done, setDone] = useState<Done<T> | null>(null)
  useEffect(() => {
    if (!load) return
    const controller = new AbortController()
    load(controller.signal).then(
      data => { if (!controller.signal.aborted) setDone({ load, nonce, outcome: { status: 'ready', data } }) },
      (error: unknown) => { if (!controller.signal.aborted) setDone({ load, nonce, outcome: { status: 'error', error } }) },
    )
    return () => controller.abort()
  }, [load, nonce])
  if (!load) return null
  return done && done.load === load && done.nonce === nonce ? done.outcome : { status: 'loading' }
}

export function useDebounced<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value)
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), delayMs)
    return () => window.clearTimeout(timer)
  }, [value, delayMs])
  return debounced
}
