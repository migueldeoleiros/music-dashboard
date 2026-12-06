import type { PublicSong } from '../../api/history'
import { Panel } from '../../components/ui'
import { SongRow } from '../../components/ui/SongRow'
import { FeedError, FeedSkeleton, LoadMore, useRestartNotice } from './FeedParts'
import { usePagedFeed } from './usePagedFeed'

/** Recent plays feed for one entity (artist or genre): `api` is the entity base URL; `excludeArtistKey` is the artist page's own artist. */
export function RecentSongs({ api, excludeArtistKey }: { api: string; excludeArtistKey?: string }) {
  const feed = usePagedFeed<PublicSong>(`${api}/recent?limit=50`)
  useRestartNotice(feed.restarted, 'Listening data changed. Recent songs reloaded.')
  const items = feed.pages.flatMap(page => page.items)
  return <Panel title="Recent songs">
    {feed.loading && !items.length && <FeedSkeleton />}
    <ol className="entity-list" data-item-list="" tabIndex={-1}>{items.map((song, index) => <SongRow key={index} song={song} excludeArtistKey={excludeArtistKey} />)}</ol>
    {!feed.loading && !feed.error && !items.length && <p className="entity-empty">No recent songs yet.</p>}
    <FeedError error={feed.error} retry={feed.retry} />
    <LoadMore {...feed} onLoad={feed.loadMore} skeleton={items.length > 0} />
  </Panel>
}
