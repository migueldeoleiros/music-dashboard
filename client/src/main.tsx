import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { App } from './app/App'
import { EditorAuthProvider } from './features/editor-auth/EditorAuth'
import { NoticeProvider } from './components/ui/Notice'
import { ItemMergeProvider } from './features/merge/ItemMergeProvider'
import './styles/global.css'
import './styles/shell.css'
import './styles/charts.css'
import './styles/entity-list.css'
import './styles/artist-history.css'
import './styles/ui.css'
import './styles/skeleton.css'

const queryClient = new QueryClient({ defaultOptions: { queries: { staleTime: 60_000, refetchOnWindowFocus: false } } })

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <NoticeProvider>
        <EditorAuthProvider>
          <ItemMergeProvider>
            <App />
          </ItemMergeProvider>
        </EditorAuthProvider>
      </NoticeProvider>
    </QueryClientProvider>
  </StrictMode>,
)
