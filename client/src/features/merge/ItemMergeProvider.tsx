import { createContext, useCallback, useContext, useMemo, useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import type { ItemType } from '../../api/itemMerge'
import { bumpDataEpoch } from '../../app/dataEpoch'
import { useNotify } from '../../components/ui/Notice'
import { primaryFocusable } from '../../components/ui/useRowMenu'
import { MergeDialog, type MergeEntity } from './MergeDialog'

// Contract: contracts/entity-merge-songs-albums.md §11.5. Artist rows reuse it with the existing artist dialog.
export type ItemMergeRequest = { entityType: ItemType | 'artist'; source: MergeEntity }
type Api = { request(request: ItemMergeRequest, list: HTMLElement | null): void }
const Context = createContext<Api | null>(null)

/** Row menus call this; null outside the provider (rows then simply cannot open the dialog). */
export function useItemMerge(): Api | null { return useContext(Context) }

const FOCUS_POLL_MS = 100
const FOCUS_GIVE_UP_MS = 2500

const rowFor = (key: string) => Array.from(document.querySelectorAll<HTMLElement>('[data-item-key]')).find(row => row.dataset.itemKey === key)

/** After a merge: focus the row now showing the target key; if the list no longer has it, the list container. */
function restoreFocus(sourceKey: string, targetKey: string, list: HTMLElement | null) {
  const started = Date.now()
  const attempt = () => {
    const sourceGone = !rowFor(sourceKey)
    const target = rowFor(targetKey)
    if (target && (sourceGone || Date.now() - started > FOCUS_GIVE_UP_MS)) {
      const link = primaryFocusable(target)
      if (link) link.focus()
      else (list?.isConnected ? list : document.querySelector<HTMLElement>('[data-item-list]'))?.focus()
      return
    }
    if (Date.now() - started > FOCUS_GIVE_UP_MS) {
      const container = list?.isConnected ? list : document.querySelector<HTMLElement>('[data-item-list]')
      container?.focus()
      return
    }
    window.setTimeout(attempt, FOCUS_POLL_MS)
  }
  attempt()
}

/** Owns the single song/album/artist-row merge dialog, the success notification and the post-merge refresh. */
export function ItemMergeProvider({ children }: { children: ReactNode }) {
  const client = useQueryClient()
  const [active, setActive] = useState<(ItemMergeRequest & { id: number }) | null>(null)
  const notify = useNotify()
  const list = useRef<HTMLElement | null>(null)
  const nextId = useRef(0)

  const request = useCallback((req: ItemMergeRequest, container: HTMLElement | null) => {
    list.current = container
    nextId.current += 1
    setActive({ ...req, id: nextId.current })
  }, [])
  const api = useMemo<Api>(() => ({ request }), [request])

  const merged = (result: { source_key: string; canonical_key: string; status: string }, sourceLabel: string, targetLabel: string | null) => {
    bumpDataEpoch()
    void client.invalidateQueries({ predicate: item => item.queryKey[0] !== 'refresh' })
    setActive(null)
    notify(result.status === 'undone' ? 'That merge was already undone on the server. Nothing changed.'
      : `Merged ‘${sourceLabel}’ into ‘${targetLabel ?? 'the target'}’.`)
    if (result.status !== 'undone') restoreFocus(result.source_key, result.canonical_key, list.current)
  }

  return <Context.Provider value={api}>
    {children}
    {active && <MergeDialog key={active.id} entityType={active.entityType} source={active.source}
      onClose={() => setActive(null)} onMerged={(result, target) => merged(result, active.source.label, target?.label ?? null)} />}
  </Context.Provider>
}
