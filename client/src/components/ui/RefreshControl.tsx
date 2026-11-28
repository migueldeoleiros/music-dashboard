import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { unlockEditor, UnlockError, type UnlockFailure } from '../../api/editor'
import { fetchRefresh, RefreshRequestError, type RefreshStatus } from '../../api/refresh'

const storageKey = 'music-refresh-request'
const active = (status: RefreshStatus['status']) => ['pending', 'running', 'deferred'].includes(status)
function rememberedRequest() {
  try { return sessionStorage.getItem(storageKey) } catch { return null }
}
function rememberRequest(id: string | null) {
  try { if (id) sessionStorage.setItem(storageKey, id) } catch { /* Storage is optional. */ }
}

export const unlockMessages: Record<UnlockFailure, string> = {
  invalid_credentials: 'Incorrect passphrase.',
  rate_limited: 'Too many attempts. Wait a few minutes and try again.',
  unavailable: 'Editing is not available right now.',
  origin_rejected: 'Unlocking is not allowed from this address.',
  failed: 'Could not unlock. Try again.',
}

function statusText(data: RefreshStatus) {
  switch (data.status) {
    case 'pending': return 'Refresh queued.'
    case 'running': return 'Refreshing recent listens…'
    case 'deferred': return data.detail === 'requires_reconcile' || data.detail === 'awaiting_initial_export'
      ? 'Refresh waiting for scheduled reconciliation. It will expire if not ready in time.'
      : 'Refresh delayed by another sync or retry backoff.'
    case 'succeeded': return 'Refresh complete.'
    case 'failed': return 'Refresh failed. The normal schedule remains active.'
    case 'expired': return 'Refresh expired. The normal schedule remains active.'
    default: return ''
  }
}

/** Refresh state for the "Updated" timestamp; `enabled` is false until status loads or when disabled server-side. */
export function useRefresh() {
  const client = useQueryClient()
  const [requestId, setRequestId] = useState(rememberedRequest)
  const reloaded = useRef<string | null>(null)
  const [now, setNow] = useState(() => Date.now())
  const status = useQuery({
    queryKey: ['refresh'], queryFn: ({ signal }) => fetchRefresh('GET', signal), retry: false,
    refetchInterval: query => {
      const data = query.state.data
      return data?.enabled && (active(data.status) || (data.cooldown_until && Date.parse(data.cooldown_until) > Date.now())) ? 3000 : false
    },
  })
  // At most one refresh intent waits for unlock. It is consumed (nulled) before replay and
  // discarded by cancel, so a login that finishes later can never dispatch it.
  const intent = useRef<number | null>(null)
  const intentCount = useRef(0)
  const [prompting, setPrompting] = useState(false)
  const admission = useMutation<RefreshStatus, Error, { replay: boolean }>({
    retry: false,
    mutationFn: () => fetchRefresh('POST'),
    onMutate: () => client.cancelQueries({ queryKey: ['refresh'] }),
    onSuccess: async data => {
      intent.current = null
      // A pre-admission GET (including a polling read during POST) must never replace
      // the admitted UUID with an older snapshot and stop its polling.
      await client.cancelQueries({ queryKey: ['refresh'] })
      rememberRequest(data.request_id ?? null)
      setRequestId(data.request_id ?? null)
      client.setQueryData(['refresh'], data)
      await client.invalidateQueries({ queryKey: ['refresh'] })
    },
    onError: (error, { replay }) => {
      // Only an explicit auth_required on the first attempt opens the prompt; anything else
      // (ambiguous failure, replay rejection) is final and never retried automatically.
      if (!replay && error instanceof RefreshRequestError && error.authRequired && intent.current !== null) {
        setPrompting(true)
        return
      }
      intent.current = null
      void status.refetch()
    },
  })
  const login = useMutation({ retry: false, mutationFn: (passphrase: string) => unlockEditor(passphrase) })
  const data = status.data
  useEffect(() => {
    if (!data?.cooldown_until) return
    const remaining = Date.parse(data.cooldown_until) - Date.now()
    if (!Number.isFinite(remaining)) return
    const timer = window.setTimeout(() => setNow(Date.now()), Math.min(2_147_483_647, Math.max(0, remaining + 10)))
    return () => window.clearTimeout(timer)
  }, [data?.cooldown_until])
  const superseded = !!requestId && !!data?.request_id && requestId !== data.request_id
  useEffect(() => {
    if (data?.status === 'succeeded' && data.request_id && data.request_id === requestId && reloaded.current !== requestId) {
      reloaded.current = requestId
      void client.invalidateQueries({ predicate: query => query.queryKey[0] !== 'refresh' })
    }
  }, [client, data, requestId])
  if (status.isPending || status.isError && !data || !data?.enabled) return { enabled: false as const }
  const busy = active(data.status)
  const cooling = !!data.cooldown_until && Date.parse(data.cooldown_until) > now
  const promptedOnly = admission.isError && !admission.variables.replay && admission.error instanceof RefreshRequestError && admission.error.authRequired
  const feedback = admission.isError && !promptedOnly ? admission.error.message : [
    superseded ? 'A newer shared request replaced your refresh. Showing its status.' : '',
    status.isError ? 'Refresh status unavailable.' : statusText(data),
    !busy && cooling ? 'Shared cooldown active.' : '',
  ].filter(Boolean).join(' ')
  return {
    enabled: true as const, feedback,
    disabled: admission.isPending || prompting || busy || cooling || status.isError,
    refresh: () => {
      if (intent.current !== null || admission.isPending) return
      intent.current = ++intentCount.current
      admission.mutate({ replay: false })
    },
    unlock: {
      open: prompting, pending: login.isPending,
      error: login.error instanceof UnlockError ? unlockMessages[login.error.failure] : login.isError ? unlockMessages.failed : null,
      submit: (passphrase: string) => {
        const token = intent.current
        if (token === null || login.isPending) return
        login.mutate(passphrase, {
          onSuccess: () => {
            if (intent.current !== token) return
            intent.current = null
            setPrompting(false)
            admission.mutate({ replay: true })
          },
        })
      },
      cancel: () => {
        intent.current = null
        setPrompting(false)
        login.reset()
      },
    },
  }
}
