import { useCallback, useState } from 'react'
import { searchLibrary, SearchRequestError, type SearchItem } from '../../api/search'
import { artistHref, genreHref, isGenreKey } from '../../app/navigation'
import { EntityList } from '../../components/ui/EntityList'
import { EntityRow } from '../../components/ui/EntityRow'
import { FloatingNav } from '../../components/ui/FloatingNav'
import { SearchField } from '../../components/ui/SearchField'
import { useDebounced, useLoad } from '../merge/useLoad'

const DEBOUNCE_MS = 300
const MIN_CHARS = 2
const TYPE_LABEL: Record<SearchItem['type'], string> = { track: 'Track', album: 'Album', artist: 'Artist', genre: 'Genre' }

function secondaryLine(item: SearchItem) {
  const parts = [TYPE_LABEL[item.type]]
  if ((item.type === 'track' || item.type === 'album') && item.artists.length > 0) parts.push(item.artists.join(', '))
  if (item.matched_alias) parts.push(`also matched as ${item.matched_alias}`)
  return parts.join(' · ')
}

function labelContent(item: SearchItem) {
  if (item.type === 'artist') return <a className="artist-link" href={artistHref(item.key)}>{item.label}</a>
  if (item.type === 'genre' && isGenreKey(item.key)) return <a className="artist-link" href={genreHref(item.key)}>{item.label}</a>
  return undefined
}

function Results({ items }: { items: SearchItem[] }) {
  return <EntityList label="Search results" empty="No matches.">
    {items.map(item => <EntityRow key={`${item.type}:${item.key}`} label={item.label} labelContent={labelContent(item)} secondary={secondaryLine(item)} showImage={false} />)}
  </EntityList>
}

export function SearchPage() {
  const [text, setText] = useState('')
  const [nonce, setNonce] = useState(0)
  const query = useDebounced(text.trim(), DEBOUNCE_MS)
  const typed = text.trim()
  const ready = query.length >= MIN_CHARS && typed.length >= MIN_CHARS
  const load = useCallback((signal: AbortSignal) => searchLibrary(query, signal), [query])
  const state = useLoad(query.length >= MIN_CHARS ? load : null, nonce)
  const stale = query !== typed
  let body
  if (typed.length === 0) body = <p className="entity-empty">Search songs, albums, artists and genres.</p>
  else if (typed.length < MIN_CHARS) body = <p className="entity-empty">Type at least {MIN_CHARS} characters to search.</p>
  else if (!ready || !state || state.status === 'loading' || stale) body = <p role="status">Searching…</p>
  else if (state.status === 'error') {
    const unavailable = state.error instanceof SearchRequestError && state.error.unavailable
    body = <div role="alert" className="error"><p>{unavailable ? 'Search is not available right now.' : 'Search failed. Try again.'}</p><button type="button" onClick={() => setNonce(n => n + 1)}>Retry</button></div>
  } else body = <Results items={state.data.items} />
  return <main className="app search-page">
    <FloatingNav items={['home']} />
    <header><h1>Search</h1></header>
    <SearchField label="Search library" value={text} onValueChange={setText} autoFocus />
    {body}
  </main>
}
