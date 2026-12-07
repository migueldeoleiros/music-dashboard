import { Fragment } from 'react'
import type { PublicSong } from '../../api/history'
import { artistHref } from '../../app/navigation'
import { reliableArtistKey, ArtistLink } from '../../features/artist-history/ArtistLinks'
import { EntityImage } from './EntityImage'
import { Icon } from './Icon'
import { ytMusicSearchUrl } from './ytMusic'
import { useItemRowActions } from '../../features/merge/useItemRowActions'

/**
 * Credits cell: first credited artist is plain text (the row link covers it); the others link
 * individually. If the first artist is unresolved the row has no link but resolved others still do.
 */
export function CreditNames({ artists, excludeArtistKey }: { artists: PublicSong['artists']; excludeArtistKey?: string }) {
  return <>{artists.map((a, i) => <Fragment key={i}>{i > 0 && ', '}{i > 0 && a.key !== excludeArtistKey ? <ArtistLink artist={a} className="row-inline-link" /> : a.label}</Fragment>)}</>
}

/** History / artist recent-songs row: image + columns title | artist | album. Row links to the primary artist. */
export type SongRowOptions = {
  excludeArtistKey?: string
  /** Replaces the default link to the primary artist (`null` = no link). */
  href?: string | null
  /** Small muted type text under the title (search results). */
  typeLabel?: string
  /** Show the YouTube Music search button (default true). */
  ytm?: boolean
  /** Show the row action menu (default true). */
  actions?: boolean
}

export function SongRow({ song, excludeArtistKey, href: hrefOverride, typeLabel, ytm = true, actions: withActions = true }: { song: PublicSong } & SongRowOptions) {
  const first = song.artists[0]
  const href = hrefOverride !== undefined ? hrefOverride ?? undefined : first && first.key !== excludeArtistKey && reliableArtistKey(first.key) ? artistHref(first.key) : undefined
  const title = song.title || 'Missing title'
  // Songs only (Q3): the displayed title/primary artist feed the YouTube Music query; the key comes only from `action`.
  const actions = useItemRowActions(withActions ? { entityType: 'song', rowKey: song.action?.merge_source_key ?? title, title: song.title, primaryArtist: first?.label,
    artists: song.artists.map(a => a.label), imageUrl: song.image_url, action: song.action } : null)
  return <li {...actions.rowProps} className={`entity-row song-row${href ? ' row--link' : ''}`}>
    <EntityImage src={song.image_url} label={title} size="md" decorative />
    <span className="song-cols">
      <span className="song-title">{href ? <a className="row-link" href={href}>{title}</a> : title}{typeLabel && <small className="song-type">{typeLabel}</small>}</span>
      <span className="song-artist"><CreditNames artists={song.artists} excludeArtistKey={excludeArtistKey} /></span>
      <span className="song-album">{song.album}</span>
    </span>
    {ytm && song.title && <a className="row-inline-link song-ytm" href={ytMusicSearchUrl(song.title, song.artists[0]?.label)} target="_blank" rel="noopener noreferrer" aria-label={`Search "${title}" on YouTube Music`} title="Search on YouTube Music"><Icon name="search" size={20} /></a>}
    {actions.children}
  </li>
}
