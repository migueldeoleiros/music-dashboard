import { useCallback, useEffect, useRef, useState } from 'react'
import { bumpDataEpoch, useDataEpoch } from '../../app/dataEpoch'
import { fetchHistoryJson, HistoryApiError, pageUrl, type FeedPage } from '../../api/history'

type State<T> = { url: string; pages: FeedPage<T>[]; loading: boolean; error: Error | null; restarted: boolean }

/**
 * Append only within a generation. A stale cursor replaces the entire feed, never mixes pages.
 * Also resets (aborting in-flight work) when the shared data epoch changes; a restart bumps the epoch itself
 * so sibling feeds and the artist summary refetch.
 */
export function usePagedFeed<T>(url: string) {
  const [state, setState] = useState<State<T>>({ url, pages: [], loading: true, error: null, restarted: false })
  const current = useRef(state)
  const request = useRef<AbortController | null>(null)
  const epoch = useDataEpoch()
  const seenEpoch = useRef(epoch)
  const ownBump = useRef(-1)
  const run = useCallback(async (reset: boolean) => {
    // A cursor is only valid for the exact URL (metric, limit, filters) that issued it: a continuation from a
    // stale closure (held pages belong to another URL) must not replay it. The URL-change effect reloads page 1.
    if (!reset && current.current.url !== url) return
    if (!reset && request.current) return
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    const before = current.current
    const last = before.pages.at(-1)
    const cursor = reset ? null : last?.next_cursor ?? null
    let restart = false
    let recovered409 = false
    const update = (next: State<T>) => {
      if (controller.signal.aborted) return
      current.current = next
      setState(next)
    }
    update({ ...before, url, pages: reset ? [] : before.pages, loading: true, error: null })
    try {
      let page: FeedPage<T>
      try {
        page = await fetchHistoryJson<FeedPage<T>>(pageUrl(url, cursor), controller.signal)
        restart = !!cursor && page.generation !== before.pages[0]?.generation
      } catch (error) {
        if (!(cursor && error instanceof HistoryApiError && error.status === 409)) throw error
        restart = true
        recovered409 = true
        // Tell siblings and the artist summary right away: the canonical key may have moved.
        if (!controller.signal.aborted) ownBump.current = bumpDataEpoch()
        page = await fetchHistoryJson<FeedPage<T>>(url, controller.signal)
      }
      if (restart) {
        // A changed generation returned with a 200 also requires a fresh first page.
        if (page.generation !== before.pages[0]?.generation && cursor && !recovered409) {
          page = await fetchHistoryJson<FeedPage<T>>(url, controller.signal)
        }
        if (!recovered409 && !controller.signal.aborted) ownBump.current = bumpDataEpoch()
        update({ url, pages: [page], loading: false, error: null, restarted: true })
      } else update({ url, pages: reset ? [page] : [...before.pages, page], loading: false, error: null, restarted: reset ? false : before.restarted })
    } catch (error) {
      // A failed restart must not keep the stale cursor for Retry.
      update({ ...current.current, pages: restart ? [] : current.current.pages, loading: false, error: error instanceof Error ? error : new Error('Could not load this view.') })
    } finally {
      if (request.current === controller) request.current = null
    }
  }, [url])
  useEffect(() => {
    current.current = { url, pages: [], loading: true, error: null, restarted: false }
    void run(true)
    return () => { request.current?.abort(); request.current = null }
  }, [run, url])
  useEffect(() => {
    if (seenEpoch.current === epoch) return
    seenEpoch.current = epoch
    if (ownBump.current === epoch) return
    current.current = { url, pages: [], loading: true, error: null, restarted: false }
    void run(true)
  }, [epoch, run, url])
  // Hide old data during the render before the URL-change effect.
  const visible = state.url === url ? state : { url, pages: [], loading: true, error: null, restarted: false }
  return { ...visible, hasMore: !!visible.pages.at(-1)?.next_cursor, loadMore: () => void run(false), retry: () => void run(current.current.pages.length === 0) }
}
