import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { unlockEditor, UnlockError, type UnlockFailure } from '../../api/editor'
import { isAuthRequired, UnlockBusy, UnlockCancelled } from '../../api/errors'
import { UnlockDialog } from './UnlockDialog'

export { AuthRequiredError, UnlockBusy, UnlockCancelled } from '../../api/errors'

export type EditorAuth = {
  /** Opens the single dialog. 'unlocked' after a successful login, 'cancelled' on Cancel/Escape/backdrop. Never retries anything. */
  requestUnlock(): Promise<'unlocked' | 'cancelled'>
  /** Runs `action`; only an explicit auth_required opens the prompt, then replays EXACTLY ONCE. Cancel rejects UnlockCancelled. */
  withEditorAuth<T>(action: () => Promise<T>): Promise<T>
}

export const unlockMessages: Record<UnlockFailure, string> = {
  invalid_credentials: 'Incorrect passphrase.',
  rate_limited: 'Too many attempts. Wait a few minutes and try again.',
  unavailable: 'Editing is not available right now.',
  origin_rejected: 'Unlocking is not allowed from this address.',
  failed: 'Could not unlock. Try again.',
}

type Owner = object
type Internal = { request(owner: Owner): Promise<'unlocked' | 'cancelled'>; discard(owner: Owner): void }
const Context = createContext<Internal | null>(null)

type Intent = { owner: Owner; settle: (result: 'unlocked' | 'cancelled') => void }
type Prompt = { open: boolean; pending: boolean; error: string | null }
const closed: Prompt = { open: false, pending: false, error: null }

export function EditorAuthProvider({ children }: { children: ReactNode }) {
  // One pending intent at a time. It is consumed (nulled) before it settles, so a login that
  // finishes after cancel/unmount can never dispatch it.
  const intent = useRef<Intent | null>(null)
  const opener = useRef<HTMLElement | null>(null)
  const [prompt, setPrompt] = useState<Prompt>(closed)
  const finish = useCallback((result: 'unlocked' | 'cancelled') => {
    const current = intent.current
    intent.current = null
    setPrompt(closed)
    const target = opener.current
    opener.current = null
    current?.settle(result)
    // Restore focus to whatever was focused when the prompt opened (even over another modal dialog).
    // After React re-enables controls the requester disabled while waiting.
    if (target) window.setTimeout(() => { if (target.isConnected) target.focus() }, 0)
  }, [])
  const api = useMemo<Internal>(() => ({
    request(owner) {
      if (intent.current) return Promise.reject(new UnlockBusy())
      return new Promise(resolve => {
        intent.current = { owner, settle: resolve }
        opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
        setPrompt({ open: true, pending: false, error: null })
      })
    },
    discard(owner) { if (intent.current?.owner === owner) finish('cancelled') },
  }), [finish])
  useEffect(() => () => { if (intent.current) finish('cancelled') }, [finish])
  const submit = (passphrase: string) => {
    const token = intent.current
    if (!token || prompt.pending) return
    setPrompt({ open: true, pending: true, error: null })
    unlockEditor(passphrase).then(
      () => { if (intent.current === token) finish('unlocked') },
      (error: unknown) => {
        if (intent.current !== token) return
        const failure: UnlockFailure = error instanceof UnlockError ? error.failure : 'failed'
        setPrompt({ open: true, pending: false, error: unlockMessages[failure] })
      },
    )
  }
  return <Context.Provider value={api}>
    {children}
    <UnlockDialog {...prompt} submit={submit} cancel={() => finish('cancelled')} />
  </Context.Provider>
}

export function useEditorAuth(): EditorAuth {
  const internal = useContext(Context)
  if (!internal) throw new Error('useEditorAuth requires EditorAuthProvider')
  const owner = useRef<Owner>({})
  const alive = useRef(true)
  useEffect(() => {
    const mine = owner.current
    alive.current = true
    // Unmount of the requester discards its intent.
    return () => { alive.current = false; internal.discard(mine) }
  }, [internal])
  return useMemo<EditorAuth>(() => {
    const requestUnlock = () => internal.request(owner.current)
    return {
      requestUnlock,
      async withEditorAuth<T>(action: () => Promise<T>): Promise<T> {
        try {
          return await action()
        } catch (error) {
          if (!isAuthRequired(error)) throw error
        }
        if (!alive.current) throw new UnlockCancelled()
        const result = await requestUnlock()
        if (result === 'cancelled' || !alive.current) throw new UnlockCancelled()
        return await action()
      },
    }
  }, [internal])
}
