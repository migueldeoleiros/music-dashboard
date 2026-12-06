import type { components } from './schema'
import type { WithAction } from './itemMerge'

type Schemas = components['schemas']
// Canonical DTOs: contracts/artist-history.md and schemas/history.py.
// Keep separate from frozen aggregate response types (no freshness or listen IDs).
export type ArtistCredit = { key: string | null; label: string }
export type PublicSong = WithAction<{ title: string; artists: ArtistCredit[]; album: string | null; image_url: string | null }>
export type HistoryItem = PublicSong & { group: string }
export type FeedPage<T> = { items: T[]; next_cursor: string | null; generation: string }
export type HistoryData = FeedPage<HistoryItem> & { timezone: string }
export type ArtistSummary = Schemas['ArtistSummary']
export type ArtistRankedItem = Schemas['ArtistRankedItem']
export type ArtistRankingPage = Schemas['ArtistRankingPage']
export type ArtistHeatmap = Schemas['ArtistHeatmap']
export type GenreRef = Schemas['GenreRef']
export type GenreSummary = Schemas['GenreSummary']
export type GenreArtistItem = Schemas['GenreArtistItem']
export type GenreArtistsPage = Schemas['GenreArtistsPage']
export type GenreTracksPage = Schemas['GenreTracksPage']
export type GenreHeatmap = Schemas['GenreHeatmap']
export type GenreRecentPage = Schemas['GenreRecentPage']

export class HistoryApiError extends Error {
  constructor(public status: number) { super(status === 503 ? 'This view is currently unavailable.' : 'Could not load this view.') }
}

export async function fetchHistoryJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(url, { signal, cache: 'no-store', headers: { Accept: 'application/json' } })
  // Never render raw server error bodies on these public pages.
  if (!response.ok) throw new HistoryApiError(response.status)
  return await response.json() as T
}

export function artistApi(key: string): string { return `/api/artists/${encodeURIComponent(key)}` }
export function genreApi(key: string): string { return `/api/genres/${encodeURIComponent(key)}` }
export function pageUrl(url: string, cursor: string | null): string {
  if (!cursor) return url
  return `${url}${url.includes('?') ? '&' : '?'}${new URLSearchParams({ cursor })}`
}
