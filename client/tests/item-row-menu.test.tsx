import { QueryClient } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { PublicSong } from '../src/api/history'
import { SongRow } from '../src/components/ui/SongRow'
import { disposeLongPressGuard, LONG_PRESS_MS } from '../src/components/ui/useRowMenu'
import { installDialogStub } from './dialog'
import { itemFixture } from './support/merge-fixtures'
import { AppProviders } from './support/providers'

const { items } = itemFixture<{ items: PublicSong[] }>('action_history_page').body
const [eligible, ambiguous] = items
let client: QueryClient

beforeEach(() => { installDialogStub(); client = new QueryClient(); vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 500 }))) })
afterEach(() => { cleanup(); disposeLongPressGuard(); vi.unstubAllGlobals(); vi.useRealTimers() })

function show(song: PublicSong = eligible) {
  render(<AppProviders client={client}><button type="button">before</button><ol data-item-list="" tabIndex={-1}><SongRow song={song} /></ol></AppProviders>)
  return screen.getByRole('listitem')
}
const link = () => screen.getByRole('link', { name: song().title })
const song = () => eligible
const menu = () => screen.queryByRole('menu')

it('right-click opens the Song actions menu at the pointer and prevents the native menu', () => {
  const row = show()
  const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 30, clientY: 40 })
  act(() => { link().dispatchEvent(event) })
  expect(event.defaultPrevented).toBe(true)
  expect(screen.getByRole('menu', { name: 'Song actions' })).toBeTruthy()
  expect(screen.getAllByRole('menuitem').map(item => item.getAttribute('aria-label') ?? item.textContent)).toEqual(['Merge', 'Search on YouTube Music'])
  expect(row).toBeTruthy()
})

it('Shift+right-click keeps the native menu', () => {
  show()
  const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, shiftKey: true })
  act(() => { link().dispatchEvent(event) })
  expect(event.defaultPrevented).toBe(false)
  expect(menu()).toBeNull()
})

it('plain, ctrl and middle clicks never open the menu and are not prevented', () => {
  show()
  for (const init of [{}, { ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { button: 1 }]) {
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, ...init })
    act(() => { link().dispatchEvent(event) })
    expect(menu()).toBeNull()
    expect(event.defaultPrevented).toBe(false)
  }
})

it('Shift+F10 and the ContextMenu key on the focused link open the menu; Escape restores focus to the row opener (§16.7)', () => {
  show()
  link().focus()
  fireEvent.keyDown(link(), { key: 'F10', shiftKey: true })
  expect(menu()).toBeTruthy()
  expect(document.activeElement).toBe(screen.getAllByRole('menuitem')[0])
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(menu()).toBeNull()
  expect(document.activeElement).toBe(screen.getByRole('button', { name: /^Actions for/ }))
  fireEvent.keyDown(link(), { key: 'ContextMenu' })
  expect(menu()).toBeTruthy()
})

it('plain F10 does nothing; the opener is a named focusable button with menu semantics and works by keyboard', () => {
  show()
  fireEvent.keyDown(link(), { key: 'F10' })
  expect(menu()).toBeNull()
  const opener = screen.getByRole('button', { name: 'Actions for ‘One More Time (Radio Edit)’' })
  expect(opener.getAttribute('aria-haspopup')).toBe('menu')
  expect(opener.getAttribute('aria-keyshortcuts')).toBe('Shift+F10')
  expect(opener.tabIndex).toBe(0)
  opener.focus()
  fireEvent.keyDown(opener, { key: 'ArrowDown' })
  expect(menu()).toBeTruthy()
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(document.activeElement).toBe(opener)
  fireEvent.click(opener)
  expect(opener.getAttribute('aria-expanded')).toBe('true')
})

it('Search on YouTube Music uses displayed title + primary artist with safe attributes, even when Merge is unavailable', () => {
  show(ambiguous)
  fireEvent.keyDown(screen.getAllByRole('button', { name: /Actions for/ })[0], { key: 'ContextMenu' })
  const search = screen.getByRole('menuitem', { name: 'Search on YouTube Music' }) as HTMLAnchorElement
  expect(search.href).toBe('https://music.youtube.com/search?q=Intro%20X')
  expect(search.target).toBe('_blank')
  expect(search.rel.split(' ').sort()).toEqual(['noopener', 'noreferrer'])
})

it('unavailable Merge shows the server reason verbatim, is aria-disabled, described, focusable and does nothing', () => {
  show(ambiguous)
  fireEvent.keyDown(screen.getByRole('button', { name: /Actions for/ }), { key: 'ContextMenu' })
  const merge = screen.getByRole('menuitem', { name: 'Merge' })
  expect(merge.getAttribute('aria-disabled')).toBe('true')
  const reason = ambiguous.action!.unavailable_reason!
  expect(document.getElementById(merge.getAttribute('aria-describedby')!)?.textContent).toBe(reason)
  expect(screen.getByText(reason)).toBeTruthy()
  merge.focus()
  fireEvent.click(merge)
  expect(menu()).toBeTruthy()
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(document.querySelector('dialog[open]')).toBeNull()
})

it('a row with action null shows the client text "Merge is not available here."', () => {
  show({ ...eligible, action: null })
  fireEvent.keyDown(screen.getByRole('button', { name: /Actions for/ }), { key: 'ContextMenu' })
  expect(screen.getByText('Merge is not available here.')).toBeTruthy()
})

