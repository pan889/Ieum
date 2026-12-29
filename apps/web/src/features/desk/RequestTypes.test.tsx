import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'

import type { Portal } from '@ieum/api-client'

import { RequestTypes } from './RequestTypes'

const empty = vi.hoisted(() => () => Promise.resolve([]))
vi.mock('@/shared/api', () => ({
  deskApi: { listRequestTypes: empty, listKbSpaces: empty },
  issuesApi: { types: empty },
  fieldsApi: { list: empty },
}))
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))

it('질문의 키를 한 번에 끝까지 칠 수 있다', () => {
  // 한 글자마다 줄이 새로 만들어지면 입력 칸이 초점을 잃는다.
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RequestTypes
        portal={{ id: 'po1', project_id: 'p1' } as unknown as Portal}
        onChanged={() => undefined}
      />
    </QueryClientProvider>,
  )
  fireEvent.click(screen.getByRole('button', { name: 'desk:requestTypes.add' }))
  fireEvent.click(screen.getByRole('button', { name: 'desk:requestTypes.addField' }))
  const box = screen
    .getAllByLabelText<HTMLInputElement>('desk:requestTypes.fieldKey')
    .at(-1) as HTMLInputElement

  box.focus()
  fireEvent.change(box, { target: { value: 's' } })
  expect(box).toHaveFocus()
  expect(box.value).toBe('s')
})
