import { useSyncExternalStore } from 'react'

// Bumped whenever server data may have changed under the page (merge, refresh success, stale cursor).
// Paged feeds reset and refetch on change; dashboard queries are invalidated through react-query.
let epoch = 0
const listeners = new Set<() => void>()

export function bumpDataEpoch(): number {
  epoch += 1
  for (const listener of [...listeners]) listener()
  return epoch
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function useDataEpoch(): number {
  return useSyncExternalStore(subscribe, () => epoch, () => epoch)
}
