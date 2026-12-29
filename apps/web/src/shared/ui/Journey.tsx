/**
 * **한 번에 하나만 묻는 화면**의 틀 — 로그인, 2단계 인증, 초대, 고객 포털.
 *
 * 업무 화면(앱 셸)과 다른 규칙을 쓴다. 저쪽은 하루 종일 여는 사람을 위해
 * 촘촘하고, 이쪽은 어쩌다 한 번 여는 사람을 위해 넉넉하다.
 *
 * - **왼쪽은 안내, 오른쪽은 할 일.** 넓은 화면에서 카드 하나만 가운데 떠
 *   있으면 여기가 어디인지 말해 주는 것이 없다. 좁은 화면에서는 안내를 접고
 *   할 일만 남긴다 — 휴대폰에서는 첫 화면에 입력 칸이 보여야 한다.
 * - **어디까지 왔는지 보인다.** 단계가 있는 일은 카드 위에 단계를 적는다.
 * - 칸과 단추 크기는 `.ieum-roomy`(tokens.css) 가 틀에서 한 번 정한다.
 */

import clsx from 'clsx'
import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

export function JourneyShell({
  brand,
  label,
  aside,
  footer,
  children,
}: {
  brand: ReactNode
  label?: ReactNode
  aside?: ReactNode
  footer?: ReactNode
  children: ReactNode
}) {
  return (
    <div className="ieum-roomy flex min-h-dvh flex-col bg-bg">
      <div className="mx-auto flex w-full max-w-[65rem] flex-1 flex-col px-5 sm:px-8">
        <header className="flex flex-wrap items-center gap-x-3.5 gap-y-1 py-6 lg:py-7">
          {brand}
          {label ? (
            <span className="border-l border-border-strong pl-3.5 text-xs text-muted">{label}</span>
          ) : null}
          {aside ? <div className="ml-auto text-sm text-muted">{aside}</div> : null}
        </header>
        {children}
        {footer ? (
          <footer className="mt-auto flex justify-center gap-3 py-7 text-xs text-muted">
            {footer}
          </footer>
        ) : null}
      </div>
    </div>
  )
}

/**
 * 이름 뒤에 점 하나. 로고 그림이 없는 자리(고객 포털은 설치한 조직의 이름을
 * 쓴다)에서도 같은 제품으로 보이게 하는 유일한 표시다.
 */
export function Wordmark({ children }: { children: ReactNode }) {
  return (
    <span className="text-xl font-extrabold tracking-tighter text-fg">
      {children}
      <span
        aria-hidden="true"
        className="ml-0.5 inline-block size-[0.3125rem] rounded-full bg-accent-mark"
      />
    </span>
  )
}

/** 안내 한 칸 + 할 일 한 칸. 안내가 없으면 할 일을 가운데 세운다. */
export function JourneyLayout({ intro, children }: { intro?: ReactNode; children: ReactNode }) {
  return (
    <div
      className={clsx(
        'pb-4',
        intro
          ? 'grid items-start gap-8 lg:grid-cols-[minmax(0,1fr)_minmax(0,29rem)] lg:gap-16 lg:pt-6'
          : 'mx-auto flex w-full max-w-[29rem] flex-col lg:pt-6',
      )}
    >
      {intro}
      <div className="flex min-w-0 flex-col gap-5">{children}</div>
    </div>
  )
}

/** 할 일이 담기는 흰 카드 한 장. */
export function Sheet({ className, children }: { className?: string; children: ReactNode }) {
  return (
    <div
      className={clsx(
        'rounded-sheet border border-border bg-surface px-6 py-7 shadow-raised sm:p-9',
        className,
      )}
    >
      {children}
    </div>
  )
}

/**
 * 진행 단계.
 *
 * 색만으로 "여기" 를 말하지 않는다. 지난 단계는 숫자 대신 체크이고, 지금
 * 단계는 낭독기에 `aria-current` 로 나간다. 지난 단계는 눈으로는 체크지만
 * 낭독기에는 그림이라 "끝남" 을 글자로 함께 싣는다.
 */
export function JourneySteps({ steps, current }: { steps: readonly string[]; current: number }) {
  const { t } = useTranslation('common')
  return (
    <ol
      aria-label={t('common:steps.label')}
      className="flex flex-wrap items-center gap-x-3 gap-y-2 px-1 text-xs"
    >
      {steps.map((step, index) => {
        const done = index < current
        const now = index === current
        return (
          <li
            key={step}
            aria-current={now ? 'step' : undefined}
            className={clsx(
              'flex items-center gap-2 whitespace-nowrap',
              done || now ? 'font-semibold text-accent' : 'text-muted',
            )}
          >
            {index > 0 ? <span aria-hidden="true" className="h-px w-4 bg-border-strong" /> : null}
            <span
              aria-hidden="true"
              className={clsx(
                'grid size-6 place-items-center rounded-full text-2xs font-semibold',
                now ? 'bg-accent text-accent-fg' : done ? 'bg-accent-soft' : 'bg-sunken',
              )}
            >
              {done ? <Glyph name="check" className="size-3.5" /> : index + 1}
            </span>
            {step}
            {done ? <span className="sr-only"> {t('common:steps.done')}</span> : null}
          </li>
        )
      })}
    </ol>
  )
}

/** 카드 맨 위의 그림 한 칸. 끝났다·잠겼다 처럼 화면의 뜻을 먼저 말한다. */
export function SheetSymbol({ name }: { name: GlyphName }) {
  return (
    <span className="mb-5 grid size-14 place-items-center rounded-[1.25rem] bg-accent-soft text-accent">
      <Glyph name={name} className="size-7" />
    </span>
  )
}

const GLYPHS = {
  check: 'm6 12.5 4 4 8-9',
  back: 'M19 12H5m6-6-6 6 6 6',
  next: 'm9 6 6 6-6 6',
  request: 'M20 15a2 2 0 0 1-2 2H9l-4 4V6a2 2 0 0 1 2-2h11a2 2 0 0 1 2 2v9ZM9 9h7M9 13h4',
  shield: 'M12 3 5 6v5c0 4.6 2.9 8.4 7 10 4.1-1.6 7-5.4 7-10V6l-7-3Zm-3 9 2 2 4-4',
} as const

export type GlyphName = keyof typeof GLYPHS

export function Glyph({ name, className = 'size-5' }: { name: GlyphName; className?: string }) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      className={clsx('shrink-0', className)}
      fill="none"
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d={GLYPHS[name]} />
    </svg>
  )
}
