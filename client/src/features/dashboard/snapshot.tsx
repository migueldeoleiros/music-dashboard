import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { ApiError } from '../../api/client'

export type SnapshotInfo = { id: number; built_at: string }
type Pin = { ready: boolean; snapshot: SnapshotInfo | null }
type Value = { ready: boolean; snapshot: SnapshotInfo | null; adopt: (snapshot: SnapshotInfo | null | undefined) => void; expire: () => void }

// Without a provider (other pages, isolated components) requests stay unpinned and never wait.
const SnapshotContext = createContext<Value | null>(null)
const UNPINNED: Value = { ready: true, snapshot: null, adopt: () => {}, expire: () => {} }

/** The summary response names the current snapshot; every other dashboard request is pinned to it.
 *  `bypass` releases the wait when no summary will be requested (invalid period). */
export function SnapshotProvider({ bypass = false, children }: { bypass?: boolean; children: ReactNode }) {
  const queryClient = useQueryClient()
  const [pin, setPin] = useState<Pin>({ ready: false, snapshot: null })
  const adopt = useCallback((snapshot: SnapshotInfo | null | undefined) => setPin(previous => previous.ready ? previous : { ready: true, snapshot: snapshot ?? null }), [])
  // 410: the pinned snapshot was retired. Drop the pin and refetch the summary (which names the new current one);
  // charts are keyed by the pin, so they refetch together once it is adopted.
  const expire = useCallback(() => {
    setPin(previous => previous.ready ? { ready: false, snapshot: null } : previous)
    void queryClient.resetQueries({ queryKey: ['/api/summary'] })
  }, [queryClient])
  const value = useMemo(() => ({ ready: pin.ready || bypass, snapshot: pin.snapshot, adopt, expire }), [pin, bypass, adopt, expire])
  return <SnapshotContext.Provider value={value}>{children}</SnapshotContext.Provider>
}

export function useSnapshot(): Value { return useContext(SnapshotContext) ?? UNPINNED }

/** Call with a query's error: a 410 refreshes the whole dashboard as a unit. */
export function useExpireOn410(error: unknown) {
  const { expire } = useSnapshot()
  useEffect(() => { if (error instanceof ApiError && error.status === 410) expire() }, [error, expire])
}

const stamp = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })

/** Footer line: when the statistics snapshot on screen was built. Absent on the legacy path. */
export function SnapshotFreshness() {
  const { snapshot } = useSnapshot()
  if (!snapshot) return null
  return <p className="sync-status snapshot-freshness" title={`Snapshot #${snapshot.id}`}>Statistics built <time dateTime={snapshot.built_at}>{stamp.format(new Date(snapshot.built_at))}</time></p>
}
