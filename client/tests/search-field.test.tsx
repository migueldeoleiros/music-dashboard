import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { SearchField } from '../src/components/ui/SearchField'

afterEach(cleanup)

it('is a labelled search input with a decorative leading icon and a default placeholder', () => {
  const onValueChange = vi.fn()
  const { container } = render(<SearchField label="Search artists" value="" onValueChange={onValueChange} maxLength={100} />)
  const input = screen.getByRole('searchbox', { name: 'Search artists' }) as HTMLInputElement
  expect(input.placeholder).toBe('Search artists')
  expect(input.maxLength).toBe(100)
  const icon = container.querySelector('svg.icon')!
  expect(icon.getAttribute('aria-hidden')).toBe('true')
  expect(icon.nextElementSibling).toBe(input)
  fireEvent.change(input, { target: { value: 'daft' } })
  expect(onValueChange).toHaveBeenCalledWith('daft')
})
