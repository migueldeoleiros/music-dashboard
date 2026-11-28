import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useEffect, useState } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { unlockEditor } from '../src/api/editor'
import { AuthRequiredError, UnlockBusy, UnlockCancelled } from '../src/api/errors'
import { useEditorAuth } from '../src/features/editor-auth/EditorAuth'
import { EditorAuthProvider } from '../src/features/editor-auth/EditorAuth'
import { installDialogStub } from './dialog'

vi.mock('../src/api/editor', async importActual => ({ ...await importActual<typeof import('../src/api/editor')>(), unlockEditor: vi.fn() }))

let results: string[]
const handle: { current: ReturnType<typeof useEditorAuth> | null } = { current: null }
const api = () => handle.current!
function Probe() {
  const auth = useEditorAuth()
  useEffect(() => { handle.current = auth })
  return <button type="button">opener</button>
}
function Host() {
  const [shown, setShown] = useState(true)
  return <EditorAuthProvider>{shown && <Probe />}<button type="button" onClick={() => setShown(false)}>hide</button></EditorAuthProvider>
}
const record = (label: string) => (value: unknown) => { results.push(`${label}:${typeof value === 'string' ? value : value instanceof Error ? value.constructor.name : 'ok'}`) }
const enter = () => {
  fireEvent.change(screen.getByLabelText('Passphrase'), { target: { value: 'correct horse battery' } })
  fireEvent.click(screen.getByRole('button', { name: 'Unlock and continue' }))
}

beforeEach(() => {
  installDialogStub()
  results = []
  vi.mocked(unlockEditor).mockReset().mockResolvedValue(undefined)
})
afterEach(cleanup)

it('requestUnlock resolves unlocked and does not run anything itself', async () => {
  render(<Host />)
  const action = vi.fn()
  let promise!: Promise<string>
  act(() => { promise = api().requestUnlock() })
  expect(screen.getByRole('dialog', { name: 'Editor passphrase' })).toBeTruthy()
  expect(screen.getByText('Enter the editor passphrase to continue.')).toBeTruthy()
  enter()
  await expect(promise).resolves.toBe('unlocked')
  expect(action).not.toHaveBeenCalled()
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
})

it('requestUnlock resolves cancelled on Cancel and on native Escape', async () => {
  render(<Host />)
  let promise!: Promise<string>
  act(() => { promise = api().requestUnlock() })
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  await expect(promise).resolves.toBe('cancelled')
  act(() => { promise = api().requestUnlock() })
  act(() => { (screen.getByRole('dialog') as HTMLDialogElement).dispatchEvent(new Event('cancel')) })
  await expect(promise).resolves.toBe('cancelled')
  expect(unlockEditor).not.toHaveBeenCalled()
})

it('withEditorAuth replays exactly once after unlock; replay auth_required is final', async () => {
  render(<Host />)
  const action = vi.fn().mockRejectedValue(new AuthRequiredError())
  const run = api().withEditorAuth(action).catch(record('run'))
  await screen.findByRole('dialog', { name: 'Editor passphrase' })
  expect(action).toHaveBeenCalledTimes(1)
  enter()
  await run
  expect(action).toHaveBeenCalledTimes(2)
  expect(results).toEqual(['run:AuthRequiredError'])
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
})

it('withEditorAuth does not prompt for other errors and cancel discards the intent', async () => {
  render(<Host />)
  const boom = vi.fn().mockRejectedValue(new Error('boom'))
  await expect(api().withEditorAuth(boom)).rejects.toThrow('boom')
  expect(screen.queryByRole('dialog')).toBeNull()
  const action = vi.fn().mockRejectedValue(new AuthRequiredError())
  const run = api().withEditorAuth(action).catch(record('run'))
  await screen.findByRole('dialog')
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  await run
  expect(results).toEqual(['run:UnlockCancelled'])
  expect(action).toHaveBeenCalledTimes(1)
  expect(new UnlockCancelled()).toBeInstanceOf(Error)
})

it('rejects a second intent with UnlockBusy while the prompt is open', async () => {
  render(<Host />)
  act(() => { void api().requestUnlock() })
  await expect(api().requestUnlock()).rejects.toBeInstanceOf(UnlockBusy)
  await expect(api().withEditorAuth(() => Promise.reject(new AuthRequiredError()))).rejects.toBeInstanceOf(UnlockBusy)
})

it('a login finishing after cancel dispatches nothing', async () => {
  render(<Host />)
  let finish!: () => void
  vi.mocked(unlockEditor).mockImplementation(() => new Promise<void>(resolve => { finish = resolve }))
  const action = vi.fn().mockRejectedValue(new AuthRequiredError())
  const run = api().withEditorAuth(action).catch(record('run'))
  await screen.findByRole('dialog')
  enter()
  await waitFor(() => expect(unlockEditor).toHaveBeenCalledOnce())
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  await run
  await act(async () => { finish(); await Promise.resolve() })
  expect(action).toHaveBeenCalledTimes(1)
  expect(results).toEqual(['run:UnlockCancelled'])
})

it('unmounting the requester discards its intent', async () => {
  render(<Host />)
  const action = vi.fn().mockRejectedValue(new AuthRequiredError())
  const run = api().withEditorAuth(action).catch(record('run'))
  await screen.findByRole('dialog')
  fireEvent.click(screen.getByRole('button', { name: 'hide' }))
  await run
  expect(results).toEqual(['run:UnlockCancelled'])
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(action).toHaveBeenCalledTimes(1)
})

it('returns focus to the element focused when the prompt opened', async () => {
  render(<Host />)
  const opener = screen.getByRole('button', { name: 'opener' })
  opener.focus()
  let promise!: Promise<string>
  act(() => { promise = api().requestUnlock() })
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  await promise
  await waitFor(() => expect(document.activeElement).toBe(opener))
})

it('an action rejected after its requester unmounted opens no orphan prompt', async () => {
  render(<Host />)
  let reject!: (error: Error) => void
  const run = api().withEditorAuth(() => new Promise((_, fail) => { reject = fail })).catch(record('run'))
  fireEvent.click(screen.getByRole('button', { name: 'hide' }))
  reject(new AuthRequiredError())
  await run
  expect(results).toEqual(['run:UnlockCancelled'])
  expect(screen.queryByRole('dialog')).toBeNull()
})

it('backdrop click cancels the prompt', async () => {
  render(<Host />)
  let promise!: Promise<string>
  act(() => { promise = api().requestUnlock() })
  fireEvent.click(screen.getByRole('dialog'))
  await expect(promise).resolves.toBe('cancelled')
})
