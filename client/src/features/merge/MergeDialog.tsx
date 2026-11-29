import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { isAuthRequired, UnlockBusy } from '../../api/errors'
import {
  commitMerge, isAmbiguousCommitFailure, MergeRequestError, previewMerge, searchMergeCandidates,
  type CommitParams, type DisplaySide, type MergeCandidate, type MergePreview, type MergeResult,
} from '../../api/merge'
import { bumpDataEpoch } from '../../app/dataEpoch'
import { EntityImage } from '../../components/ui/EntityImage'
import { useEditorAuth } from '../editor-auth/EditorAuth'
import { IdentityDetails } from './IdentityDetails'
import { useDebounced, useLoad } from './useLoad'

export const SEARCH_DEBOUNCE_MS = 300

// randomUUID needs a secure context; getRandomValues does not.
function newIdempotencyKey(): string {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}
const MIN_QUERY = 2

type Entity = { key: string; label: string }
type Step = { name: 'search' } | { name: 'confirm'; target: Entity } | { name: 'blocked' }
type Busy = 'submitting' | 'unlocking' | null

const messages: Record<string, string> = {
  cycle: 'That artist already belongs to this artist’s group, so merging would create a loop. Choose another artist.',
  target_not_canonical: 'That artist was merged into another artist in the meantime. Search again to choose the current one.',
  source_not_canonical: 'This artist was merged into another artist in the meantime. Close this dialog; the page will show the current artist.',
  group_too_large: 'The merged group would be too large. Nothing was changed.',
  artist_not_found: 'One of the artists no longer has listens. Nothing was changed.',
  origin_rejected: 'Merging is not allowed from this address. Nothing was changed.',
  editor_auth_unavailable: 'Editing is not available right now. Nothing was changed.',
  invalid_request: 'The request was rejected. Nothing was changed.',
  stale_preview: 'The data changed since you last reviewed it. Review the updated details and confirm again.',
  idempotency_conflict: 'The request no longer matches. Review the details and confirm again.',
}
const searchMessage = (error: unknown) => error instanceof MergeRequestError && error.code === 'search_unavailable'
  ? 'Artist search is not available right now.' : 'Could not search artists. Try again.'

type Props = {
  entityType?: 'artist'
  source: Entity
  onClose: () => void
  onMerged: (result: MergeResult) => void
}

