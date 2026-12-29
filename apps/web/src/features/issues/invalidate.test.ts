import { QueryClient } from '@tanstack/react-query'
import { expect, it } from 'vitest'

import { invalidateIssueViews } from './invalidate'

it('이슈가 보이는 화면만 낡은 것으로 친다', async () => {
  const client = new QueryClient()
  const stale = [
    ['issues', 'detail', 'ENG-1'],
    ['boards', 'content', 'b1'],
    ['sprints', 'list', 'p1'],
    ['calendar', 'p1'],
    ['gantt', 'p1'],
    ['home', 'mine'],
    ['desk', 'ticket', 'i1'],
  ]
  // 이슈와 무관한 것까지 다시 받으면 한 번 저장할 때마다 화면이 다시 뜬다.
  const fresh = [['auth', 'me'], ['wiki', 'page', 'x'], ['desk', 'report', 'p1']]
  for (const key of [...stale, ...fresh]) client.setQueryData(key, 'x')

  await invalidateIssueViews(client)

  for (const key of stale) expect(client.getQueryState(key)?.isInvalidated, key.join('/')).toBe(true)
  for (const key of fresh) expect(client.getQueryState(key)?.isInvalidated, key.join('/')).toBe(false)
})
