import { useCallback, useEffect, useState } from 'react'
import { searchLibrary, SearchRequestError, type SearchItem } from '../../api/search'
import { artistHref, genreHref, isGenreKey } from '../../app/navigation'
import { Panel } from '../../components/ui/Panel'
import { FloatingNav } from '../../components/ui/FloatingNav'
import { SongRow } from '../../components/ui/SongRow'
import { SearchField } from '../../components/ui/SearchField'
import { useDebounced, useLoad } from '../merge/useLoad'
import '../../styles/artist-history.css'

const DEBOUNCE_MS = 300
const MIN_CHARS = 2
const TYPE_LABEL: Record<SearchItem['type'], string> = { track: 'Track', album: 'Album', artist: 'Artist', genre: 'Genre' }

/** Same row as History (image, title | artist | album columns, YouTube Music button), one per result. */
function ResultRow({ item }: { item: SearchItem }) {
  const credits = item.type === 'artist' || item.type === 'genre' ? [] : item.artists
  const href = item.type === 'artist' ? artistHref(item.key) : item.type === 'genre' ? (isGenreKey(item.key) ? genreHref(item.key) : null) : undefined
  const album = item.type === 'album' ? null : item.album
  return <SongRow song={{ title: item.label, artists: credits, album, image_url: item.image_url }} href={href} typeLabel={`${TYPE_LABEL[item.type]}${item.matched_alias ? ` · also matched as ${item.matched_alias}` : ''}`} ytm={item.type !== 'genre'} actions={false} />
}

function Results({ items }: { items: SearchItem[] }) {
  if (items.length === 0) return <p className="entity-empty">No matches.</p>
  return <Panel title="Results"><ol className="entity-list" aria-label="Search results" data-item-list="" tabIndex={-1}>
    {items.map(item => <ResultRow key={`${item.type}:${item.key}`} item={item} />)}
  </ol></Panel>
}

const readQuery = () => new URLSearchParams(window.location.search).get('q') ?? ''

/** Put the settled query in the URL (?q=) as one history entry. No-op when it already matches or is a too-short fragment. */
function syncUrl(value: string) {
  const query = value.trim()
  if (query.length > 0 && query.length < MIN_CHARS) return
  const params = new URLSearchParams(window.location.search)
  if ((params.get('q') ?? '') === query) return
  if (query) params.set('q', query); else params.delete('q')
  const search = params.toString()
  window.history.pushState(null, '', `${window.location.pathname}${search ? `?${search}` : ''}`)
}

export function SearchPage() {
  const [text, setText] = useState(readQuery)
  const [nonce, setNonce] = useState(0)
  const query = useDebounced(text.trim(), DEBOUNCE_MS)
  const typed = text.trim()
  // The URL follows the debounced query, so history grows once the user stops typing; Enter commits at once.
  useEffect(() => { syncUrl(query) }, [query])
  useEffect(() => {
    const restore = () => setText(readQuery())
    window.addEventListener('popstate', restore)
    return () => window.removeEventListener('popstate', restore)
  }, [])
  const ready = query.length >= MIN_CHARS && typed.length >= MIN_CHARS
  const load = useCallback((signal: AbortSignal) => searchLibrary(query, signal), [query])
  const state = useLoad(query.length >= MIN_CHARS ? load : null, nonce)
  const stale = query !== typed
  let body
  if (typed.length === 0) body = null
  else if (typed.length < MIN_CHARS) body = <p className="entity-empty">Type at least {MIN_CHARS} characters to search.</p>
  else if (!ready || !state || state.status === 'loading' || stale) body = <p role="status">Searching…</p>
  else if (state.status === 'error') {
    const unavailable = state.error instanceof SearchRequestError && state.error.unavailable
    body = <div role="alert" className="error"><p>{unavailable ? 'Search is not available right now.' : 'Search failed. Try again.'}</p><button type="button" onClick={() => setNonce(n => n + 1)}>Retry</button></div>
  } else body = <Results items={state.data.items} />
  return <main className="app history-page search-page">
    <FloatingNav items={['home']} />
    <header><h1>Search</h1></header>
    <SearchField label="Search library" value={text} onValueChange={setText} onKeyDown={event => { if (event.key === 'Enter') syncUrl(text) }} autoFocus />
    {body}
  </main>
}
