import type { Config } from 'tailwindcss'

/**
 * 디자인 토큰. 색은 CSS 변수로 두고 라이트/다크를 한곳에서 바꾼다.
 * Atlassian 의 팔레트·아이콘·상표는 쓰지 않는다 (D-43).
 */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  /**
   * 소스에 글자로 없는 클래스. Tailwind 는 `@layer components` 의 규칙도
   * 쓰이지 않으면 걷어내는데, 강조 상자의 톤은 **문서 본문**에서 온다
   * (`:::warning` 이라고 쓴 사람이 정한다) — 스캐너가 볼 수 있는 자리가
   * 아예 없다. 안 적어 두면 띠 색이 전부 회색으로 나온다(실제로 그랬다).
   */
  safelist: [
    'ieum-admonition-info',
    'ieum-admonition-note',
    'ieum-admonition-tip',
    'ieum-admonition-warning',
    'ieum-admonition-danger',
  ],
  darkMode: ['class', '[data-theme="dark"]'],
  theme: {
    extend: {
      colors: {
        bg: 'rgb(var(--ieum-bg) / <alpha-value>)',
        surface: 'rgb(var(--ieum-surface) / <alpha-value>)',
        'surface-raised': 'rgb(var(--ieum-surface-raised) / <alpha-value>)',
        sunken: 'rgb(var(--ieum-sunken) / <alpha-value>)',
        border: 'rgb(var(--ieum-border) / <alpha-value>)',
        'border-strong': 'rgb(var(--ieum-border-strong) / <alpha-value>)',
        fg: 'rgb(var(--ieum-fg) / <alpha-value>)',
        muted: 'rgb(var(--ieum-muted) / <alpha-value>)',
        subtle: 'rgb(var(--ieum-subtle) / <alpha-value>)',
        accent: 'rgb(var(--ieum-accent) / <alpha-value>)',
        'accent-fg': 'rgb(var(--ieum-accent-fg) / <alpha-value>)',
        'accent-soft': 'rgb(var(--ieum-accent-soft) / <alpha-value>)',
        'accent-mark': 'rgb(var(--ieum-accent-mark) / <alpha-value>)',
        danger: 'rgb(var(--ieum-danger) / <alpha-value>)',
        'danger-fg': 'rgb(var(--ieum-danger-fg) / <alpha-value>)',
        'danger-soft': 'rgb(var(--ieum-danger-soft) / <alpha-value>)',
        warning: 'rgb(var(--ieum-warning) / <alpha-value>)',
        'warning-soft': 'rgb(var(--ieum-warning-soft) / <alpha-value>)',
        success: 'rgb(var(--ieum-success) / <alpha-value>)',
        'success-soft': 'rgb(var(--ieum-success-soft) / <alpha-value>)',
        progress: 'rgb(var(--ieum-progress) / <alpha-value>)',
        'progress-soft': 'rgb(var(--ieum-progress-soft) / <alpha-value>)',
        sidebar: 'rgb(var(--ieum-sidebar) / <alpha-value>)',
        'sidebar-fg': 'rgb(var(--ieum-sidebar-fg) / <alpha-value>)',
        'sidebar-muted': 'rgb(var(--ieum-sidebar-muted) / <alpha-value>)',
        'sidebar-hover': 'rgb(var(--ieum-sidebar-hover) / <alpha-value>)',
        'sidebar-active': 'rgb(var(--ieum-sidebar-active) / <alpha-value>)',
        'sidebar-border': 'rgb(var(--ieum-sidebar-border) / <alpha-value>)',
      },
      /**
       * **부르는 이름과 싣는 이름이 같아야 한다.** 전에는 `Pretendard` 와
       * `Inter` 를 적어 두고 **둘 다 안 실었다.** 그래서 늘 `system-ui` 로
       * 떨어졌고, 한글이 무엇으로 찍히는지는 보는 사람의 기계가 정했다.
       *
       * 이제 `Pretendard Variable` 은 우리가 함께 배포한다
       * (`src/styles/pretendard.css`). 뒤는 **못 받았을 때의 사다리**다:
       * 폰트가 안 왔거나 조각이 늦을 때 한글이 중국어 폰트로 찍히지 않도록
       * 플랫폼별 한글 글꼴을 이름으로 적는다 — `system-ui` 하나만 두면
       * 리눅스에서 문泉驛(WenQuanYi)이 잡히고 한글이 뭉개진다(실제로 그랬다).
       */
      fontFamily: {
        sans: [
          'Pretendard Variable',
          'Pretendard',
          '-apple-system',
          'BlinkMacSystemFont',
          'system-ui',
          'Apple SD Gothic Neo',
          'Malgun Gothic',
          'Noto Sans KR',
          'Noto Sans CJK KR',
          'sans-serif',
        ],
        // 코드는 라틴이 정본이지만, 주석에 한글이 섞인다. 고정폭 뒤에도
        // 한글 사다리를 둔다 — 없으면 그 줄만 다른 폰트로 튄다.
        mono: [
          'ui-monospace',
          'SFMono-Regular',
          'Menlo',
          'Consolas',
          'monospace',
          'Pretendard Variable',
          'Apple SD Gothic Neo',
          'Malgun Gothic',
        ],
      },
      /**
       * 글자 크기 단계. 전에는 사실상 14px 하나였고, 제목은 굵기만 달랐다 —
       * 그래서 화면에 들어왔을 때 **무엇부터 읽어야 하는지**가 없었다.
       * 큰 글자는 자간을 좁혀야 뭉치지 않는다.
       */
      fontSize: {
        '2xs': ['0.6875rem', { lineHeight: '1rem', letterSpacing: '0.02em' }],
        xs: ['0.75rem', { lineHeight: '1.125rem' }],
        sm: ['0.875rem', { lineHeight: '1.375rem' }],
        base: ['0.9375rem', { lineHeight: '1.5rem' }],
        md: ['1rem', { lineHeight: '1.5rem' }],
        lg: ['1.0625rem', { lineHeight: '1.625rem', letterSpacing: '-0.006em' }],
        xl: ['1.25rem', { lineHeight: '1.75rem', letterSpacing: '-0.012em' }],
        '2xl': ['1.5rem', { lineHeight: '2rem', letterSpacing: '-0.018em' }],
        '3xl': ['1.875rem', { lineHeight: '2.25rem', letterSpacing: '-0.022em' }],
      },
      /**
       * 모서리는 **크기에 맞춰** 커진다. 단추·칸은 10px, 카드는 18px, 로그인처럼
       * 한 장짜리 화면은 24px. 셋이 같으면 큰 카드는 각져 보이고 작은 단추는
       * 알약이 된다.
       */
      borderRadius: { md: '0.625rem', lg: '0.875rem', card: '1.125rem', sheet: '1.5rem' },
      letterSpacing: { tight: '-0.035em', tighter: '-0.05em' },
      boxShadow: {
        raised: 'var(--ieum-shadow-raised)',
        overlay: 'var(--ieum-shadow-overlay)',
      },
    },
  },
  plugins: [],
} satisfies Config
