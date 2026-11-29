import { QueryClient } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { components } from '../src/api/schema'
import { unlockEditor } from '../src/api/editor'
import { useDataEpoch } from '../src/app/dataEpoch'
import { RankingList } from '../src/features/dashboard/RankingList'
import { installDialogStub } from './dialog'
import { respond, SOURCE } from './support/merge-fixtures'
import { AppProviders } from './support/providers'

vi.mock('../src/api/editor', async importActual => ({ ...await importActual<typeof import('../src/api/editor')>(), unlockEditor: vi.fn() }))

type Ranking = components['schemas']['RankingResponse']
const item = (key: string, label: string) => ({ key, label, listens: 5, mbid: null, image_url: null, metadata_state: 'resolved' as const })
const data = { dimension: 'artists', items: [item(SOURCE.key, 'Daft Punk'), item('name:justice', 'Justice'), item('unknown:xyz', 'Mystery')] } as unknown as Ranking
let client: QueryClient
let urls: string[]

function Epoch() { return <output data-testid="epoch">{useDataEpoch()}</output> }
beforeEach(() => {
  installDialogStub()
  urls = []
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  vi.mocked(unlockEditor).mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    urls.push(`${init?.method ?? 'GET'} ${input}`)
    if (init?.method === 'POST') return respond('commit_created')
    if (input.includes('/api/merges/artists/candidates')) return respond('candidates')
    if (input.includes('/api/merges/artists/preview')) return respond('preview')
    return new Response('{}', { status: 500 })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const rows = () => screen.getAllByRole('listitem')
const show = () => render(<AppProviders client={client}><Epoch /><RankingList data={data} /></AppProviders>)

it('artist rows have no opener button; right-click opens the Artist actions menu with Merge then Search (artist URL)', () => {
  show()
  expect(document.querySelector('.entity-list button')).toBeNull()
  const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 20, clientY: 20 })
  act(() => { rows()[1].querySelector('a')!.dispatchEvent(event) })
  expect(event.defaultPrevented).toBe(true)
  expect(screen.getByRole('menu', { name: 'Artist actions' })).toBeTruthy()
  const search = screen.getByRole('menuitem', { name: 'Search on YouTube Music' }) as HTMLAnchorElement
  expect(search.href).toBe('https://music.youtube.com/search?q=Justice')
  expect(screen.getByRole('menuitem', { name: 'Merge' }).getAttribute('aria-disabled')).toBeNull()
})

it('Shift+F10 on the row link opens the menu; Escape restores focus to that link; modifier clicks never open it', () => {
  show()
  const link = rows()[1].querySelector('a')!
  for (const init of [{}, { ctrlKey: true }, { button: 1 }]) {
    const click = new MouseEvent('click', { bubbles: true, cancelable: true, ...init })
    act(() => { link.dispatchEvent(click) })
    expect(screen.queryByRole('menu')).toBeNull()
  }
  link.focus()
  fireEvent.keyDown(link, { key: 'F10', shiftKey: true })
  expect(screen.getByRole('menu', { name: 'Artist actions' })).toBeTruthy()
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(screen.queryByRole('menu')).toBeNull()
  expect(document.activeElement).toBe(link)
})

it('a row without a reliable artist key shows Merge unavailable with a reason and never opens the dialog', () => {
  show()
  fireEvent.contextMenu(rows()[2])
  const merge = screen.getByRole('menuitem', { name: 'Merge' })
  expect(merge.getAttribute('aria-disabled')).toBe('true')
  expect(within(screen.getByRole('menu')).getByText('This artist has no key that can be merged.')).toBeTruthy()
  fireEvent.click(merge)
  expect(document.querySelector('dialog[open]')).toBeNull()
})

it('Merge opens the artist dialog for that row, re-previews, commits once and bumps the data epoch', async () => {
  show()
  const before = Number(screen.getByTestId('epoch').textContent)
  fireEvent.contextMenu(rows()[1])
  fireEvent.click(screen.getByRole('menuitem', { name: 'Merge' }))
  const dialog = screen.getByRole('dialog', { name: 'Merge artist' })
  fireEvent.change(within(dialog).getByLabelText('Search artists'), { target: { value: 'daft' } })
  fireEvent.click(await within(dialog).findByRole('button', { name: 'Daft Punk' }))
  expect(urls.some(url => url.includes('source_key=name%3Ajustice') || url.includes('source_key=name:justice'))).toBe(true)
  fireEvent.click(await within(dialog).findByRole('button', { name: 'Merge' }))
  await waitFor(() => expect(Number(screen.getByTestId('epoch').textContent)).toBe(before + 1))
  expect(urls.filter(url => url.startsWith('POST'))).toHaveLength(1)
  await waitFor(() => expect(document.querySelector('.merge-toast')?.textContent).toMatch(/^Merged ‘Justice’/))
})

it('a row without any focusable child becomes its own tab stop and opens the menu with Shift+F10; rows with a link do not', () => {
  show()
  const [withLink, , noLink] = rows()
  expect(withLink.hasAttribute('tabindex')).toBe(false)
  expect(noLink.getAttribute('tabindex')).toBe('0')
  expect(noLink.querySelector('button')).toBeNull()
  noLink.focus()
  expect(document.activeElement).toBe(noLink)
  fireEvent.keyDown(noLink, { key: 'F10', shiftKey: true })
  expect(screen.getByRole('menu', { name: 'Artist actions' })).toBeTruthy()
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(screen.queryByRole('menu')).toBeNull()
  expect(document.activeElement).toBe(noLink)
})

it('Tab from the row menu closes it and keeps focus on the row link (never drops to the body)', () => {
  show()
  const link = rows()[1].querySelector('a')!
  link.focus()
  fireEvent.keyDown(link, { key: 'F10', shiftKey: true })
  fireEvent.keyDown(document.activeElement!, { key: 'Tab' })
  expect(screen.queryByRole('menu')).toBeNull()
  expect(document.activeElement).toBe(link)
})
