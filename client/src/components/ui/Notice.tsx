import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'

/** How long a notification stays on screen. */
export const NOTICE_MS = 10_000

type Notify = (message: string) => void
const Context = createContext<Notify | null>(null)

/** Show a transient message in the floating bottom banner. The newest message replaces the current one. */
export function useNotify(): Notify {
  const notify = useContext(Context)
  if (!notify) throw new Error('useNotify must be used inside <NoticeProvider>')
  return notify
}

/** Owns the single floating banner (`role="status"`, auto-dismiss after `NOTICE_MS`). Mount once, near the root. */
export function NoticeProvider({ children }: { children: ReactNode }) {
  const [notice, setNotice] = useState<{ id: number; message: string } | null>(null)
  const nextId = useRef(0)
  const timer = useRef<number | undefined>(undefined)
  useEffect(() => () => window.clearTimeout(timer.current), [])
  const notify = useCallback<Notify>(message => {
    window.clearTimeout(timer.current)
    nextId.current += 1
    setNotice({ id: nextId.current, message })
    timer.current = window.setTimeout(() => setNotice(null), NOTICE_MS)
  }, [])
  return <Context.Provider value={notify}>
    {children}
    <div aria-live="polite" className="toast-host">{notice && <p key={notice.id} role="status" className="notice toast">{notice.message}</p>}</div>
  </Context.Provider>
}
