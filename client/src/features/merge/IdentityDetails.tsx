import { GenreLinks } from '../genre-history/GenreLinks'
import type { ItemMergeCandidate, ItemMergeIdentity } from '../../api/itemMerge'
import type { MergeCandidate, MergeIdentity } from '../../api/merge'

const number = new Intl.NumberFormat()

function years(first: number | null, last: number | null): string | null {
  if (first === null && last === null) return null
  return first === last || last === null ? String(first) : first === null ? String(last) : `${first}–${last}`
}

type Identity = MergeCandidate | MergeIdentity | ItemMergeCandidate | ItemMergeIdentity

/** Disambiguating facts for one identity (candidate or preview side). Plain text rows, no inference. `links={false}` renders genres as text (candidate rows live inside a button). `plays={false}` omits the play count (confirm step shows one combined line). */
export function IdentityDetails({ identity, plays = true, links = true }: { identity: Identity; plays?: boolean; links?: boolean }) {
  if ('track_count' in identity) return <ItemDetails identity={identity} plays={plays} />
  const alias = 'matched_alias' in identity ? identity.matched_alias : null
  const members = 'members' in identity ? identity.members.filter(member => member.key !== identity.key) : []
  const span = years(identity.first_year, identity.last_year)
  return <span className="merge-facts">
    <span>{[identity.kind === 'mbid' ? 'MusicBrainz artist' : 'Name only (no MusicBrainz ID)', plays ? `${number.format(identity.listens)} plays` : null, span].filter(Boolean).join(' · ')}</span>
    {identity.mbid && <span className="merge-mbid">MBID <code>{identity.mbid}</code></span>}
    {alias && <span>Matched alias “{alias}”</span>}
    {identity.alternate_labels.length > 0 && <span>Also credited as {identity.alternate_labels.map(label => `“${label}”`).join(', ')}</span>}
    {(identity.country || identity.genres.length > 0) && <span>{identity.country}{identity.country && identity.genres.length > 0 && ' · '}<GenreLinks refs={links ? identity.genre_refs : undefined} names={identity.genres} separator=", " /></span>}
    {identity.sample_albums.length > 0 && <span>Albums: {identity.sample_albums.join(', ')}</span>}
    {identity.group_size > 1 && <span>Includes {identity.group_size} merged identities</span>}
    {members.length > 0 && <span>Already merged: {members.map(member => member.label).join(', ')}</span>}
  </span>
}

const minutes = (ms: number) => `${Math.floor(ms / 60000)}:${String(Math.round(ms / 1000) % 60).padStart(2, '0')}`

/** Song/album facts (§7.3): artists, album, years, track count / length, merged alternates. */
function ItemDetails({ identity, plays }: { identity: ItemMergeCandidate | ItemMergeIdentity; plays: boolean }) {
  const alias = 'matched_alias' in identity ? identity.matched_alias : null
  const members = 'members' in identity ? identity.members.filter(member => member.key !== identity.key) : []
  const span = years(identity.first_year, identity.last_year)
  const facts = [identity.artists.join(', '), identity.album, span, identity.track_count !== null ? `${identity.track_count} tracks` : null, identity.duration_ms !== null ? minutes(identity.duration_ms) : null].filter(Boolean)
  return <span className="merge-facts">
    {facts.length > 0 && <span>{facts.join(' · ')}</span>}
    <span>{identity.kind === 'mbid' ? 'MusicBrainz ID' : 'Name only (no MusicBrainz ID)'}{plays && ` · ${number.format(identity.listens)} plays`}</span>
    {identity.mbid && <span className="merge-mbid">MBID <code>{identity.mbid}</code></span>}
    {alias && <span>Matched alias “{alias}”</span>}
    {identity.alternate_labels.length > 0 && <span>Also titled {identity.alternate_labels.map(label => `“${label}”`).join(', ')}</span>}
    {identity.group_size > 1 && <span>Includes {identity.group_size} merged items</span>}
    {members.length > 0 && <span>Already merged: {members.map(member => member.label).join(', ')}</span>}
  </span>
}
