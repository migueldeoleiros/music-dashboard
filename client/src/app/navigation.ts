/** Internal navigation keeps dashboard filter URLs in browser history. */
export function artistHref(key: string): string {
  return `/artists/${encodeURIComponent(key)}`
}

export function genreHref(key: string): string {
  return `/genres/${encodeURIComponent(key)}`
}

const GENRE_KEY = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
/** Only a genre MBID is a stable link target; other keys (fallbacks, the synthetic Other) are never linked. */
export const isGenreKey = (key: string | null | undefined): key is string => !!key && GENRE_KEY.test(key)

export function navigate(href: string): void {
  window.history.pushState(null, '', href)
  window.dispatchEvent(new PopStateEvent('popstate'))
}

/** Replace the current entry (no new history item) and let the router pick the change up. */
export function replaceRoute(href: string): void {
  window.history.replaceState(null, '', href)
  window.dispatchEvent(new PopStateEvent('popstate'))
}
