import { MERGE_UNAVAILABLE_GENERIC, MERGE_UNAVAILABLE_HERE, type ItemAction, type ItemType } from '../../api/itemMerge'
import type { ActionMenuItem } from '../../components/ui/ActionMenu'
import { useRowMenu } from '../../components/ui/useRowMenu'
import { ytMusicSearchUrl } from '../../components/ui/ytMusic'
import { reliableArtistKey } from '../artist-history/ArtistLinks'
import { useItemMerge } from './ItemMergeProvider'

export type ItemRow = {
  entityType: ItemType | 'artist'
  /** Row key as displayed (rankings) — used to find the row again after a merge; for artist rows it is the merge source key. */
  rowKey: string
  title: string
  primaryArtist?: string | null
  artists?: string[]
  imageUrl?: string | null
  action?: ItemAction | null
}

const noun = { song: 'Song', album: 'Album', artist: 'Artist' } as const
const NO_ARTIST_KEY = 'This artist has no key that can be merged.'

/**
 * Menu (Merge, then Search on YouTube Music) and triggers for one song/album/artist row. The song/album merge source
 * key is ONLY `action.merge_source_key` (§3.1): never derived from labels or other keys. An artist row's source is its
 * own ranking key, and only when it is a reliable artist key. Without a key Merge is shown unavailable.
 */
export function useItemRowActions(row: ItemRow | null) {
  const merge = useItemMerge()
  const isArtist = row?.entityType === 'artist'
  const sourceKey = isArtist ? (reliableArtistKey(row.rowKey) ? row.rowKey : null) : row?.action?.merge_source_key ?? null
  const reason = !row ? undefined : isArtist ? NO_ARTIST_KEY : row.action ? row.action.unavailable_reason?.trim() || undefined : MERGE_UNAVAILABLE_HERE
  const items: ActionMenuItem[] = []
  if (row) {
    items.push(sourceKey && merge
      ? { kind: 'button', label: 'Merge', onSelect: () => merge.request(
        { entityType: row.entityType, source: { key: sourceKey, label: row.title, artists: row.artists, imageUrl: row.imageUrl } },
        document.activeElement?.closest<HTMLElement>('[data-item-list]') ?? document.querySelector<HTMLElement>('[data-item-list]')) }
      : { kind: 'button', label: 'Merge', onSelect: () => undefined, disabledReason: reason ?? MERGE_UNAVAILABLE_GENERIC })
    if (row.title.trim()) items.push({ kind: 'link', label: 'Search', hint: 'Search on YouTube Music', href: ytMusicSearchUrl(row.title, row.primaryArtist) })
  }
  const menu = useRowMenu(row ? { label: `${noun[row.entityType]} actions`, items } : null)
  return {
    rowProps: row ? { ...menu.rowProps, 'data-item-key': row.rowKey } : {},
    children: menu.children,
  }
}
