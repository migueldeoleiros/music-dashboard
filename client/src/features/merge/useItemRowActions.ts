import { MERGE_UNAVAILABLE_HERE, type ItemAction, type ItemType } from '../../api/itemMerge'
import type { ActionMenuItem } from '../../components/ui/ActionMenu'
import { useRowMenu } from '../../components/ui/useRowMenu'
import { ytMusicSearchUrl } from '../../components/ui/ytMusic'
import { useItemMerge } from './ItemMergeProvider'

export type ItemRow = {
  entityType: ItemType
  /** Row key as displayed (rankings) — used only to find the row again after a merge. */
  rowKey: string
  title: string
  primaryArtist?: string | null
  artists?: string[]
  imageUrl?: string | null
  action?: ItemAction | null
}

const noun = { song: 'Song', album: 'Album' } as const

/**
 * Menu (Merge, then Search on YouTube Music) and triggers for one song/album row. The merge source key is ONLY
 * `action.merge_source_key` (§3.1): never derived from labels or other keys. Without it Merge is shown unavailable.
 */
export function useItemRowActions(row: ItemRow | null) {
  const merge = useItemMerge()
  const sourceKey = row?.action?.merge_source_key ?? null
  const reason = row ? (row.action ? row.action.unavailable_reason?.trim() || undefined : MERGE_UNAVAILABLE_HERE) : undefined
  const items: ActionMenuItem[] = []
  if (row) {
    items.push(sourceKey && merge
      ? { kind: 'button', label: 'Merge', onSelect: () => merge.request(
        { entityType: row.entityType, source: { key: sourceKey, label: row.title, artists: row.artists, imageUrl: row.imageUrl } },
        document.activeElement?.closest<HTMLElement>('[data-item-list]') ?? document.querySelector<HTMLElement>('[data-item-list]')) }
      : { kind: 'button', label: 'Merge', onSelect: () => undefined, disabledReason: reason ?? 'This item cannot be merged right now.' })
    if (row.title.trim()) items.push({ kind: 'link', label: 'Search', hint: 'Search on YouTube Music', href: ytMusicSearchUrl(row.title, row.primaryArtist) })
  }
  const menu = useRowMenu(row ? { label: `${noun[row.entityType]} actions`, openerLabel: `Actions for ‘${row.title || 'Missing title'}’`, items } : null)
  return {
    rowProps: row ? { ...menu.rowProps, 'data-item-key': row.rowKey } : {},
    children: menu.children,
  }
}
