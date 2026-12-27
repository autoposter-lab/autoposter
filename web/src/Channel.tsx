import { useQuery } from '@tanstack/react-query'
import { Spinner } from '@telegram-apps/telegram-ui'
import { Radio } from 'lucide-react'
import { api } from './api'
import { Archive } from './Archive'

type ChannelState = {
  name: string | null
  can_publish: boolean
  connected: boolean
}

export function Channel() {
  const { data: channel, error, refetch } = useQuery({
    queryKey: ['channel'],
    queryFn: () => api<ChannelState>('/channel'),
  })
  if (error) return <p role="alert">{error.message}</p>
  if (!channel) return <Spinner size="m" />
  return <>
    <h1>Мой канал</h1>
    <section>
      <h2><Radio size={18} /> {channel.name ?? 'Канал не выбран'}</h2>
      {channel.can_publish ? <p>Публикация подключена</p> :
        <p>Публикация недоступна. Дайте боту и себе право публиковать сообщения.
          Нажмите «Подключить канал» в чате с ботом.</p>}
      <p>Сменить канал можно только через /reset. Команда удалит все ваши данные из Autoposter.</p>
    </section>
    <Archive bound={Boolean(channel.name)} refresh={refetch} />
  </>
}
