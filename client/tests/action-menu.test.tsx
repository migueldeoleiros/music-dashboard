import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { ActionMenu } from '../src/components/ui/ActionMenu'
import { ytMusicSearchUrl } from '../src/components/ui/ytMusic'

afterEach(cleanup)
const onMerge = vi.fn()
function show() {
  render(<><button type="button">before</button><ActionMenu label="Artist actions" items={[
    { kind: 'button', label: 'Merge', onSelect: onMerge },
    { kind: 'link', label: 'Search', hint: 'Search on YouTube Music', href: ytMusicSearchUrl('Daft Punk') },
  ]} /></>)
  return screen.getByRole('button', { name: 'Artist actions' })
}

it('is a labelled menu button with both items and a safe public YouTube Music link', () => {
  const trigger = show()
  expect(trigger.getAttribute('aria-haspopup')).toBe('menu')
  expect(trigger.getAttribute('aria-expanded')).toBe('false')
  fireEvent.click(trigger)
  expect(trigger.getAttribute('aria-expanded')).toBe('true')
  const items = screen.getAllByRole('menuitem')
  expect(items.map(item => item.textContent)).toEqual(['Merge', 'Search'])
  const link = items[1] as HTMLAnchorElement
  expect(link.getAttribute('href')).toBe('https://music.youtube.com/search?q=Daft%20Punk')
  expect(link.target).toBe('_blank')
  expect(link.rel.split(' ').sort()).toEqual(['noopener', 'noreferrer'])
})

it('moves focus with arrows, Home/End and wraps; focuses the first item on open', () => {
  const trigger = show()
  trigger.focus()
  fireEvent.keyDown(trigger, { key: 'ArrowDown' })
  const [merge, search] = screen.getAllByRole('menuitem')
  expect(document.activeElement).toBe(merge)
  fireEvent.keyDown(merge, { key: 'ArrowDown' })
  expect(document.activeElement).toBe(search)
  fireEvent.keyDown(search, { key: 'ArrowDown' })
  expect(document.activeElement).toBe(merge)
  fireEvent.keyDown(merge, { key: 'ArrowUp' })
  expect(document.activeElement).toBe(search)
  fireEvent.keyDown(search, { key: 'Home' })
  expect(document.activeElement).toBe(merge)
  fireEvent.keyDown(merge, { key: 'End' })
  expect(document.activeElement).toBe(search)
})

it('ArrowUp opens on the last item; Escape closes and returns focus to the trigger', () => {
  const trigger = show()
  trigger.focus()
  fireEvent.keyDown(trigger, { key: 'ArrowUp' })
  expect(document.activeElement).toBe(screen.getAllByRole('menuitem')[1])
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(screen.queryByRole('menu')).toBeNull()
  expect(document.activeElement).toBe(trigger)
})

it('Tab and outside press close the menu; selecting an item closes it, focuses the trigger first, then runs', async () => {
  const trigger = show()
  fireEvent.click(trigger)
  fireEvent.keyDown(screen.getAllByRole('menuitem')[0], { key: 'Tab' })
  await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
  fireEvent.click(trigger)
  fireEvent.pointerDown(screen.getByRole('button', { name: 'before' }))
  expect(screen.queryByRole('menu')).toBeNull()
  fireEvent.click(trigger)
  onMerge.mockImplementation(() => expect(document.activeElement).toBe(trigger))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Merge' }))
  expect(onMerge).toHaveBeenCalledOnce()
  expect(screen.queryByRole('menu')).toBeNull()
})

it('Space activates a focused link item', () => {
  const trigger = show()
  fireEvent.click(trigger)
  const link = screen.getByRole('menuitem', { name: 'Search on YouTube Music' })
  link.addEventListener('click', event => event.preventDefault())
  const spy = vi.spyOn(link, 'click')
  link.focus()
  fireEvent.keyDown(link, { key: ' ' })
  expect(spy).toHaveBeenCalled()
})

it('renders the more_vert icon (no text dots) and every item through the one shared item style', () => {
  const trigger = show()
  expect(trigger.textContent).toBe('')
  expect(trigger.querySelector('svg.icon path')).toBeTruthy()
  fireEvent.click(trigger)
  const items = screen.getAllByRole('menuitem')
  expect(items.map(item => item.tagName)).toEqual(['BUTTON', 'A'])
  for (const item of items) expect(item.className).toBe('action-menu-item')
  // Short visible label, full accessible name/tooltip.
  expect(items[1].getAttribute('aria-label')).toBe('Search on YouTube Music')
})
