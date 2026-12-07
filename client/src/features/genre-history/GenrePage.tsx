import { useEffect, useRef } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { components } from '../../api/schema'
import { fetchHistoryJson, genreApi, HistoryApiError, type ArtistRankedItem, type GenreArtistItem, type GenreSummary } from '../../api/history'
import { FloatingNav, Panel } from '../../components/ui'
import { useDataEpoch } from '../../app/dataEpoch'
import { formatMetric, metricParams, useMetric } from '../../app/metric'
import { MetricToggle } from '../dashboard/MetricToggle'
import { RankingList } from '../dashboard/RankingList'
import { RankingSkeleton } from '../dashboard/ChartSkeleton'
import { FeedError, LoadMore, useRestartNotice } from '../artist-history/FeedParts'
import { RecentSongs } from '../artist-history/RecentSongs'
import { RollingHeatmap } from '../artist-history/RollingHeatmap'
import { usePagedFeed } from '../artist-history/usePagedFeed'
import '../../styles/artist-history.css'

type RankingData = components['schemas']['RankingResponse']
type Dimension = 'artists' | 'tracks'

const TITLES: Record<Dimension, string> = { artists: 'Top artists', tracks: 'Top songs' }

function Feed({ genreKey, dimension }: { genreKey: string; dimension: Dimension }) {
  const metric = useMetric()
  const feed = usePagedFeed<GenreArtistItem | ArtistRankedItem>(`${genreApi(genreKey)}/rankings/${dimension}?${new URLSearchParams({ limit: '10', ...metricParams(metric) })}`)
  useRestartNotice(feed.restarted, 'Listening data changed. Rankings reloaded.')
  const items = feed.pages.flatMap(page => page.items)
  const data = { dimension, items: items.map(item => ({ ...item, mbid: null, metadata_state: item.label ? 'resolved' : 'missing' })) } as unknown as RankingData
  return <Panel title={TITLES[dimension]} variant="ranking" busy={feed.loading && !items.length}>
    {(items.length > 0 || (!feed.loading && !feed.error)) && <RankingList data={data} />}
    {feed.loading && !items.length && <RankingSkeleton label={TITLES[dimension]} />}
    <FeedError error={feed.error} retry={feed.retry} />
    <LoadMore {...feed} onLoad={feed.loadMore} />
  </Panel>
}

const FAILURES: Record<number, { title: string; text: string }> = {
  400: { title: 'Invalid genre link', text: 'This genre link is not valid. Return to the dashboard to find a genre.' },
  404: { title: 'Genre not found', text: 'This genre is not available. Return to the dashboard to find a genre.' },
}

function Failure({ error, retry }: { error: Error; retry: () => void }) {
  const known = error instanceof HistoryApiError ? FAILURES[error.status] : undefined
  if (known) return <section><h1>{known.title}</h1><p>{known.text}</p></section>
  const unavailable = error instanceof HistoryApiError && error.status === 503
  return <section><h1>{unavailable ? 'Genre data unavailable' : 'Could not load genre'}</h1><FeedError error={error} retry={retry} /></section>
}

export function GenrePage({ genreKey }: { genreKey: string }) {
  const metric = useMetric()
  const epoch = useDataEpoch()
  const query = useQuery({ queryKey: ['genre-summary', genreKey, metric], queryFn: ({ signal }) => fetchHistoryJson<GenreSummary>(`${genreApi(genreKey)}?${new URLSearchParams(metricParams(metric))}`, signal), retry: false })
  const { refetch } = query
  const seenEpoch = useRef(epoch)
  useEffect(() => {
    if (seenEpoch.current === epoch) return
    seenEpoch.current = epoch
    void refetch()
  }, [epoch, refetch])
  const genre = query.data
  return <main className="app artist-page genre-page">
    <FloatingNav items={['home', 'history', 'search']} />
    {query.isPending && <p role="status">Loading genre…</p>}
    {query.error && <Failure error={query.error} retry={() => void refetch()} />}
    {genre && <>
      <header className="artist-profile"><div><h1>{genre.label}</h1>
        <p className="artist-total">{formatMetric(genre.total_listens, metric)}{metric === 'listens' && <> <span>listens</span></>}</p>
        {genre.total_listens === 0 && <p className="entity-secondary">No plays in this genre yet.</p>}
        <MetricToggle />
      </div></header>
      <RollingHeatmap key={`heatmap-${genreKey}`} queryKey={['genre-heatmap', genreKey]} api={genreApi(genreKey)} />
      <div className="grid-2">
        <Feed key={`artists-${genreKey}`} genreKey={genreKey} dimension="artists" />
        <Feed key={`tracks-${genreKey}`} genreKey={genreKey} dimension="tracks" />
      </div>
      <RecentSongs key={`recent-${genreKey}`} api={genreApi(genreKey)} />
    </>}
  </main>
}
