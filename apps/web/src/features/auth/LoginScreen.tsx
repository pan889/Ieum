import { useMutation, useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'

import { BrandMark } from '@/app/BrandMark'
import { NavIcon } from '@/app/NavIcon'
import { authApi } from '@/shared/api'
import { describeError } from '@/shared/api/errors'
import {
  JourneyLayout,
  JourneyShell,
  JourneySteps,
  Sheet,
  SheetSymbol,
  Wordmark,
  type GlyphName,
} from '@/shared/ui/Journey'
import { Alert, Button, Field } from '@/shared/ui/primitives'

import { stageFor } from './stage'
import { useAuthStore } from './store'

export function LoginScreen() {
  const { t } = useTranslation(['auth', 'common'])
  const setStage = useAuthStore((s) => s.setStage)
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')

  // IdP 가 없는 설치가 대부분이다. 실패해도 화면은 로컬 로그인으로 서야 한다 —
  // SSO 목록 하나 때문에 아무도 못 들어오면 안 된다.
  const providers = useQuery({
    queryKey: ['auth', 'sso-providers'],
    queryFn: () => authApi.ssoProviders(),
    retry: false,
    staleTime: 300_000,
  })

  const startSso = useMutation({
    // 종류에 따라 시작 경로가 갈린다. 여기서 찍으면 다른 종류의 IdP 버튼이
    // 조용히 아무 일도 하지 않는다.
    mutationFn: (provider: { id: string; kind: string }) =>
      provider.kind === 'saml'
        ? authApi.startSaml(provider.id)
        : authApi.startSso(provider.id),
    onSuccess: ({ authorization_url }) => {
      // 브라우저를 IdP 로 보낸다. 돌아올 자리는 서버가 정해 뒀다.
      window.location.assign(authorization_url)
    },
  })

  const login = useMutation({
    mutationFn: () => authApi.login(email, password),
    onSuccess: (tokens) => {
      // 등록과 확인을 갈라 보낸다. 뭉뚱그리면 아직 등록도 안 한 사람에게
      // 코드를 넣으라는 화면이 뜨고, 만들 수 없는 코드라 계정이 잠긴다.
      setStage(
        stageFor({
          required: tokens.mfa_required,
          enrollmentRequired: tokens.mfa_enrollment_required,
        }),
      )
    },
  })

  return (
    <AuthLayout title={t('auth:login.title')} subtitle={t('auth:login.subtitle')}>
      <form
        className="flex flex-col gap-5"
        onSubmit={(event) => {
          event.preventDefault()
          login.mutate()
        }}
      >
        {login.isError ? <Alert>{describeError(login.error)}</Alert> : null}

        <Field
          label={t('auth:login.email')}
          type="email"
          name="email"
          autoComplete="username"
          required
          value={email}
          onChange={(e) => { setEmail(e.target.value); }}
        />
        <Field
          label={t('auth:login.password')}
          type="password"
          name="password"
          autoComplete="current-password"
          required
          value={password}
          onChange={(e) => { setPassword(e.target.value); }}
        />
        <Button type="submit" size="lg" className="mt-1 w-full" loading={login.isPending}>
          {login.isPending ? t('auth:login.submitting') : t('auth:login.submit')}
        </Button>
      </form>

      {(providers.data ?? []).length > 0 ? (
        <div className="mt-6 flex flex-col gap-2">
          {/* 가운데 "or" 글자 하나가 허공에 떠 있었다. 선을 그어야 그것이
              **갈림길**이라는 것이 보인다. */}
          <p className="flex items-center gap-3 text-xs text-subtle">
            <span aria-hidden="true" className="h-px flex-1 bg-border" />
            {t('auth:sso.divider')}
            <span aria-hidden="true" className="h-px flex-1 bg-border" />
          </p>
          {startSso.isError ? <Alert>{describeError(startSso.error)}</Alert> : null}
          {(providers.data ?? []).map((provider) => (
            <Button
              key={provider.id}
              variant="secondary"
              size="lg"
              className="w-full"
              loading={startSso.isPending}
              onClick={() => { startSso.mutate({ id: provider.id, kind: provider.kind }) }}
            >
              {t('auth:sso.continueWith', { name: provider.name })}
            </Button>
          ))}
        </div>
      ) : null}
    </AuthLayout>
  )
}

/**
 * 로그인·MFA·초대 수락·만족도 조사가 함께 쓰는 바깥틀.
 *
 * `steps` 는 **단계가 확실할 때만** 준다. 로그인 화면에는 없다 — 이 사람이
 * 2단계 인증을 거칠지는 비밀번호를 확인한 뒤에야 안다.
 *
 * `intro` 를 끄는 자리는 만족도 조사다. 고객에게 이 제품이 무엇인지 소개할
 * 이유가 없다.
 */
export function AuthLayout({
  title,
  subtitle,
  steps,
  symbol,
  intro = true,
  children,
}: {
  title: string
  subtitle?: string
  steps?: { labels: readonly string[]; current: number }
  symbol?: GlyphName
  intro?: boolean
  children: React.ReactNode
}) {
  const { t } = useTranslation('auth')
  return (
    <JourneyShell
      brand={
        <span className="flex items-center gap-2.5">
          <BrandMark />
          <Wordmark>Ieum</Wordmark>
        </span>
      }
      label={intro ? t('auth:intro.label') : null}
      footer={intro ? t('auth:intro.footer') : null}
    >
      <main>
        <JourneyLayout intro={intro ? <Intro /> : null}>
          {steps ? <JourneySteps steps={steps.labels} current={steps.current} /> : null}
          <Sheet>
            {symbol ? <SheetSymbol name={symbol} /> : null}
            <h1 className="text-2xl font-bold tracking-tighter text-fg sm:text-[1.75rem] sm:leading-10">
              {title}
            </h1>
            {subtitle ? <p className="mt-2.5 text-sm text-muted">{subtitle}</p> : null}
            <div className="mt-7">{children}</div>
          </Sheet>
        </JourneyLayout>
      </main>
    </JourneyShell>
  )
}

/**
 * 왼쪽 안내. **제목 태그를 쓰지 않는다** — 이 화면의 제목은 카드 안의 하나이고,
 * 낭독기로 제목을 훑는 사람이 소개 글을 먼저 만나면 안 된다. 좁은 화면에서는
 * 통째로 접는다.
 */
function Intro() {
  const { t } = useTranslation(['auth', 'common'])
  const parts = [
    { icon: 'issues', title: t('common:nav.issues'), body: t('auth:intro.issues') },
    { icon: 'wiki', title: t('common:nav.wiki'), body: t('auth:intro.wiki') },
    { icon: 'desk', title: t('common:nav.desk'), body: t('auth:intro.desk') },
  ]
  return (
    <div className="hidden pt-10 lg:block">
      <p className="text-xs font-semibold text-accent">{t('auth:intro.eyebrow')}</p>
      <p className="mt-4 whitespace-pre-line text-[2.375rem] font-bold leading-[1.4] tracking-tighter text-fg">
        {t('auth:intro.title')}
      </p>
      <p className="mt-5 max-w-md text-base leading-7 text-muted">{t('auth:intro.body')}</p>
      <ul className="mt-9 max-w-md border-t border-border">
        {parts.map((part) => (
          <li key={part.icon} className="flex items-center gap-3.5 border-b border-border py-4">
            <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-accent-soft text-accent">
              <NavIcon name={part.icon} />
            </span>
            <span className="min-w-0">
              <span className="block text-sm font-semibold text-fg">{part.title}</span>
              <span className="block text-xs text-muted">{part.body}</span>
            </span>
          </li>
        ))}
      </ul>
    </div>
  )
}
