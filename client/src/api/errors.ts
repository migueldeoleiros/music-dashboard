/** Shared base for protected-API failures. `code` is the server's machine-readable code when one was sent. */
export class ApiRequestError extends Error {
  constructor(message: string, public code: string | null = null, public status: number | null = null, public details: string[] = []) { super(message) }
  get authRequired() { return this.code === 'auth_required' }
}

/** Thrown by api modules on 401 + code 'auth_required' ONLY. The editor-auth provider recognizes `authRequired === true`. */
export class AuthRequiredError extends ApiRequestError {
  constructor(message = 'Enter the editor passphrase to continue.', status: number | null = 401) { super(message, 'auth_required', status) }
}

export class UnlockCancelled extends Error {
  constructor() { super('Unlock cancelled') }
}
/** A prompt is already open for another intent. */
export class UnlockBusy extends Error {
  constructor() { super('An unlock prompt is already open') }
}

export type ErrorBody = { code: string | null; details: string[] }
export async function readErrorBody(response: Response): Promise<ErrorBody> {
  const body: unknown = await response.json().catch(() => null)
  if (typeof body !== 'object' || body === null) return { code: null, details: [] }
  const code = 'code' in body && typeof body.code === 'string' ? body.code : null
  const details = 'details' in body && Array.isArray(body.details) ? body.details.filter((detail): detail is string => typeof detail === 'string') : []
  return { code, details }
}
export async function errorCode(response: Response): Promise<string | null> { return (await readErrorBody(response)).code }

export function isAuthRequired(error: unknown): boolean {
  return typeof error === 'object' && error !== null && 'authRequired' in error && error.authRequired === true
}
