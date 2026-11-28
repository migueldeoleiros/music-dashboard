import { useEffect, useId, useRef, useState } from 'react'

type Props = { open: boolean; pending: boolean; error: string | null; submit: (passphrase: string) => void; cancel: () => void }

/** Asked only after a refresh attempt reports auth_required; the passphrase is never stored. */
export function UnlockDialog({ open, pending, error, submit, cancel }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const id = useId()
  useEffect(() => {
    const element = dialog.current
    if (!element) return
    if (open && !element.open) element.showModal()
    if (!open && element.open) element.close()
  }, [open])
  return <dialog ref={dialog} className="custom-dialog" aria-labelledby={`${id}-title`} aria-describedby={`${id}-help`}
    onCancel={cancel} onClose={() => { if (open) cancel() }}>
    {/* Mounted only while open so the typed passphrase is discarded on close. */}
    {open && <UnlockForm id={id} pending={pending} error={error} submit={submit} cancel={cancel} />}
  </dialog>
}

function UnlockForm({ id, pending, error, submit, cancel }: Omit<Props, 'open'> & { id: string }) {
  const [value, setValue] = useState('')
  return <form className="custom-range" onSubmit={event => { event.preventDefault(); if (value && !pending) submit(value) }}>
    <h2 id={`${id}-title`}>Editor passphrase</h2>
    <p id={`${id}-help`}>Refreshing listens needs the shared passphrase. Your refresh runs once after unlocking.</p>
    <div className="unlock-field">
      <label htmlFor={`${id}-passphrase`}>Passphrase</label>
      <input id={`${id}-passphrase`} type="password" autoComplete="current-password" autoFocus required maxLength={256} value={value}
        aria-invalid={error !== null} aria-describedby={error ? `${id}-error ${id}-help` : `${id}-help`}
        onChange={event => setValue(event.target.value)} />
    </div>
    {error && <p id={`${id}-error`} role="alert" className="error">{error}</p>}
    <div className="custom-actions">
      <button type="button" onClick={cancel}>Cancel</button>
      <button className="primary" type="submit" disabled={pending} aria-busy={pending}>{pending ? 'Unlocking…' : 'Unlock and refresh'}</button>
    </div>
  </form>
}
