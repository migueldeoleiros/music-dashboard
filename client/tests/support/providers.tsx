import { QueryClientProvider, type QueryClient } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { ItemMergeProvider } from '../../src/features/merge/ItemMergeProvider'
import { EditorAuthProvider } from '../../src/features/editor-auth/EditorAuth'

/** App-like wrapper: query client + the single editor-auth provider (as in main.tsx). */
export function AppProviders({ client, children }: { client: QueryClient; children: ReactNode }) {
  return <QueryClientProvider client={client}><EditorAuthProvider><ItemMergeProvider>{children}</ItemMergeProvider></EditorAuthProvider></QueryClientProvider>
}
