import type { components } from '../../api/schema'
import { CompactRow, EntityImage, EntityList } from '../../components/ui'
import { artistHref, genreHref, isGenreKey } from '../../app/navigation'
import { EmptyState } from './ChartSection'
import { ArtistLink, reliableArtistKey } from '../artist-history/ArtistLinks'
import { useArtistCredits } from '../artist-history/useArtistCredits'
import { formatMetric, useMetric } from '../../app/metric'
import { useItemRowActions, type ItemRow } from '../merge/useItemRowActions'

// `tagged_only` (genre pages): directly tagged artist with no matching plays: no count, labelled instead.
type Item = components['schemas']['RankedEntity'] & { tagged_only?: boolean }
type Dimension = components['schemas']['RankingResponse']['dimension']

// Whole row links to the primary (first credited) artist; artists link to themselves; unresolved: no link.
// Other credited names link individually (above the row link) and are shown on the secondary line.
// Credits for the whole list come from one batched request (see useArtistCredits).
type Credits = ReturnType<typeof useArtistCredits>
// Tracks -> song rows, albums -> album rows (merge key only `item.action`); artists -> artist rows (key is the row key); genres have no menu.
function useRankingActions(dimension: Dimension, item: Item, text: string, all: Credits) {
  const credits = dimension === 'albums' || dimension === 'tracks' ? all[item.key] ?? [] : []
  const title = item.label ? text : ''
  let row: ItemRow | null = null
  if (dimension === 'artists') row = { entityType: 'artist', rowKey: item.key, title, imageUrl: item.image_url }
  else if (dimension === 'tracks' || dimension === 'albums') {
    row = { entityType: dimension === 'tracks' ? 'song' : 'album', rowKey: item.key, title, primaryArtist: credits[0]?.label,
      artists: credits.map(credit => credit.label), imageUrl: item.image_url, action: item.action }
  }
  return useItemRowActions(row)
}
function linksFor(dimension: Dimension, item: Item, all: Credits, excludeArtistKey?: string) {
  const credits = dimension === 'albums' || dimension === 'tracks' ? all[item.key] ?? [] : []
  const primary = dimension === 'artists' ? { key: item.key, label: item.label } : credits[0]
  if (dimension === 'genres') return { href: isGenreKey(item.key) ? genreHref(item.key) : undefined, others: [] }
  const href = primary && primary.key !== excludeArtistKey && reliableArtistKey(primary.key) ? artistHref(primary.key) : undefined
  return { href, others: credits.slice(1).filter(a => a.key !== excludeArtistKey) }
}

function RankRow({ dimension, item, rank, text, note, credits, excludeArtistKey }: { dimension: Dimension; item: Item; rank: number; text: string; note?: string; credits: Credits; excludeArtistKey?: string }) {
  const { href, others } = linksFor(dimension, item, credits, excludeArtistKey)
  const actions = useRankingActions(dimension, item, text, credits)
  const metric = useMetric()
  const secondary = others.length ? <>{note && `${note} · `}{others.map((a, i) => <span key={i}>{i > 0 && ', '}<ArtistLink artist={a} className="row-inline-link" /></span>)}</> : note
  return <CompactRow rowProps={actions.rowProps} menu={actions.children} rank={item.tagged_only ? undefined : rank} label={text} href={href} src={item.image_url} showImage={dimension !== 'genres'} secondary={secondary} count={item.tagged_only ? undefined : formatMetric(item.listens, metric)} />
}

function Hero({ dimension, item, text, note, credits, excludeArtistKey }: { dimension: Dimension; item: Item; text: string; note?: string; credits: Credits; excludeArtistKey?: string }) {
  const { href, others } = linksFor(dimension, item, credits, excludeArtistKey)
  const actions = useRankingActions(dimension, item, text, credits)
  const metric = useMetric()
  const secondary = others.length ? <>{note && `${note} · `}{others.map((a, i) => <span key={i}>{i > 0 && ', '}<ArtistLink artist={a} className="row-inline-link" /></span>)}</> : note
  return <li {...actions.rowProps} className={`entity-hero${href ? ' row--link' : ''}`}>
    {dimension !== 'genres' && <EntityImage src={item.image_url} label={text} size="hero" decorative />}
    <span className="entity-text">
      <span className="entity-hero-name" title={text}>{href ? <a className="row-link" href={href}>{text}</a> : text}</span>
      {secondary && <small className="entity-secondary">{secondary}</small>}
      {!item.tagged_only && <span className="entity-hero-count">{formatMetric(item.listens, metric)}{metric === 'listens' && <> <small>{dimension === 'genres' ? 'genre tags' : 'listens'}</small></>}</span>}
    </span>
    {actions.children}
  </li>
}

// On Repeat. Listens only (no percentages). #1 is a hero card, 2..N are compact EntityRows.
// Genre counts are tag appearances: one per distinct genre per listen (a Rock+Jazz listen adds 1 to each).
// Genres have no artwork at all: no image and no initials tile, just the text.
export function RankingList({ data, excludeArtistKey }: { data: Omit<components['schemas']['RankingResponse'], 'items'> & { items: Item[] }; excludeArtistKey?: string }) {
  const credits = useArtistCredits(data.dimension === 'tracks' ? 'tracks' : 'albums', data.items.map(item => item.key), data.dimension === 'albums' || data.dimension === 'tracks')
  if (!data.items.length) return <EmptyState />
  const name = (item: Item) => item.label || `Missing ${data.dimension === 'tracks' ? 'title' : 'metadata'}`
  const note = (item: Item) => item.tagged_only ? 'Tagged, no plays' : item.metadata_state === 'missing' ? 'Missing metadata' : undefined
  const [first, ...rest] = data.items
  return <EntityList label={`Top ${data.dimension}`} className="ranking-entities" itemList={data.dimension === 'tracks' || data.dimension === 'albums' || data.dimension === 'artists'}>
    <Hero dimension={data.dimension} item={first} text={name(first)} note={note(first)} credits={credits} excludeArtistKey={excludeArtistKey} />
    {rest.map((item, index) => <RankRow key={item.key} dimension={data.dimension} item={item} rank={index + 2} text={name(item)} note={note(item)} credits={credits} excludeArtistKey={excludeArtistKey} />)}
  </EntityList>
}
