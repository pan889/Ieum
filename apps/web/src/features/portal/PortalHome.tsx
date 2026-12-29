/**
 * 포털 첫 화면. 요청 유형을 고르고, 로그인했으면 지난 요청을 본다.
 *
 * 로그인하지 않은 사람에게 "내 요청" 을 보여 주지 않는다 — 보여 줄 것이 없고,
 * 빈 목록은 "내 요청이 사라졌다" 로 읽힌다.
 */

import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'

import type { PortalInfo } from '@ieum/api-client'

import { useAuthStore } from '@/features/auth/store'
import { deskApi } from '@/shared/api'
import { describeError } from '@/shared/api/errors'
import { Glyph } from '@/shared/ui/Journey'
import { Alert, Badge } from '@/shared/ui/primitives'

import type { PortalRoute } from './routes'

export function PortalHome({
  portal,
  onNavigate,
}: {
  portal: PortalInfo
  onNavigate: (route: PortalRoute) => void
}) {
  const { t, i18n } = useTranslation(['desk', 'common'])
  const user = useAuthStore((s) => s.user)

  const forms = useQuery({
    queryKey: ['portal', portal.slug, 'request-types'],
    queryFn: () => deskApi.portalRequestTypes(portal.slug),
  })

  const mine = useQuery({
    queryKey: ['portal', portal.slug, 'requests'],
    queryFn: () => deskApi.myTickets(portal.slug, { limit: 20 }),
    // 로그인하지 않았으면 아예 부르지 않는다. 부르면 401 이 나고, 그 401 은
    // 리프레시를 깨워 "세션이 끊겼다" 처리로 흘러간다.
    enabled: Boolean(user),
  })

  const dates = new Intl.DateTimeFormat(i18n.language, { dateStyle: 'medium' })

  return (
    <div className="grid items-start gap-10 lg:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)] lg:gap-12 lg:pt-4">
      <section className="flex flex-col gap-6">
        <div>
          <h1 className="text-3xl font-bold leading-tight tracking-tighter sm:text-[2.125rem] sm:leading-[1.4]">
            {t('desk:portal.pick')}
          </h1>
          <p className="mt-2.5 text-base text-muted">
            {portal.description ? portal.description : t('desk:portal.guide')}
          </p>
        </div>

        {forms.isError ? <Alert>{describeError(forms.error)}</Alert> : null}

        {/* 실패했을 때 "폼이 없다" 고 말하지 않는다. 고객이 보는 화면에서
            그 거짓말이 특히 나쁘다 — 요청할 길이 없다고 믿고 떠난다. */}
        {forms.isSuccess && forms.data.length === 0 ? (
          <p className="text-sm text-muted">{t('desk:portal.pickEmpty')}</p>
        ) : null}

        <ul className="flex flex-col gap-3">
          {(forms.data ?? []).map((form) => (
            <li key={form.id}>
              <button
                type="button"
                className="group flex w-full items-center gap-4 rounded-card border border-border bg-surface p-5 text-left shadow-raised transition-colors hover:border-accent"
                onClick={() => {
                  onNavigate({ kind: 'form', slug: portal.slug, requestTypeId: form.id })
                }}
              >
                <span className="grid size-11 shrink-0 place-items-center rounded-xl bg-accent-soft text-accent">
                  <Glyph name="request" />
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block text-md font-semibold tracking-tight">{form.name}</span>
                  {form.description ? (
                    <span className="mt-0.5 block text-sm text-muted">{form.description}</span>
                  ) : null}
                </span>
                <span className="text-subtle group-hover:text-accent">
                  <Glyph name="next" />
                </span>
              </button>
            </li>
          ))}
        </ul>
      </section>

      {user ? (
        <section className="flex flex-col gap-3 lg:pt-2">
          <h2 className="px-1 text-md font-bold tracking-tight">{t('desk:portal.myRequests')}</h2>
          {mine.isError ? <Alert>{describeError(mine.error)}</Alert> : null}
          {mine.isSuccess && mine.data.items.length === 0 ? (
            <p className="rounded-card border border-border bg-surface p-5 text-sm text-muted">
              {t('desk:portal.myRequestsEmpty')}
            </p>
          ) : null}
          {(mine.data?.items ?? []).length > 0 ? (
            <ul className="divide-y divide-border overflow-hidden rounded-card border border-border bg-surface shadow-raised">
              {(mine.data?.items ?? []).map((ticket) => (
                <li key={ticket.id}>
                  <button
                    type="button"
                    // 목록이 넘치는 것을 자르므로 고리를 안쪽으로 그린다.
                    className="flex w-full items-center gap-3 px-5 py-4 text-left transition-colors hover:bg-surface-raised focus-visible:ring-inset focus-visible:ring-offset-0"
                    onClick={() => {
                      onNavigate({ kind: 'ticket', slug: portal.slug, issueId: ticket.id })
                    }}
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block text-sm font-semibold">{ticket.summary}</span>
                      <span className="mt-0.5 block text-xs text-muted">
                        {t('desk:portal.requestedOn', {
                          date: dates.format(new Date(ticket.created_at)),
                        })}
                      </span>
                    </span>
                    {/* 상태 **이름**은 관리자가 지은 데이터라 번역하지 않는다.
                        색은 category(시스템 값)가 정한다. */}
                    <StateBadge name={ticket.state_name} category={ticket.state_category} />
                  </button>
                </li>
              ))}
            </ul>
          ) : null}
        </section>
      ) : (
        <p className="rounded-card bg-accent-soft p-5 text-sm leading-6 text-fg lg:mt-2">
          {t('desk:portal.signedOut')}
        </p>
      )}
    </div>
  )
}

/**
 * 상태 칩. **이름은 번역하지 않는다** — 관리자가 지은 데이터다(프로젝트
 * 이름과 같다). 색은 `category`(시스템 값)가 정하므로 상태를 뭐라고 짓든
 * 진행 중은 진행 중처럼 보인다.
 */
export function StateBadge({ name, category }: { name: string; category: string }) {
  const known = category === 'todo' || category === 'in_progress' || category === 'done'
  return <Badge tone={known ? category : 'neutral'}>{name}</Badge>
}
