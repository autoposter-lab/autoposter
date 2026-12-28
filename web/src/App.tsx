import { lazy, Suspense, useState } from 'react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { AppRoot, Spinner } from '@telegram-apps/telegram-ui'
import { ArrowLeft, Radio } from 'lucide-react'
import { api, loginHint, type Post, type PostSummary } from './api'
import { Posts } from './Posts'
import { Channel } from './Channel'
import { Calendar } from './Calendar'

const Editor = lazy(() => import('./Editor'))

function Draft({ id, back }: { id: number, back: () => void }) {
  const post = useQuery({ queryKey: ['post', id], refetchOnWindowFocus: false, queryFn: () => api<Post>('/posts/' + id) })
  if (post.data) return <Editor initial={post.data} back={back} />
  return <>
    <button onClick={back}><ArrowLeft />Мои посты</button>
    {post.isPending && <Spinner size="m" />}
    {post.error && <p role="alert">{post.error.message}</p>}
  </>
}

function Home() {
  const [page, open] = useState<number | 'new' | 'channel'>(() => Number(new URLSearchParams(location.search).get('post')))
  const [status, select] = useState<PostSummary['status']>('draft')
  const back = () => open(0)
  if (page === 'new') return <Editor back={back} />
  if (page === 'channel') return <>
    <button onClick={back}><ArrowLeft />Мои посты</button>
    <Channel />
  </>
  if (page) return <Draft id={page} back={back} />

  return <>
    <header>
      <h1>Мои посты</h1>
      <button onClick={() => open('channel')}><Radio />Мой канал</button>
    </header>
    <Posts key={status} status={status} select={select} open={open} />
  </>
}

export function App() {
  const [client] = useState(() => new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0, networkMode: 'always' },
      mutations: { retry: false, networkMode: 'always' },
    },
  }))
  const calendar = new URLSearchParams(location.search).get('calendar')
  return <AppRoot>
    <QueryClientProvider client={client}>
      <main><Suspense fallback={<Spinner size="m" />}>
        {!window.Telegram?.WebApp.initData ? <p role="alert">{loginHint}</p>
          : calendar ? <Calendar token={calendar} />
          : <Home />}
      </Suspense></main>
    </QueryClientProvider>
  </AppRoot>
}
