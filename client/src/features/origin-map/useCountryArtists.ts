import { useQuery } from '@tanstack/react-query'
import { fetchCountryArtists } from '../../api/client'
import type { Filters } from '../dashboard/filters'
import { useExpireOn410, useSnapshot } from '../dashboard/snapshot'

export function useCountryArtists(code: string, filters: Filters) {
  const { ready, snapshot } = useSnapshot()
  const pin = snapshot?.id
  const query = useQuery({
    queryKey: ['country-artists', code, filters, pin ?? null],
    queryFn: ({ signal }) => fetchCountryArtists(code, filters, signal, pin),
    enabled: ready,
    retry: false,
  })
  useExpireOn410(query.error)
  return query
}