/** Search → preview/confirm → commit. Never submits without an explicit click after (re-)preview. */
export function MergeDialog({ source, onClose, onMerged }: Props) {
  const { requestUnlock } = useEditorAuth()
  const id = useId()
  const dialog = useRef<HTMLDialogElement>(null)
  const alive = useRef(false)
  const refocus = useRef(false)
  const [opener] = useState(() => document.activeElement instanceof HTMLElement ? document.activeElement : null)
  const [step, setStep] = useState<Step>({ name: 'search' })
  const [busy, setBusy] = useState<Busy>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [query, setQuery] = useState('')
  const [searchNonce, setSearchNonce] = useState(0)
  const [previewNonce, setPreviewNonce] = useState(0)
  const [nameFrom, setNameFrom] = useState<DisplaySide>('target')
  const [imageFrom, setImageFrom] = useState<DisplaySide>('target')
  // Set after an ambiguous commit failure: the exact body is frozen for an explicit "Check result".
  const [frozen, setFrozen] = useState<CommitParams | null>(null)

  useEffect(() => {
    alive.current = true
    const element = dialog.current
    if (element && !element.open) element.showModal()
    return () => {
      alive.current = false
      if (element?.open) element.close()
      queueMicrotask(() => { if (opener?.isConnected) opener.focus() })
    }
  }, [opener])

  // After the stacked unlock prompt closes, put focus on the primary action once it is enabled again.
  useEffect(() => {
    if (!refocus.current || busy !== null) return
    const primary = dialog.current?.querySelector<HTMLElement>('[data-primary]')
    if (primary) { refocus.current = false; primary.focus() }
  })

  const term = useDebounced(query.trim(), SEARCH_DEBOUNCE_MS)
  const searching = step.name === 'search' && term.length >= MIN_QUERY
  const loadCandidates = useCallback((signal: AbortSignal) => searchMergeCandidates(source.key, term, signal), [source.key, term])
  const candidates = useLoad(searching ? loadCandidates : null, searchNonce)
  const targetKey = step.name === 'confirm' && !frozen ? step.target.key : null
  const loadPreview = useCallback((signal: AbortSignal) => previewMerge(source.key, targetKey ?? '', signal), [source.key, targetKey])
  const preview = useLoad(targetKey ? loadPreview : null, previewNonce)

  const close = () => {
    if (busy === 'submitting') return
    const previewMoved = preview?.status === 'error' && preview.error instanceof MergeRequestError && preview.error.code === 'source_not_canonical'
    if (frozen || previewMoved) bumpDataEpoch() // the merge may have landed: make the page refetch
    onClose()
  }
  const choose = (candidate: MergeCandidate) => {
    setNotice(null); setNameFrom('target'); setImageFrom('target')
    setStep({ name: 'confirm', target: { key: candidate.key, label: candidate.label } })
  }
  const rePreview = (message: string | null) => { setNotice(message); setPreviewNonce(value => value + 1) }

  const fail = (error: unknown, target: Entity | null) => {
    const code = error instanceof MergeRequestError ? error.code : null
    if (code === 'stale_preview' || code === 'idempotency_conflict') { setFrozen(null); setNameFrom('target'); setImageFrom('target'); return rePreview(messages[code]) }
    if (code === 'source_not_canonical') { bumpDataEpoch(); setFrozen(null); setStep({ name: 'blocked' }); return setNotice(messages[code]) }
    if (code === 'cycle' || code === 'target_not_canonical') { setFrozen(null); setStep({ name: 'search' }); return setNotice(messages[code]) }
    setFrozen(null)
    setNotice((code && messages[code]) || 'The merge could not be completed. Nothing was changed.')
    if (code === 'artist_not_found' && target) setStep({ name: 'search' })
  }

  // Only a 401 auth_required opens the shared prompt. Afterwards nothing is sent: a normal confirm
  // re-previews and waits for a fresh click; "Check result" waits for another click on the same frozen body.
  const reauth = async (recheck: boolean) => {
    setBusy('unlocking')
    refocus.current = true
    let result: 'unlocked' | 'cancelled' = 'cancelled'
    try { result = await requestUnlock() } catch (error) {
      if (alive.current && error instanceof UnlockBusy) setNotice('Another unlock prompt is already open.')
    }
    if (!alive.current) return
    setBusy(null)
    if (result === 'unlocked' && !recheck) rePreview('Unlocked. Review the refreshed details and confirm again.')
  }

  const submit = async (params: CommitParams, recheck: boolean, target: Entity | null) => {
    setBusy('submitting'); setNotice(null)
    try {
      const result = await commitMerge(params)
      // The write succeeded even if the dialog is gone (e.g. navigated away): the owner still refreshes data.
      onMerged(result)
    } catch (error) {
      if (!alive.current) return
      if (isAuthRequired(error)) return await reauth(recheck)
      setBusy(null)
      if (isAmbiguousCommitFailure(error)) { setFrozen(params); return }
      fail(error, target)
    }
  }

  const confirm = (data: MergePreview, target: Entity) => void submit({
    preview: data, sourceKey: source.key, targetKey: target.key, idempotencyKey: newIdempotencyKey(),
    displayNameFrom: nameFrom, displayImageFrom: imageFrom,
  }, false, target)

  return <dialog ref={dialog} className="custom-dialog merge-dialog" aria-labelledby={`${id}-title`}
    onCancel={event => { event.preventDefault(); close() }}>
    <div className="custom-range">
      <h2 id={`${id}-title`}>Merge artist</h2>
      {notice && <p role="alert" className="notice">{notice}</p>}
      {step.name === 'search' && <SearchStep id={id} query={query} setQuery={setQuery} term={term} candidates={candidates}
        retry={() => setSearchNonce(value => value + 1)} choose={choose} close={close} />}
      {step.name === 'blocked' && <div className="custom-actions"><button type="button" onClick={close}>Close</button></div>}
      {step.name === 'confirm' && (frozen
        ? <Unconfirmed busy={busy} check={() => void submit(frozen, true, step.target)} close={close} />
        : <ConfirmStep id={id} step={step} preview={preview} busy={busy} nameFrom={nameFrom} imageFrom={imageFrom}
            setNameFrom={setNameFrom} setImageFrom={setImageFrom} confirm={confirm}
            retry={() => rePreview(null)} back={() => { setNotice(null); setStep({ name: 'search' }) }} close={close} />)}
    </div>
  </dialog>
}

