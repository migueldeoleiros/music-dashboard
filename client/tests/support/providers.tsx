import { QueryClientProvider, type QueryClient } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { NoticeProvider } from '../../src/components/ui/Notice'
import { ItemMergeProvider } from '../../src/features/merge/ItemMergeProvider'
import { EditorAuthProvider } from '../../src/features/editor-auth/EditorAuth'

/** App-like wrapper: query client + the notice and editor-auth providers (as in main.tsx). */
export function AppProviders({ client, children }: { client: QueryClient; children: ReactNode }) {
  return <QueryClientProvider client={client}><NoticeProvider><EditorAuthProvider><ItemMergeProvider>{children}</ItemMergeProvider></EditorAuthProvider></NoticeProvider></QueryClientProvider>
}