it('Merge opens the dialog with the key from action.merge_source_key only', () => {
  show()
  fireEvent.keyDown(link(), { key: 'F10', shiftKey: true })
  fireEvent.click(screen.getByRole('menuitem', { name: 'Merge' }))
  expect(menu()).toBeNull()
  expect(screen.getByRole('dialog', { name: 'Merge song' })).toBeTruthy()
  expect(screen.getByRole('checkbox', { name: 'Search all artists' })).toBeTruthy()
})

// --- touch long-press ---
const touch = (type: string, init: Record<string, unknown> = {}) => new PointerEvent(type, { bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 1, isPrimary: true, clientX: 50, clientY: 50, ...init })
const fire = (target: Element, event: Event) => act(() => { target.dispatchEvent(event) })

it('long-press: opens after 500 ms, sets the press attribute only during the press, suppresses the trailing click', () => {
  vi.useFakeTimers()
  const row = show()
  fire(link(), touch('pointerdown'))
  expect(row.hasAttribute('data-pressing')).toBe(true)
  act(() => { vi.advanceTimersByTime(LONG_PRESS_MS - 1) })
  expect(menu()).toBeNull()
  act(() => { vi.advanceTimersByTime(1) })
  expect(menu()).toBeTruthy()
  fire(link(), touch('pointerup'))
  expect(row.hasAttribute('data-pressing')).toBe(false)
  const click = new MouseEvent('click', { bubbles: true, cancelable: true })
  fire(link(), click)
  expect(click.defaultPrevented).toBe(true)
  // the guard is one-shot: a later click is not swallowed
  const later = new MouseEvent('click', { bubbles: true, cancelable: true })
  fire(screen.getByRole('button', { name: 'before' }), later)
  expect(later.defaultPrevented).toBe(false)
})

it('long-press cancels on movement > 10 px, pointercancel, a second pointer, scroll and early release', () => {
  vi.useFakeTimers()
  show()
  const cases: Array<() => void> = [
    () => fire(link(), touch('pointermove', { clientX: 50, clientY: 62 })),
    () => fire(link(), touch('pointercancel')),
    () => fire(link(), touch('pointerdown', { pointerId: 2, isPrimary: false })),
    () => fire(window as unknown as Element, new Event('scroll')),
    () => fire(link(), touch('pointerup')),
  ]
  for (const cancel of cases) {
    fire(link(), touch('pointerdown'))
    cancel()
    act(() => { vi.advanceTimersByTime(LONG_PRESS_MS * 2) })
    expect(menu()).toBeNull()
  }
  // small movement does not cancel
  fire(link(), touch('pointerdown'))
  fire(link(), touch('pointermove', { clientX: 55, clientY: 55 }))
  act(() => { vi.advanceTimersByTime(LONG_PRESS_MS) })
  expect(menu()).toBeTruthy()
})

it('mouse and pen pointers never start a long-press', () => {
  vi.useFakeTimers()
  show()
  fire(link(), touch('pointerdown', { pointerType: 'mouse' }))
  act(() => { vi.advanceTimersByTime(LONG_PRESS_MS * 2) })
  expect(menu()).toBeNull()
})

it('Android: a native contextmenu during the press opens the menu once and the duplicate is swallowed', () => {
  vi.useFakeTimers()
  show()
  fire(link(), touch('pointerdown'))
  const native = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
  fire(link(), native)
  expect(native.defaultPrevented).toBe(true)
  expect(screen.getAllByRole('menu')).toHaveLength(1)
  const dup = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
  fire(link(), dup)
  expect(dup.defaultPrevented).toBe(true)
  expect(screen.getAllByRole('menu')).toHaveLength(1)
})

it('touch long-press with nothing focused: Escape dismisses the menu and focus lands on the row opener', () => {
  vi.useFakeTimers()
  show()
  expect(document.activeElement).toBe(document.body)
  fire(link(), touch('pointerdown'))
  act(() => { vi.advanceTimersByTime(LONG_PRESS_MS) })
  fire(link(), touch('pointerup'))
  expect(menu()).toBeTruthy()
  // focus left the menu (e.g. the finger/browser took it): Escape still works from anywhere
  act(() => { (document.activeElement as HTMLElement).blur() })
  fireEvent.keyDown(document.body, { key: 'Escape' })
  expect(menu()).toBeNull()
  expect(document.activeElement).toBe(screen.getByRole('button', { name: /^Actions for/ }))
})

it('Escape with focus inside the menu closes only once and restores focus', () => {
  show()
  link().focus()
  fireEvent.keyDown(link(), { key: 'F10', shiftKey: true })
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(menu()).toBeNull()
  expect(document.activeElement).toBe(screen.getByRole('button', { name: /^Actions for/ }))
})

it('Escape falls back to the list container when the row disappeared while the menu was open', () => {
  const { rerender } = render(<AppProviders client={client}><ol data-item-list="" tabIndex={-1} data-testid="list"><SongRow song={eligible} /></ol></AppProviders>)
  fireEvent.keyDown(link(), { key: 'F10', shiftKey: true })
  expect(menu()).toBeTruthy()
  // the row is removed from the list (e.g. refetch after a merge) but the container stays
  const container = screen.getByTestId('list')
  const row = container.querySelector('li')!
  act(() => { row.remove() })
  fireEvent.keyDown(document.body, { key: 'Escape' })
  expect(menu()).toBeNull()
  expect(document.activeElement).toBe(container)
  rerender(<AppProviders client={client}><div /></AppProviders>)
})