type SearchProps = {
  id: string; query: string; setQuery: (value: string) => void; term: string
  candidates: ReturnType<typeof useLoad<Awaited<ReturnType<typeof searchMergeCandidates>>>>
  retry: () => void; choose: (candidate: MergeCandidate) => void; close: () => void
}

function SearchStep({ id, query, setQuery, term, candidates, retry, choose, close }: SearchProps) {
  const waiting = query.trim() !== term || candidates?.status === 'loading'
  const data = candidates?.status === 'ready' ? candidates.data : null
  let status = ''
  // The hint appears only once the user has typed something too short; the empty step stays title + input.
  if (query.trim() !== '' && term.length < MIN_QUERY) status = `Type at least ${MIN_QUERY} characters.`
  else if (term.length >= MIN_QUERY && waiting) status = 'Searching…'
  else if (term.length >= MIN_QUERY && data) status = data.items.length ? `${data.items.length} ${data.items.length === 1 ? 'match' : 'matches'}${data.truncated ? ', more available: refine your search' : ''}.` : 'No matching artists.'
  return <>
    <div className="unlock-field">
      <input id={`${id}-q`} type="search" aria-label="Search artists" placeholder="Search artists" autoFocus maxLength={100} autoComplete="off" value={query} onChange={event => setQuery(event.target.value)} aria-describedby={`${id}-status`} />
    </div>
    <p id={`${id}-status`} role="status" aria-live="polite" className={status ? 'entity-secondary' : 'sr-only'}>{status}</p>
    {data?.search_mode === 'prefix' && !waiting && <p className="entity-secondary">Fuzzy matching is unavailable; only names that start with your words are found.</p>}
    {candidates?.status === 'error' && !waiting && <p role="alert" className="error">{searchMessage(candidates.error)} <button type="button" onClick={retry}>Retry</button></p>}
    {data && !waiting && <ul className="merge-candidates">{data.items.map(item => <li key={item.key}>
      <button type="button" className="merge-candidate" aria-labelledby={`${id}-n-${item.key}`} aria-describedby={`${id}-d-${item.key}`} onClick={() => choose(item)}>
        <EntityImage src={item.image_url} label={item.label} size="sm" decorative />
        <span className="merge-candidate-text">
          <strong id={`${id}-n-${item.key}`}>{item.label}</strong>
          <span id={`${id}-d-${item.key}`}><IdentityDetails identity={item} /></span>
        </span>
      </button></li>)}</ul>}
    <div className="custom-actions"><button type="button" onClick={close}>Cancel</button></div>
  </>
}

type ConfirmProps = {
  id: string; step: { name: 'confirm'; target: Entity }; preview: ReturnType<typeof useLoad<MergePreview>>; busy: Busy
  nameFrom: DisplaySide; imageFrom: DisplaySide; setNameFrom: (side: DisplaySide) => void; setImageFrom: (side: DisplaySide) => void
  confirm: (data: MergePreview, target: Entity) => void; retry: () => void; back: () => void; close: () => void
}

