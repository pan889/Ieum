import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { PortalInfo } from '@ieum/api-client'

import { deskApi } from '@/shared/api'
import { initI18n } from '@/shared/i18n'

import { PortalForm } from './PortalForm'

const PORTAL = { slug: 'help', name: 'Help', description: null } as unknown as PortalInfo

describe('PortalForm / 게스트', () => {
  it('이름과 이메일이 비면 그것이 남았다고 말한다', async () => {
    await initI18n('en')
    vi.spyOn(deskApi, 'portalArticles').mockResolvedValue([])
    vi.spyOn(deskApi, 'portalForm').mockResolvedValue({
      request_type: { id: 'r1', name: 'Broken', description: null },
      fields: [
        { key: 'summary', kind: 'text', label: 'What broke', help: null, required: true, config: {} },
      ],
    } as unknown as Awaited<ReturnType<typeof deskApi.portalForm>>)

    render(
      <QueryClientProvider client={new QueryClient()}>
        <PortalForm portal={PORTAL} requestTypeId="r1" onNavigate={() => undefined} />
      </QueryClientProvider>,
    )

    fireEvent.change(await screen.findByLabelText(/what broke/i), { target: { value: 'printer' } })
    const send = screen.getByRole('button', { name: /send request/i })

    // 폼은 다 채웠다. 남은 것은 게스트 칸뿐이고, 화면이 그 이름을 말해야 한다.
    expect(screen.getByText(/still needed/i).textContent).toMatch(/your name.*your email/i)
    expect(send).toHaveProperty('disabled', true)

    fireEvent.change(screen.getByLabelText(/your name/i), { target: { value: 'Kim' } })
    fireEvent.change(screen.getByLabelText(/your email/i), { target: { value: 'k@example.com' } })
    expect(screen.queryByText(/still needed/i)).toBeNull()
    expect(send).toHaveProperty('disabled', false)
  })
})
