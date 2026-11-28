import openapi from '../../contracts/openapi.json'
import { describe, expect, it } from 'vitest'

// Validates every contract fixture against the published OpenAPI response schema, so fixtures cannot drift.
type Json = null | boolean | number | string | Json[] | { [key: string]: Json }
type Schema = { $ref?: string; type?: string; enum?: Json[]; const?: Json; properties?: Record<string, Schema>; required?: string[]; additionalProperties?: boolean | Schema; items?: Schema; anyOf?: Schema[]; oneOf?: Schema[]; allOf?: Schema[] }
type Doc = { paths: Record<string, Record<string, { responses: Record<string, { content?: Record<string, { schema: Schema }> }> }>>; components: { schemas: Record<string, Schema> } }
const doc = openapi as unknown as Doc
const files = import.meta.glob<{ status: number; body: Json }>('../../contracts/fixtures/entity-merge/*.json', { eager: true, import: 'default' })

function check(schema: Schema, value: Json, at: string): string[] {
  if (schema.$ref) return check(doc.components.schemas[schema.$ref.split('/').pop()!], value, at)
  if (schema.oneOf) {  // JSON Schema: exactly one alternative must match
    const results = schema.oneOf.map(option => check(option, value, at))
    const matching = results.filter(errors => errors.length === 0).length
    return matching === 1 ? [] : [`${at}: matches ${matching} oneOf alternatives (${results.map(r => r[0]).join(' | ')})`]
  }
  if (schema.anyOf) {
    const results = schema.anyOf.map(option => check(option, value, at))
    return results.some(errors => errors.length === 0) ? [] : [`${at}: matches no alternative (${results.map(r => r[0]).join(' | ')})`]
  }
  if (schema.allOf) return schema.allOf.flatMap(part => check(part, value, at))
  if (schema.const !== undefined && schema.const !== value) return [`${at}: expected ${JSON.stringify(schema.const)}`]
  if (schema.enum && !schema.enum.includes(value)) return [`${at}: ${JSON.stringify(value)} not in enum`]
  const kind = value === null ? 'null' : Array.isArray(value) ? 'array' : typeof value
  if (schema.type === 'integer' ? !Number.isInteger(value) : schema.type && schema.type !== kind) return [`${at}: expected ${schema.type}, got ${kind}`]
  if (Array.isArray(value)) return schema.items ? value.flatMap((item, index) => check(schema.items!, item, `${at}[${index}]`)) : []
  if (kind !== 'object') return []
  const object = value as { [key: string]: Json }
  const errors = (schema.required ?? []).filter(key => !(key in object)).map(key => `${at}: missing ${key}`)
  for (const [key, child] of Object.entries(object)) {
    const known = schema.properties?.[key]
    if (known) errors.push(...check(known, child, `${at}.${key}`))
    else if (schema.additionalProperties === false) errors.push(`${at}: unexpected ${key}`)
    else if (typeof schema.additionalProperties === 'object') errors.push(...check(schema.additionalProperties, child, `${at}.${key}`))
  }
  return errors
}

const response = (path: string, method: string, status: number) => doc.paths[path]?.[method]?.responses[String(status)]?.content?.['application/json']?.schema
const MERGE = '/api/merges/artists'
const artist = '/api/artists/{artist_key}'
const route: Record<string, [string, string][]> = {
  artist_credits_canonical: [['/api/artist-credits', 'get']],
  artist_heatmap_resolved: [[`${artist}/heatmap`, 'get']],
  artist_not_found: [[artist, 'get'], [`${artist}/recent`, 'get'], [`${artist}/heatmap`, 'get'], [`${artist}/rankings/{dimension}`, 'get']],
  artist_rankings_resolved: [[`${artist}/rankings/{dimension}`, 'get']],
  artist_rankings_resolved_tracks: [[`${artist}/rankings/{dimension}`, 'get']],
  artist_recent_resolved: [[`${artist}/recent`, 'get']],
  artist_stale_cursor: [[`${artist}/recent`, 'get'], [`${artist}/rankings/{dimension}`, 'get']],
  artist_summary_canonical: [[artist, 'get']],
  artist_summary_resolved: [[artist, 'get']],
  candidates: [[`${MERGE}/candidates`, 'get']], candidates_empty: [[`${MERGE}/candidates`, 'get']], candidates_prefix_mode: [[`${MERGE}/candidates`, 'get']],
  candidates_search_unavailable: [[`${MERGE}/candidates`, 'get']],
  commit_created: [[MERGE, 'post']], commit_display_source: [[MERGE, 'post']], commit_replay: [[MERGE, 'post']], commit_replay_undone: [[MERGE, 'post']],
  history_page_canonical: [['/api/history', 'get']],
  preview: [[`${MERGE}/preview`, 'get']],
}
const commit: [string, string][] = [[MERGE, 'post']]
const reads: [string, string][] = [[`${MERGE}/preview`, 'get'], [`${MERGE}/candidates`, 'get']]
// Error fixtures: every listed operation must declare the fixture's exact status and accept its body.
const errorRoutes: Record<string, [string, string][]> = {
  error_artist_not_found: [...commit, ...reads],
  error_auth_required: commit,
  error_busy: [...commit, ...reads],
  error_cycle: [...commit, [`${MERGE}/preview`, 'get']],
  error_editor_auth_unavailable: commit,
  error_group_too_large: [...commit, [`${MERGE}/preview`, 'get']],
  error_idempotency_conflict: commit,
  error_invalid_request: [...commit, ...reads],
  error_origin_rejected: commit,
  error_source_not_canonical: [...commit, [`${MERGE}/preview`, 'get']],
  error_stale_preview: commit,
  error_target_not_canonical: [...commit, [`${MERGE}/preview`, 'get']],
  error_unavailable: [...commit, ...reads],
}

describe('contract fixtures conform to the published OpenAPI responses', () => {
  const entries = Object.entries(files).map(([path, fixture]) => [path.split('/').pop()!.replace('.json', ''), fixture] as const)
  it('finds the fixtures', () => expect(entries.length).toBeGreaterThan(25))
  it.each(entries)('%s', (name, fixture) => {
    const routes = route[name] ?? errorRoutes[name] ?? null
    expect(routes, `no route mapping for fixture ${name}`).not.toBeNull()
    const attempts = routes!.map(([path, method]) => {
      const schema = response(path, method, fixture.status)
      return schema ? check(schema, fixture.body, name) : [`${method} ${path} declares no ${fixture.status} JSON response`]
    })
    // Bound to its exact operation(s)+status: ALL listed operations must accept it, none may be skipped.
    expect(attempts.flat().join('\n')).toBe('')
  })
})
