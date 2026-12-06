import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { NOTICE_MS, NoticeProvider, useNotify } from '../src/components/ui/Notice'

function Trigger({ message }: { message: string }) {
  const notify = useNotify()
  return <button type="button" onClick={() => notify(message)}>{message}</button>
}

beforeEach(() => { vi.useFakeTimers() })
afterEach(() => { cleanup(); vi.useRealTimers() })

it('shows a floating status message and removes it after the timeout', () => {
  render(<NoticeProvider><Trigger message="Saved" /></NoticeProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Saved' }))
  expect(screen.getByRole('status').textContent).toBe('Saved')
  act(() => { vi.advanceTimersByTime(NOTICE_MS - 1) })
  expect(screen.queryByRole('status')).not.toBeNull()
  act(() => { vi.advanceTimersByTime(1) })
  expect(screen.queryByRole('status')).toBeNull()
})

it('a newer message replaces the current one and restarts the timeout', () => {
  render(<NoticeProvider><Trigger message="First" /><Trigger message="Second" /></NoticeProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'First' }))
  act(() => { vi.advanceTimersByTime(NOTICE_MS - 1) })
  fireEvent.click(screen.getByRole('button', { name: 'Second' }))
  expect(screen.getByRole('status').textContent).toBe('Second')
  act(() => { vi.advanceTimersByTime(NOTICE_MS - 1) })
  expect(screen.getByRole('status').textContent).toBe('Second')
  act(() => { vi.advanceTimersByTime(1) })
  expect(screen.queryByRole('status')).toBeNull()
})
