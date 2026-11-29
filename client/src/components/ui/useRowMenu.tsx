import { useCallback, useEffect, useId, useRef, useState, type KeyboardEvent, type MouseEvent, type PointerEvent, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { MenuList, type ActionMenuItem } from './ActionMenu'

// Contract: contracts/entity-merge-songs-albums.md §11.2-11.3, §16.7 (amended: no visible opener).
export const LONG_PRESS_MS = 500
export const LONG_PRESS_SLOP_PX = 10
const CLICK_GUARD_MS = 400
const EDGE = 8

/** Viewport coordinates of the menu's top-left corner; `flipY` is where the menu's bottom goes if it does not fit below. */
export type RowMenuAnchor = { x: number; y: number; flipY: number }

type RowMenuProps = {
  label: string; items: ActionMenuItem[]; anchor: RowMenuAnchor; initialFocus?: 'first' | 'last'; onClose: (restoreFocus: boolean) => void
  /** Where the portal mounts: the row's modal ancestor (so a modal sheet's subtree contains the menu), else `document.body`. */
  host?: HTMLElement
}

/** Controlled, pointer/element-anchored variant of the action menu (portal, `position: fixed`), clamped to the viewport. */
export function RowActionMenu({ label, items, anchor, initialFocus, onClose, host }: RowMenuProps) {
  const id = useId()
  // Position once the node is attached (callback ref): measure, clamp to the viewport, flip above if it does not fit below.
  const place = useCallback((element: HTMLDivElement | null) => {
    if (!element) return
    const box = element.getBoundingClientRect()
    const left = Math.max(EDGE, Math.min(anchor.x, window.innerWidth - box.width - EDGE))
    const fitsBelow = anchor.y + box.height <= window.innerHeight - EDGE
    element.style.left = `${left}px`
    element.style.top = `${fitsBelow ? anchor.y : Math.max(EDGE, anchor.flipY - box.height)}px`
    element.style.visibility = 'visible'
  }, [anchor])
  // A fixed menu must not float away from its row: dismiss like native menus on scroll/resize.
  useEffect(() => {
    const dismiss = () => onClose(false)
    window.addEventListener('scroll', dismiss, { capture: true, passive: true })
    window.addEventListener('resize', dismiss)
    return () => { window.removeEventListener('scroll', dismiss, { capture: true }); window.removeEventListener('resize', dismiss) }
  }, [onClose])
  return createPortal(
    <MenuList id={id} label={label} items={items} onClose={onClose} initialFocus={initialFocus} listRef={place} tabRestoresFocus className="row-action-menu" style={{ visibility: 'hidden' }} />,
    host ?? document.body,
  )
}

export type RowMenuConfig = {
  /** Menu name, e.g. "Song actions". */
  label: string
  items: ActionMenuItem[]
}

type Open = { anchor: RowMenuAnchor; host: HTMLElement }
type Restore = { row: HTMLElement; focused: HTMLElement | null; container: HTMLElement | null }
type Press = { pointerId: number; x: number; y: number; row: HTMLElement }

const inside = (event: { currentTarget: Element; target: EventTarget }) => event.currentTarget.contains(event.target as Node)
const rowOf = (element: Element) => element.closest<HTMLElement>('[data-item-key]') ?? (element as HTMLElement)
const FOCUSABLE_CHILD = 'a[href], button:not([disabled]), input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])'
/** The row's primary focusable element: its first link, else the row itself when it was made focusable (no focusable child). */
export const primaryFocusable = (row: HTMLElement | null) => row?.querySelector<HTMLElement>('a[href]') ?? (row?.getAttribute('tabindex') === '0' ? row : null)
/** Focus target after close: what was focused at open, else the row's primary focusable, else the list container. */
function focusAfterClose(saved: Restore) {
  const candidates = [saved.focused, primaryFocusable(saved.row), saved.container]
  candidates.find((node): node is HTMLElement => !!node?.isConnected)?.focus()
}

/**
 * After a long press fired: swallow the trailing click (so a link under the finger does not navigate) and the
 * Android `contextmenu` duplicate, until shortly after the finger lifts.
 */
let disposeGuard: (() => void) | null = null
/** Removes a lingering guard (a new long press replaces it; tests reset between cases). */
export function disposeLongPressGuard() { disposeGuard?.(); disposeGuard = null }

function guardAfterLongPress() {
  disposeLongPressGuard()
  const swallow = (event: Event) => { event.preventDefault(); event.stopPropagation() }
  const swallowClick = (event: Event) => { swallow(event); removeClick() }
  const removeClick = () => document.removeEventListener('click', swallowClick, true)
  const removeContext = () => document.removeEventListener('contextmenu', swallow, true)
  let released = false
  const unlisten = () => { document.removeEventListener('pointerup', release, true); document.removeEventListener('pointercancel', release, true) }
  disposeGuard = () => { unlisten(); removeClick(); removeContext() }
  const release = () => {
    if (released) return
    released = true
    unlisten()
    window.setTimeout(() => { removeClick(); removeContext() }, CLICK_GUARD_MS)
  }
  document.addEventListener('click', swallowClick, true)
  document.addEventListener('contextmenu', swallow, true)
  document.addEventListener('pointerup', release, true)
  document.addEventListener('pointercancel', release, true)
  window.setTimeout(() => { release(); removeClick(); removeContext() }, 5000) // fail-safe
}

/**
 * Row-level contextual menu triggers: right-click, touch long-press and Shift+F10 / ContextMenu key, plus a named,
 * no visible button (Q8). Never touches clicks, links or scrolling:
 * the returned `rowProps` only add handlers/ARIA to the row element; `children` (the open menu) go inside it.
 * `config === null` disables everything.
 */
export function useRowMenu(config: RowMenuConfig | null): { rowProps: Record<string, unknown>; children: ReactNode } {
  const [open, setOpen] = useState<Open | null>(null)
  const press = useRef<(Press & { timer: number }) | null>(null)
  const cancelScroll = useRef<(() => void) | null>(null)
  const restore = useRef<Restore | null>(null)

  const show = useCallback((anchor: RowMenuAnchor, row: HTMLElement) => {
    const active = document.activeElement
    restore.current = { row, focused: active instanceof HTMLElement && row.contains(active) ? active : null, container: row.closest<HTMLElement>('[data-item-list]') }
    setOpen({ anchor, host: row.closest<HTMLElement>('[aria-modal="true"]') ?? document.body })
  }, [])
  const close = useCallback((restoreFocus: boolean) => {
    setOpen(null)
    if (restoreFocus && restore.current) focusAfterClose(restore.current)
  }, [])

  const stopPress = useCallback(() => {
    const current = press.current
    if (current) window.clearTimeout(current.timer)
    press.current = null
    cancelScroll.current?.()
    cancelScroll.current = null
  }, [])
  const endTouch = useCallback((row?: HTMLElement) => { stopPress(); delete (row ?? document.querySelector<HTMLElement>('[data-pressing]'))?.dataset.pressing }, [stopPress])
  useEffect(() => () => { stopPress() }, [stopPress])
  // A row without any focusable child (e.g. no link) becomes its own tab stop so Shift+F10 / ContextMenu stay reachable.
  const rowElement = useRef<HTMLElement | null>(null)
  const enabled = config !== null
  useEffect(() => {
    const row = rowElement.current
    if (!row || !enabled) return
    if (row.querySelector(FOCUSABLE_CHILD)) row.removeAttribute('tabindex')
    else row.setAttribute('tabindex', '0')
  })

  const fire = useCallback(() => {
    const current = press.current
    if (!current) return
    stopPress()
    const box = current.row.getBoundingClientRect()
    guardAfterLongPress()
    show({ x: box.left, y: box.bottom + 4, flipY: box.top }, current.row)
  }, [show, stopPress])

  if (!config) return { rowProps: {}, children: null }

  const onContextMenu = (event: MouseEvent) => {
    if (!inside(event)) return
    if (event.shiftKey) return // the native menu stays reachable with Shift
    event.preventDefault()
    if (press.current) return fire() // Android: the native long-press contextmenu raced the timer
    show({ x: event.clientX, y: event.clientY, flipY: event.clientY }, rowOf(event.currentTarget))
  }
  const onPointerDown = (event: PointerEvent<HTMLElement>) => {
    if (!inside(event) || event.pointerType !== 'touch') return
    if (press.current) { endTouch(press.current.row); return } // a second pointer cancels
    if (!event.isPrimary) return
    const row = event.currentTarget
    row.dataset.pressing = ''
    const onScroll = () => endTouch(row)
    window.addEventListener('scroll', onScroll, { capture: true, passive: true })
    cancelScroll.current = () => window.removeEventListener('scroll', onScroll, { capture: true })
    press.current = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, row, timer: window.setTimeout(fire, LONG_PRESS_MS) }
  }
  const onPointerMove = (event: PointerEvent<HTMLElement>) => {
    const current = press.current
    if (!current || event.pointerId !== current.pointerId) return
    if (Math.hypot(event.clientX - current.x, event.clientY - current.y) > LONG_PRESS_SLOP_PX) endTouch(current.row)
  }
  const onPointerEnd = (event: PointerEvent<HTMLElement>) => {
    if (event.pointerType !== 'touch') return
    endTouch(event.currentTarget)
  }
  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (!inside(event)) return
    if (!(event.key === 'ContextMenu' || (event.key === 'F10' && event.shiftKey))) return
    event.preventDefault()
    const target = event.target as HTMLElement
    const box = target.getBoundingClientRect()
    show({ x: box.left, y: box.bottom + 4, flipY: box.top }, rowOf(event.currentTarget))
  }

  return {
    rowProps: { ref: rowElement, onContextMenu, onPointerDown, onPointerMove, onPointerUp: onPointerEnd, onPointerCancel: onPointerEnd, onKeyDown,
      'aria-haspopup': 'menu', 'aria-keyshortcuts': 'Shift+F10' },
    children: open && <RowActionMenu key={`${open.anchor.x}:${open.anchor.y}`} label={config.label} items={config.items} anchor={open.anchor} host={open.host} onClose={close} />,
  }
}
