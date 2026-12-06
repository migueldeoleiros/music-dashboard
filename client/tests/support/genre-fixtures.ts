import { vi } from 'vitest'
import type { GenreArtistsPage, GenreHeatmap, GenreSummary, GenreTracksPage } from '../../src/api/history'

export const GENRE_KEY = '11111111-2222-4333-8444-555555555555'
export const OTHER_GENRE_KEY = '99999999-2222-4333-8444-555555555555'

export const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })

export const summary = (patch: Partial<GenreSummary> = {}): GenreSummary => ({ key: GENRE_KEY, label: 'Shoegaze', total_listens: 12, ...patch })
export const artistsPage = (items: GenreArtistsPage['items'], next_cursor: string | null = null): GenreArtistsPage => ({ genre_key: GENRE_KEY, items, next_cursor, generation: 'g1' })
export const tracksPage = (items: GenreTracksPage['items'], next_cursor: string | null = null): GenreTracksPage => ({ genre_key: GENRE_KEY, items, next_cursor, generation: 'g1' })
export const artist = (key: string, label: string, listens: number, tagged_only = false) => ({ key, label, listens, tagged_only, image_url: null })
export const heatmap = (): GenreHeatmap => ({ genre_key: GENRE_KEY, year: 2026, years: [2026], timezone: 'UTC', week_starts_on: 'monday', cells: [{ day: '2026-01-02', listens: 3 }] }) as GenreHeatmap

type Routes = { recent?: (url: URL) => Response; summary?: () => Response; artists?: (url: URL) => Response; tracks?: (url: URL) => Response; heatmap?: () => Response }
/** fetch stub for genre pages: one handler per endpoint, sensible defaults. Records every URL. */
export function genreFetch(routes: Routes = {}, urls: URL[] = []) {
  return vi.fn(async (input: string) => {
    const url = new URL(input, 'http://localhost')
    urls.push(url)
    if (url.pathname === '/api/artist-credits') return json({ credits: {} })
    if (url.pathname.endsWith('/heatmap')) return (routes.heatmap ?? (() => json(heatmap())))()
    if (url.pathname.endsWith('/recent')) return (routes.recent ?? (() => json({ genre_key: GENRE_KEY, items: [], next_cursor: null, generation: 'g1' })))(url)
    if (url.pathname.endsWith('/rankings/artists')) return (routes.artists ?? (() => json(artistsPage([]))))(url)
    if (url.pathname.endsWith('/rankings/tracks')) return (routes.tracks ?? (() => json(tracksPage([]))))(url)
    return (routes.summary ?? (() => json(summary())))()
  })
}
