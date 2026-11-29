import { useEffect, useId, useRef, useState, type CSSProperties, type KeyboardEvent, type Ref, type RefObject } from 'react'
import { Icon } from './Icon'

export type ActionMenuItem =
  /**
   * `disabledReason`: the item stays focusable but is `aria-disabled`, shows the reason as visible secondary text
   * (also its accessible description) and activating it does nothing (the menu stays open).
   */
  | { kind: 'button'; label: string; onSelect: () => void; disabledReason?: string }
  /** `hint` is the longer accessible name/tooltip when the visible label is short. */
  | { kind: 'link'; label: string; href: string; hint?: string }

type MenuItemProps = { item: ActionMenuItem; itemRef: Ref<HTMLElement>; onActivate: () => void }

/** The only way a menu entry is rendered: every item shares the `.action-menu-item` style. */
export function MenuItem({ item, itemRef, onActivate }: MenuItemProps) {
  const id = useId()
  if (item.kind === 'link') {
    return <a role="menuitem" tabIndex={-1} className="action-menu-item" href={item.href} target="_blank" rel="noopener noreferrer"
      aria-label={item.hint} title={item.hint} ref={itemRef as Ref<HTMLAnchorElement>} onClick={onActivate}>{item.label}</a>
  }
  if (item.disabledReason !== undefined) {
    return <button type="button" role="menuitem" tabIndex={-1} className="action-menu-item action-menu-item--unavailable" aria-disabled="true"
      aria-labelledby={`${id}-l`} aria-describedby={`${id}-r`} ref={itemRef as Ref<HTMLButtonElement>} onClick={event => event.preventDefault()}>
      <span id={`${id}-l`}>{item.label}</span><span id={`${id}-r`} className="action-menu-reason">{item.disabledReason}</span>
    </button>
  }
  return <button type="button" role="menuitem" tabIndex={-1} className="action-menu-item" ref={itemRef as Ref<HTMLButtonElement>} onClick={onActivate}>{item.label}</button>
}

export type MenuListProps = {
  id?: string
  label: string
  items: ActionMenuItem[]
  /** Called for every dismissal; `restoreFocus` is true for Escape and for activated button items. */
  onClose: (restoreFocus: boolean) => void
  initialFocus?: 'first' | 'last'
  /** Pointer presses inside this element do not count as "outside" (the trigger lives there). */
  insideRef?: RefObject<HTMLElement | null>
  className?: string
  style?: CSSProperties
  listRef?: (node: HTMLDivElement | null) => void
  /** Tab closes the menu and returns focus to the caller's restore target instead of letting focus move on (row menus: the menu is detached from the row's tab order and may sit at the end of a modal). */
  tabRestoresFocus?: boolean
}

/** The `role="menu"` list with all keyboard behaviour; shared by the trigger menu and the row (contextual) menu. */
export function MenuList({ id, label, items, onClose, initialFocus = 'first', insideRef, className = '', style, listRef, tabRestoresFocus }: MenuListProps) {
  const own = useRef<HTMLDivElement>(null)
  const entries = useRef<Array<HTMLElement | null>>([])
  const close = useRef(onClose)
  useEffect(() => { close.current = onClose })

  useEffect(() => {
    const list = entries.current.filter((node): node is HTMLElement => node !== null)
    ;(initialFocus === 'last' ? list.at(-1) : list[0])?.focus({ preventScroll: true })
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node
      if (!(insideRef?.current ?? own.current)?.contains(target) && !own.current?.contains(target)) close.current(false)
    }
    // Touch-opened menus may not hold focus (a finger does not focus), so Escape also works from anywhere.
    const onEscape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return
      event.preventDefault(); event.stopPropagation(); close.current(true)
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onEscape)
    return () => { document.removeEventListener('pointerdown', onPointerDown); document.removeEventListener('keydown', onEscape) }
  }, [initialFocus, insideRef])

  const onMenuKey = (event: KeyboardEvent) => {
    const list = entries.current.filter((node): node is HTMLElement => node !== null)
    const index = list.indexOf(document.activeElement as HTMLElement)
    const move = (next: number) => { event.preventDefault(); list[(next + list.length) % list.length]?.focus() }
    switch (event.key) {
      case 'ArrowDown': return move(index + 1)
      case 'ArrowUp': return move(index - 1)
      case 'Home': return move(0)
      case 'End': return move(list.length - 1)
      case 'Escape': event.preventDefault(); event.stopPropagation(); return onClose(true)
      // Let focus move natively first, then dismiss.
      case 'Tab': if (tabRestoresFocus) { event.preventDefault(); return onClose(true) }
        window.setTimeout(() => close.current(false), 0); return
      case ' ': if (document.activeElement instanceof HTMLAnchorElement) { event.preventDefault(); document.activeElement.click() }
    }
  }

  return <div id={id} role="menu" aria-label={label} className={`action-menu-list ${className}`.trim()} style={style}
    ref={node => { own.current = node; listRef?.(node) }} onKeyDown={onMenuKey}>
    {items.map((item, index) => <MenuItem key={item.label} item={item}
      itemRef={node => { entries.current[index] = node }}
      // Focus returns to the opener first so a dialog opened by an item restores focus there.
      onActivate={() => {
        if (item.kind === 'button' && item.disabledReason !== undefined) return
        onClose(item.kind === 'button')
        if (item.kind === 'button') item.onSelect()
      }} />)}
  </div>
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
  const [pendingFocus, setPendingFocus] = useState<'first' | 'last'>('first')
  const id = useId()

  const openAt = (where: 'first' | 'last') => { setPendingFocus(where); setOpen(true) }
  const close = (restoreFocus: boolean) => {
    setOpen(false)
    if (restoreFocus) trigger.current?.focus()
  }
  const onTriggerKey = (event: KeyboardEvent) => {
    if (event.key === 'ArrowDown') { event.preventDefault(); openAt('first') }
    if (event.key === 'ArrowUp') { event.preventDefault(); openAt('last') }
  }

  return <div ref={root} className={`action-menu ${className}`.trim()}>
    <button ref={trigger} type="button" className="action-menu-trigger" aria-label={label} aria-haspopup="menu" aria-expanded={open}
      aria-controls={open ? `${id}-menu` : undefined}
      onClick={() => (open ? close(false) : openAt('first'))} onKeyDown={onTriggerKey}>
      <Icon name="more_vert" />
    </button>
    {open && <MenuList id={`${id}-menu`} label={label} items={items} onClose={close} initialFocus={pendingFocus} insideRef={root} />}
  </div>
}
