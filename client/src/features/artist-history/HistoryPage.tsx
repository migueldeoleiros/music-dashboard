import type { HistoryItem } from '../../api/history'
import { Panel } from '../../components/ui/Panel'
import { browserTimezone } from '../dashboard/filters'
import { FloatingNav } from '../../components/ui'
import { EntityList } from '../../components/ui/EntityList'
import { SongRow } from '../../components/ui/SongRow'
import { FeedError, FeedSkeleton, LoadMore, useRestartNotice } from './FeedParts'
import { usePagedFeed } from './usePagedFeed'
import '../../styles/artist-history.css'

export function adjacentGroups(items: HistoryItem[]) {
  const groups: { label: string; items: HistoryItem[] }[] = []
  for (const item of items) {
    const previous = groups.at(-1)
    if (previous?.label === item.group) previous.items.push(item)
    else groups.push({ label: item.group, items: [item] })
  }
  return groups
}

export function HistoryPage() {
  const timezone = browserTimezone()
  const feed = usePagedFeed<HistoryItem>(`/api/history?${new URLSearchParams({ tz: timezone, limit: '50' })}`)
  useRestartNotice(feed.restarted, 'Listening data changed or the page expired. History reloaded.')
  const groups = adjacentGroups(feed.pages.flatMap(page => page.items))
  return <main className="app history-page">
    <FloatingNav items={['home', 'search']} />
    <header><h1>Listening history</h1></header>
    {groups.map((group, index) => <Panel key={index} title={group.label}><EntityList label={group.label} itemList>{group.items.map((song, index) => <SongRow key={index} song={song} />)}</EntityList></Panel>)}
    {feed.loading && !groups.length && <Panel title="Loading history" busy><FeedSkeleton /></Panel>}
    {!feed.loading && !feed.error && !groups.length && <p className="entity-empty">No listening history yet.</p>}
    <FeedError error={feed.error} retry={feed.retry} />
    <LoadMore {...feed} onLoad={feed.loadMore} automatic skeleton={groups.length > 0} />
  </main>
}
