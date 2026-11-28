import type { MergeCandidate, MergeIdentity } from '../../api/merge'

const number = new Intl.NumberFormat()

function years(first: number | null, last: number | null): string | null {
  if (first === null && last === null) return null
  return first === last || last === null ? String(first) : first === null ? String(last) : `${first}–${last}`
}

/** Disambiguating facts for one identity (candidate or preview side). Plain text rows, no inference. */
export function IdentityDetails({ identity }: { identity: MergeCandidate | MergeIdentity }) {
  const alias = 'matched_alias' in identity ? identity.matched_alias : null
  const members = 'members' in identity ? identity.members.filter(member => member.key !== identity.key) : []
  const span = years(identity.first_year, identity.last_year)
  return <span className="merge-facts">
    <span>{identity.kind === 'mbid' ? 'MusicBrainz artist' : 'Name only (no MusicBrainz ID)'} · {number.format(identity.listens)} plays{span && ` · ${span}`}</span>
    {identity.mbid && <span className="merge-mbid">MBID <code>{identity.mbid}</code></span>}
    {alias && <span>Matched alias “{alias}”</span>}
    {identity.alternate_labels.length > 0 && <span>Also credited as {identity.alternate_labels.map(label => `“${label}”`).join(', ')}</span>}
    {(identity.country || identity.genres.length > 0) && <span>{[identity.country, identity.genres.join(', ')].filter(Boolean).join(' · ')}</span>}
    {identity.sample_albums.length > 0 && <span>Albums: {identity.sample_albums.join(', ')}</span>}
    {identity.group_size > 1 && <span>Includes {identity.group_size} merged identities</span>}
    {members.length > 0 && <span>Already merged: {members.map(member => member.label).join(', ')}</span>}
  </span>
}
