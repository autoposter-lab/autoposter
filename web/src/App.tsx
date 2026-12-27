import { lazy, Suspense, useState } from 'react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { AppRoot, Spinner } from '@telegram-apps/telegram-ui'
import { ArrowLeft, Radio } from 'lucide-react'
import { api, loginHint, type Post } from './api'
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

function Home({ open }: { open: (id: number | 'new') => void }) {
  const [channel, select] = useState(false)
  return <>
    {channel ? <button onClick={() => select(false)}><ArrowLeft />Мои посты</button> :
      <header>
        <h1>Мои посты</h1>
        <button onClick={() => select(true)}><Radio />Мой канал</button>
      </header>}
    {channel ? <Channel /> : <Posts open={open} />}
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
  const [id, open] = useState<number | 'new'>(() => Number(new URLSearchParams(location.search).get('post')))
  return <AppRoot>
    <QueryClientProvider client={client}>
      <main><Suspense fallback={<Spinner size="m" />}>
        {!window.Telegram?.WebApp.initData ? <p role="alert">{loginHint}</p>
          : calendar ? <Calendar token={calendar} />
          : id === 'new' ? <Editor back={() => open(0)} />
          : id ? <Draft id={id} back={() => open(0)} /> : <Home open={open} />}
      </Suspense></main>
    </QueryClientProvider>
  </AppRoot>
}
