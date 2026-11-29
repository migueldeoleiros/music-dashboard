import { QueryClient } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { components } from '../src/api/schema'
import { unlockEditor } from '../src/api/editor'
import { useDataEpoch } from '../src/app/dataEpoch'
import { RankingList } from '../src/features/dashboard/RankingList'
import { installDialogStub } from './dialog'
import { itemFixture, itemRespond } from './support/merge-fixtures'
import { AppProviders } from './support/providers'

vi.mock('../src/api/editor', async importActual => ({ ...await importActual<typeof import('../src/api/editor')>(), unlockEditor: vi.fn() }))

type Ranking = components['schemas']['RankingResponse']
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
    if (input.includes('/artist-credits')) return new Response(JSON.stringify({ credits: {} }), { status: 200 })
    if (init?.method === 'POST') return itemRespond('songs_commit_created')
    if (input.includes('/candidates')) return itemRespond('songs_candidates')
    return itemRespond('songs_preview')
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const tracks = () => itemFixture<Ranking>('action_tracks_ranking').body
const open = (row: HTMLElement) => fireEvent.contextMenu(row)

it('track rows get a Song menu; each unavailable code shows its server reason verbatim', () => {
  const data = tracks()
  render(<AppProviders client={client}><RankingList data={data} /></AppProviders>)
  const rows = screen.getAllByRole('listitem')
  expect(rows).toHaveLength(data.items.length)
  data.items.forEach((item, index) => {
    open(rows[index])
    expect(screen.getByRole('menu', { name: 'Song actions' })).toBeTruthy()
    const merge = screen.getByRole('menuitem', { name: 'Merge' })
    if (item.action?.merge_source_key) expect(merge.getAttribute('aria-disabled')).toBeNull()
    else expect(within(screen.getByRole('menu')).getByText(item.action!.unavailable_reason!)).toBeTruthy()
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  })
  cleanup()
  const artists = { ...data, dimension: 'artists', items: data.items.map(item => ({ ...item, action: null })) } as Ranking
  render(<AppProviders client={client}><RankingList data={artists} /></AppProviders>)
  open(screen.getAllByRole('listitem')[0])
  expect(screen.getByRole('menu', { name: 'Artist actions' })).toBeTruthy()
})

it('album rows get an Album menu', () => {
  const albums = itemFixture<Ranking>('action_albums_ranking').body
  render(<AppProviders client={client}><RankingList data={albums} /></AppProviders>)
  open(screen.getAllByRole('listitem')[0])
  expect(screen.getByRole('menu', { name: 'Album actions' })).toBeTruthy()
})

it('success: bumps the data epoch, invalidates queries (not refresh), announces, closes menu and dialog, restores focus', async () => {
  const data = tracks()
  const target = data.items.find(item => item.key === '0b4bf6ef-3d6c-4b8a-9d01-5a8a3b1d6f10')!
  const source = { ...data.items[0], key: '7c1f9d52-8e0a-4a1e-b3c5-2d9e4f6a7b21', label: 'One More Time (Radio Edit)', action: { ...data.items[0].action!, merge_source_key: '7c1f9d52-8e0a-4a1e-b3c5-2d9e4f6a7b21' } }
  data.items = [target, source]
  client.setQueryData(['x'], 1); client.setQueryData(['refresh'], 1)
  render(<AppProviders client={client}><Epoch /><RankingList data={data} /></AppProviders>)
  const before = Number(screen.getByTestId('epoch').textContent)
  open(screen.getAllByRole('listitem')[1])
  fireEvent.click(screen.getByRole('menuitem', { name: 'Merge' }))
  expect(screen.getByRole('dialog', { name: 'Merge song' })).toBeTruthy()
  fireEvent.change(screen.getByLabelText('Search songs'), { target: { value: 'one more' } })
  const dialog = screen.getByRole('dialog', { name: 'Merge song' })
  fireEvent.click(within(await within(dialog).findByRole('list')).getAllByRole('button')[0])
  fireEvent.click(await within(dialog).findByRole('button', { name: 'Merge' }))
  await waitFor(() => expect(Number(screen.getByTestId('epoch').textContent)).toBe(before + 1))
  expect(client.getQueryState(['x'])?.isInvalidated).toBe(true)
  expect(client.getQueryState(['refresh'])?.isInvalidated).toBe(false)
  await waitFor(() => expect(document.querySelector('.merge-toast')?.textContent).toMatch(/Merged ‘One More Time \(Radio Edit\)’ into ‘.+’\./))
  expect(screen.queryByRole('menu')).toBeNull()
  expect(document.querySelector('dialog[open]')).toBeNull()
  // source row is still listed in this static test, so after the give-up delay focus goes to the target row's
  // primary focusable; these ranking rows have no link, so the row itself (its own tab stop) takes it
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 2700)) })
  expect(document.activeElement?.getAttribute('data-item-key')).toBe(target.key)
}, 10000)
