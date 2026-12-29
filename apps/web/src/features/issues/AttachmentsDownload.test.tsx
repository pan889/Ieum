/** 첨부를 누르면 **새 탭에** 열리는가. 이 탭을 보내면 쓰던 글이 사라진다. */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { Attachments } from './Attachments'

const { attachmentsApi } = vi.hoisted(() => ({
  attachmentsApi: { list: vi.fn(), downloadUrl: vi.fn() },
}))
vi.mock('@/shared/api', () => ({ attachmentsApi }))
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))

const URL_OF_FILE = 'https://files.example.com/shot.png'

beforeEach(() => {
  attachmentsApi.list.mockResolvedValue([{ id: 'a1', filename: 'shot.png', size: 10 }])
  attachmentsApi.downloadUrl.mockResolvedValue({ url: URL_OF_FILE })
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Attachments ownerType="issue" ownerId="i1" />
    </QueryClientProvider>,
  )
})
afterEach(() => { vi.restoreAllMocks() })

it('새 탭을 파일로 보내고, 그 탭이 이 화면을 건드리지 못하게 끊는다', async () => {
  const tab = { opener: window as unknown, location: { href: '' }, close: vi.fn() }
  // 브라우저는 `noopener` 를 받으면 탭을 열고도 `null` 을 돌려준다.
  vi.spyOn(window, 'open').mockImplementation((_url, _target, features) =>
    features?.includes('noopener') ? null : (tab as unknown as Window),
  )
  fireEvent.click(await screen.findByRole('button', { name: 'shot.png' }))

  await waitFor(() => { expect(tab.location.href).toBe(URL_OF_FILE) })
  expect(tab.opener).toBeNull()
})

it('새 탭이 막히면 누를 링크를 준다', async () => {
  vi.spyOn(window, 'open').mockReturnValue(null)
  fireEvent.click(await screen.findByRole('button', { name: 'shot.png' }))

  const link = await screen.findByRole('link', { name: 'shot.png' })
  expect(link).toHaveAttribute('href', URL_OF_FILE)
  expect(link).toHaveAttribute('target', '_blank')
})
