import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'

import { UsersScreen } from './UsersScreen'

const { usersApi } = vi.hoisted(() => ({ usersApi: { list: vi.fn(), reinvite: vi.fn() } }))
vi.mock('@/shared/api', () => ({ usersApi }))
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))
vi.mock('@/features/settings/SettingsNav', () => ({ SettingsNav: () => null }))

it('다시 초대가 거절되면 그렇다고 말한다', async () => {
  usersApi.list.mockResolvedValue({
    items: [
      { id: 'u1', email: 'a@example.com', display_name: 'A', status: 'active', last_login_at: null },
    ],
    next_cursor: null,
  })
  usersApi.reinvite.mockRejectedValue(new Error('step-up'))
  render(
    <QueryClientProvider client={new QueryClient()}>
      <UsersScreen />
    </QueryClientProvider>,
  )
  fireEvent.click(await screen.findByRole('button', { name: 'users.reinviteLabel' }))
  expect(await screen.findByRole('alert')).toBeInTheDocument()
})
