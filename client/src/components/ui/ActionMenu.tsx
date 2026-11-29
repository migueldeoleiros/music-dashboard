import { useEffect, useId, useRef, useState, type KeyboardEvent, type Ref } from 'react'
import { Icon } from './Icon'

export type ActionMenuItem =
  | { kind: 'button'; label: string; onSelect: () => void }
  /** `hint` is the longer accessible name/tooltip when the visible label is short. */
  | { kind: 'link'; label: string; href: string; hint?: string }

type MenuItemProps = { item: ActionMenuItem; itemRef: Ref<HTMLElement>; onActivate: () => void }

/** The only way a menu entry is rendered: every item shares the `.action-menu-item` style. */
function MenuItem({ item, itemRef, onActivate }: MenuItemProps) {
  if (item.kind === 'link') {
    return <a role="menuitem" tabIndex={-1} className="action-menu-item" href={item.href} target="_blank" rel="noopener noreferrer"
      aria-label={item.hint} title={item.hint} ref={itemRef as Ref<HTMLAnchorElement>} onClick={onActivate}>{item.label}</a>
  }
  return <button type="button" role="menuitem" tabIndex={-1} className="action-menu-item" ref={itemRef as Ref<HTMLButtonElement>} onClick={onActivate}>{item.label}</button>
}

export type ActionMenuProps = {
  /** Accessible name of the trigger, e.g. "Artist actions". */
  label: string
  items: ActionMenuItem[]
  className?: string
}

/**
 * Disclosure menu (WAI-ARIA menu button): the trigger opens a `role="menu"`; arrows/Home/End move,
 * Escape closes and returns focus to the trigger, Tab/outside press close. Links keep real hrefs.
 * Reusable for other entity rows: pass different items.
 */
export function ActionMenu({ label, items, className = '' }: ActionMenuProps) {
  const [open, setOpen] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const entries = useRef<Array<HTMLElement | null>>([])
  const pendingFocus = useRef<'first' | 'last'>('first')
  const id = useId()

  useEffect(() => {
    if (!open) return
    const list = entries.current.filter((node): node is HTMLElement => node !== null)
    ;(pendingFocus.current === 'last' ? list.at(-1) : list[0])?.focus()
    const onPointerDown = (event: PointerEvent) => { if (!root.current?.contains(event.target as Node)) setOpen(false) }
    document.addEventListener('pointerdown', onPointerDown)
    return () => document.removeEventListener('pointerdown', onPointerDown)
  }, [open])

  const openAt = (where: 'first' | 'last') => { pendingFocus.current = where; setOpen(true) }
  const close = (restoreFocus: boolean) => {
    setOpen(false)
    if (restoreFocus) trigger.current?.focus()
  }
  const onTriggerKey = (event: KeyboardEvent) => {
    if (event.key === 'ArrowDown') { event.preventDefault(); openAt('first') }
    if (event.key === 'ArrowUp') { event.preventDefault(); openAt('last') }
  }
  const onMenuKey = (event: KeyboardEvent) => {
    const list = entries.current.filter((node): node is HTMLElement => node !== null)
    const index = list.indexOf(document.activeElement as HTMLElement)
    const move = (next: number) => { event.preventDefault(); list[(next + list.length) % list.length]?.focus() }
    switch (event.key) {
      case 'ArrowDown': return move(index + 1)
      case 'ArrowUp': return move(index - 1)
      case 'Home': return move(0)
      case 'End': return move(list.length - 1)
      case 'Escape': event.preventDefault(); event.stopPropagation(); return close(true)
      // Let focus move natively first, then dismiss.
      case 'Tab': window.setTimeout(() => setOpen(false), 0); return
      case ' ': if (document.activeElement instanceof HTMLAnchorElement) { event.preventDefault(); document.activeElement.click() }
    }
  }

  return <div ref={root} className={`action-menu ${className}`.trim()}>
    <button ref={trigger} type="button" className="action-menu-trigger" aria-label={label} aria-haspopup="menu" aria-expanded={open}
      aria-controls={open ? `${id}-menu` : undefined}
      onClick={() => (open ? close(false) : openAt('first'))} onKeyDown={onTriggerKey}>
      <Icon name="more_vert" />
    </button>
    {open && <div id={`${id}-menu`} role="menu" aria-label={label} className="action-menu-list" onKeyDown={onMenuKey}>
      {items.map((item, index) => <MenuItem key={item.label} item={item}
        itemRef={node => { entries.current[index] = node }}
        // Focus returns to the trigger first so a dialog opened by an item restores focus there.
        onActivate={() => { close(item.kind === 'button'); if (item.kind === 'button') item.onSelect() }} />)}
    </div>}
  </div>
}
