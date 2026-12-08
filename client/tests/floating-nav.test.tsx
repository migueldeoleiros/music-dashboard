import { render, screen, cleanup, within, fireEvent } from '@testing-library/react'
import { afterEach, beforeEach, expect, it } from 'vitest'
import { FloatingNav } from '../src/components/ui'
import { currentMetric } from '../src/app/metric'

beforeEach(() => localStorage.clear())
afterEach(cleanup)

it('renders one nav landmark with every link, on every page', () => {
  const { container } = render(<FloatingNav />)
  const navs = screen.getAllByRole('navigation')
  expect(navs).toHaveLength(1)
  expect(navs[0].getAttribute('aria-label')).toBe('Page navigation')
  const links = within(navs[0]).getAllByRole('link')
  expect(links.map(l => l.getAttribute('href'))).toEqual(['/', '/history', '/search'])
  expect(container.querySelectorAll('.floating-nav')).toHaveLength(1)
  links.forEach(l => expect(l.classList.contains('icon-button--bare')).toBe(true))
})

it('switches between listens and minutes from the nav', () => {
  render(<FloatingNav />)
  const toMinutes = screen.getByRole('button', { name: 'Counting listens. Switch to minutes' })
  expect(toMinutes.querySelector('[data-active="true"]')).toBeTruthy()
  fireEvent.click(toMinutes)
  expect(currentMetric()).toBe('minutes')
  fireEvent.click(screen.getByRole('button', { name: 'Counting minutes. Switch to listens' }))
  expect(currentMetric()).toBe('listens')
})
