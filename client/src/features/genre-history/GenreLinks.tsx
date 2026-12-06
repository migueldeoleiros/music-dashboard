import { Fragment } from 'react'
import type { GenreRef } from '../../api/history'
import { genreHref, isGenreKey } from '../../app/navigation'

/** Real genres as native anchors (modified clicks keep working). Without refs (older server) fall back to plain names. */
export function GenreLinks({ refs, names, separator = ' · ' }: { refs: GenreRef[] | undefined; names: string[]; separator?: string }) {
  if (!refs?.length) return <>{names.join(separator)}</>
  return <>{refs.map((genre, index) => <Fragment key={`${genre.key}-${index}`}>{index > 0 && separator}{isGenreKey(genre.key) ? <a className="artist-link" href={genreHref(genre.key)}>{genre.label}</a> : genre.label}</Fragment>)}</>
}
