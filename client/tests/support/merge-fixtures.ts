// Contract fixtures (contracts/fixtures/entity-merge/*.json): {note?, status, headers, body}.
type Fixture = { status: number; headers: Record<string, string>; body: unknown }
const files = import.meta.glob<Fixture>('../../../contracts/fixtures/entity-merge/*.json', { eager: true, import: 'default' })

export function fixture<T = unknown>(name: string): { status: number; body: T } {
  const entry = files[`../../../contracts/fixtures/entity-merge/${name}.json`]
  if (!entry) throw new Error(`Missing fixture ${name}`)
  return structuredClone(entry) as { status: number; body: T }
}

export function respond(name: string, patch?: (body: never) => void): Response {
  const { status, body } = fixture(name)
  patch?.(body as never)
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' } })
}

export const SOURCE = { key: 'name:daft punk', label: 'Daft Punk' }
export const TARGET_KEY = '056e4f3e-d505-4dad-8ec1-d04f521cbb56'

// Song/album contract fixtures (contracts/fixtures/entity-merge-songs-albums/*.json).
const itemFiles = import.meta.glob<Fixture>('../../../contracts/fixtures/entity-merge-songs-albums/*.json', { eager: true, import: 'default' })
export function itemFixture<T = unknown>(name: string): { status: number; body: T } {
  const entry = itemFiles[`../../../contracts/fixtures/entity-merge-songs-albums/${name}.json`]
  if (!entry) throw new Error(`Missing item fixture ${name}`)
  return structuredClone(entry) as { status: number; body: T }
}
export function itemRespond(name: string, patch?: (body: never) => void): Response {
  const { status, body } = itemFixture(name)
  patch?.(body as never)
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' } })
}