function ConfirmStep({ id, step, preview, busy, nameFrom, imageFrom, setNameFrom, setImageFrom, confirm, retry, back, close }: ConfirmProps) {
  const data = preview?.status === 'ready' ? preview.data : null
  const working = busy !== null
  const actions = <div className="custom-actions">
    <button type="button" onClick={back} disabled={working}>Back</button>
    <button type="button" onClick={close} disabled={busy === 'submitting'}>Cancel</button>
    {data && <button type="button" className="primary" data-primary disabled={working} aria-busy={working} aria-describedby={`${id}-summary`} onClick={() => confirm(data, step.target)}>{busy === 'submitting' ? 'Merging…' : 'Merge'}</button>}
  </div>
  if (!data) {
    return <>
      <p role="status">{preview?.status === 'error' ? '' : 'Loading merge preview…'}</p>
      {preview?.status === 'error' && <p role="alert" className="error">{previewMessage(preview.error)} {retryable(preview.error) && <button type="button" onClick={retry}>Retry preview</button>}</p>}
      {actions}
    </>
  }
  const { source, target } = data
  return <>
    <p id={`${id}-summary`} className="merge-summary">“{source.label}” will be merged into “{target.label}”. Listening history is not changed; only the server owner can undo this. Links to “{source.label}” will open “{target.label}”.</p>
    <div className="merge-sides">
      <section aria-label="Source: merged away"><h3>Merged away</h3><strong>{source.label}</strong><IdentityDetails identity={source} /></section>
      <section aria-label="Target: kept"><h3>Kept</h3><strong>{target.label}</strong><IdentityDetails identity={target} /></section>
    </div>
    <p className="entity-secondary">{data.impact.listens_source} listens of the source join the target’s {data.impact.listens_target}{data.impact.listens_with_both > 0 && `; ${data.impact.listens_with_both} credit both and count once`}. The group will have {data.impact.group_size_after} identities.</p>
    {data.warnings.length > 0 && <ul role="alert">{data.warnings.map(warning => <li key={warning.code}>{warning.message}</li>)}</ul>}
    <fieldset className="merge-choice" disabled={working}>
      <legend>Show name from</legend>
      {(['target', 'source'] as const).map(side => <label key={side}>
        <input type="radio" name={`${id}-name`} value={side} checked={nameFrom === side} onChange={() => setNameFrom(side)} />
        <span>{side === 'target' ? 'Target' : 'Source'}: {data[side].label}</span>
      </label>)}
    </fieldset>
    <fieldset className="merge-choice" disabled={working}>
      <legend>Show image from</legend>
      {(['target', 'source'] as const).map(side => <label key={side}>
        <input type="radio" name={`${id}-image`} value={side} checked={imageFrom === side} onChange={() => setImageFrom(side)} />
        <span>{side === 'target' ? 'Target' : 'Source'}: {data[side].image_url
          ? <EntityImage src={data[side].image_url} label={`${data[side].label} image`} size="md" />
          : <span className="merge-no-image">No image</span>}</span>
      </label>)}
    </fieldset>
    {actions}
  </>
}

// Conflicts will not resolve by repeating the same preview; only transient failures offer Retry.
function retryable(error: unknown): boolean {
  const code = error instanceof MergeRequestError ? error.code : null
  return !code || code === 'unavailable' || code === 'busy' || code === 'stale_preview'
}

function previewMessage(error: unknown): string {
  const code = error instanceof MergeRequestError ? error.code : null
  return (code && messages[code]) || 'Could not load the merge preview.'
}

function Unconfirmed({ busy, check, close }: { busy: Busy; check: () => void; close: () => void }) {
  return <>
    <p role="status"><strong>Could not confirm the result.</strong> The merge may or may not have been applied. Checking re-sends the identical request, which can never apply it twice.</p>
    <div className="custom-actions">
      <button type="button" onClick={close} disabled={busy === 'submitting'}>Close</button>
      <button type="button" className="primary" data-primary disabled={busy !== null} aria-busy={busy !== null} onClick={check}>{busy === 'submitting' ? 'Checking…' : 'Check result'}</button>
    </div>
  </>
}
