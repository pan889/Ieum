/**
 * 요청 폼 편집기.
 *
 * **매핑을 손으로 적게 하지 않는다.** 서버는 "모든 비예약 필드에 매핑이
 * 있어야 한다" 를 강제하는데, 그것을 자유 입력으로 두면 오타 하나로 저장이
 * 거절되고 사람은 왜인지 모른다. 그래서 이 프로젝트·유형에 실제로 있는
 * 커스텀 필드만 선택 상자에 올린다.
 *
 * `user`·`version` 종류는 후보에서 **뺀다.** 선택지가 내부 데이터(사람 목록,
 * 릴리스 목록)라 고객에게 펼쳐 보일 수 없고, 서버도 그 매핑을 거절한다
 * (`desk.field_kind_not_on_forms`). 여기서 올려 두면 저장 버튼이 이유 없이
 * 실패하는 것처럼 보인다.
 *
 * **이슈 유형은 만들 때만 정한다.** 갈아 끼우면 그 유형에 뜨는 커스텀 필드가
 * 달라져 매핑이 통째로 무의미해지고, 이미 만들어진 티켓과 새 티켓이 서로 다른
 * 워크플로우를 탄다. 편집 폼에 그것이 없고, 왜 없는지 적어 둔다.
 */

import { useMutation, useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'

import type { FormFieldSpec, Portal, RequestType } from '@ieum/api-client'

import { deskApi, fieldsApi, issuesApi } from '@/shared/api'
import { describeError } from '@/shared/api/errors'
import { Alert, Badge, Button, Card, Field, Select } from '@/shared/ui/primitives'

import { ApprovalRule } from './ApprovalRule'

/** 서버의 `FORBIDDEN_FORM_KINDS` 와 같아야 한다. */
const NOT_ON_FORMS = ['user', 'version']

/** 서버의 `RESERVED_FORM_KEYS`. 이슈 자신의 칸으로 가므로 매핑이 없다. */
const RESERVED = ['summary', 'description']

interface Draft {
  name: string
  issue_type_id: string
  description: string
  /** 고객이 제목을 적는 동안 추천할 지식베이스 스페이스 (C8). 빈 문자열이면 안 건다. */
  kb_space_id: string
  fields: (FormFieldSpec & { mapsTo: string })[]
}

function emptyDraft(): Draft {
  return {
    name: '',
    issue_type_id: '',
    description: '',
    kb_space_id: '',
    // 요약은 서버가 요구한다. 없으면 저장이 거절되므로 처음부터 넣어 둔다 —
    // "왜 저장이 안 되나" 를 겪게 할 이유가 없다.
    fields: [
      { key: 'summary', label: '', required: true, mapsTo: '' },
      { key: 'description', label: '', required: false, mapsTo: '' },
    ],
  }
}

export function RequestTypes({
  portal,
  onChanged,
}: {
  portal: Portal
  onChanged: () => void
}) {
  const { t } = useTranslation(['desk', 'common'])
  const [adding, setAdding] = useState(false)
  const [draft, setDraft] = useState<Draft>(emptyDraft)

  const types = useQuery({
    queryKey: ['portals', portal.id, 'request-types'],
    queryFn: () => deskApi.listRequestTypes(portal.id),
  })
  const kbSpaces = useQuery({
    queryKey: ['desk', 'kb-spaces'],
    queryFn: () => deskApi.listKbSpaces(),
  })
  const issueTypes = useQuery({
    queryKey: ['issues', 'types', portal.project_id],
    queryFn: () => issuesApi.types(portal.project_id),
  })
  // 커스텀 필드 정의는 전역 목록을 받아 이 프로젝트·유형에 뜨는 것만 남긴다.
  // 서버가 이미 그렇게 걸러 주는 조회가 있지만 그건 `issue.view` 를 요구하고,
  // 이 화면의 권한은 `desk.portal.manage` 다.
  //
  // **폼을 열 때만 묻는다.** 이 목록은 새 요청 유형을 만드는 폼의 매핑
  // 선택지로만 쓰인다. 그런데 그 조회는 `issue.field.manage`(전역 +
  // step-up)를 요구하므로, 2FA 없이 들어온 관리자가 이 칸을 펼치기만 해도
  // 콘솔에 403 이 찍혔다 — 승인 스펙이 콘솔을 검사하면서 드러났다. 안 쓰는
  // 조회를 안 하는 것이 먼저다.
  const definitions = useQuery({
    queryKey: ['fields'],
    queryFn: () => fieldsApi.list(),
    enabled: adding,
  })

  const candidates = (definitions.data ?? []).filter((definition) => {
    if (NOT_ON_FORMS.includes(definition.kind)) return false
    if (definition.project_id && definition.project_id !== portal.project_id) return false
    if (
      definition.issue_type_id &&
      draft.issue_type_id &&
      definition.issue_type_id !== draft.issue_type_id
    ) {
      return false
    }
    return true
  })

  const linkKb = useMutation({
    mutationFn: ({ id, spaceId }: { id: string; spaceId: string }) =>
      // **빈 값은 "끊는다" 로 보낸다.** 서버에서 `null` 은 "안 건드린다" 다.
      deskApi.updateRequestType(
        id,
        spaceId ? { kb_space_id: spaceId } : { clear_kb_space: true },
      ),
    onSuccess: async () => {
      await types.refetch()
    },
  })

  const create = useMutation({
    mutationFn: () =>
      deskApi.createRequestType(portal.id, {
        issue_type_id: draft.issue_type_id,
        name: draft.name,
        ...(draft.description ? { description: draft.description } : {}),
        form_schema: {
          fields: draft.fields.map((field) => ({
            key: field.key,
            label: field.label,
            required: field.required ?? false,
          })),
        },
        field_mapping: Object.fromEntries(
          draft.fields
            .filter((field) => !RESERVED.includes(field.key) && field.mapsTo)
            .map((field) => [field.key, field.mapsTo]),
        ),
        // 빈 값을 보내지 않는다. 서버는 `null` 을 "안 건드린다" 로 읽는다.
        ...(draft.kb_space_id ? { kb_space_id: draft.kb_space_id } : {}),
      }),
    onSuccess: async () => {
      setAdding(false)
      setDraft(emptyDraft())
      await types.refetch()
      onChanged()
    },
  })

  const toggle = useMutation({
    mutationFn: (row: RequestType) =>
      deskApi.updateRequestType(row.id, { is_enabled: !row.is_enabled }),
    onSuccess: async () => {
      await types.refetch()
    },
  })

  const rows = types.data ?? []
  const firstIssueType = issueTypes.data?.[0]?.id ?? ''

  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-baseline gap-3">
        <h2 className="text-sm font-semibold">{t('desk:requestTypes.title')}</h2>
        <p className="text-xs text-muted">{t('desk:requestTypes.description')}</p>
        <Button
          className="ml-auto shrink-0 text-xs"
          variant={adding ? 'ghost' : 'primary'}
          onClick={() => {
            setAdding(!adding)
            if (!adding) setDraft({ ...emptyDraft(), issue_type_id: firstIssueType })
          }}
        >
          {adding ? t('common:action.cancel') : t('desk:requestTypes.add')}
        </Button>
      </div>

      {types.isError ? <Alert>{describeError(types.error)}</Alert> : null}
      {create.isError ? <Alert>{describeError(create.error)}</Alert> : null}
      {toggle.isError ? <Alert>{describeError(toggle.error)}</Alert> : null}
      {linkKb.isError ? <Alert>{describeError(linkKb.error)}</Alert> : null}

      {adding ? (
        <Card>
          <form
            className="flex flex-col gap-3"
            onSubmit={(event) => {
              event.preventDefault()
              create.mutate()
            }}
          >
            {/*
              **못 읽었으면 그렇게 말한다.** 이 조회는 step-up 을 요구하고,
              실패하면 매핑 후보가 빈 목록이 된다 — 그러면 관리자는 "이
              프로젝트에는 커스텀 필드가 없다" 로 읽고 답 갈 곳 없는 폼을
              저장하려 한다.
            */}
            {definitions.isError ? <Alert>{describeError(definitions.error)}</Alert> : null}
            <div className="flex flex-wrap items-end gap-3">
              <Field
                label={t('desk:requestTypes.name')}
                required
                value={draft.name}
                onChange={(event) => { setDraft({ ...draft, name: event.target.value }) }}
              />
              <Select
                label={t('desk:requestTypes.issueType')}
                hint={t('desk:requestTypes.issueTypeFixed')}
                required
                value={draft.issue_type_id}
                onChange={(event) => { setDraft({ ...draft, issue_type_id: event.target.value }) }}
              >
                <option value="">{t('common:action.choose')}</option>
                {(issueTypes.data ?? []).map((type) => (
                  <option key={type.id} value={type.id}>
                    {type.name}
                  </option>
                ))}
              </Select>
              {/* 지식베이스 (C8). **`kb` 스페이스만 목록에 온다** — 서버가
                  나머지를 거절하므로 화면에 고를 수 있는 것만 보여야 한다. */}
              <Select
                label={t('desk:requestTypes.kbSpace')}
                hint={t('desk:requestTypes.kbSpaceHint')}
                value={draft.kb_space_id}
                onChange={(event) => { setDraft({ ...draft, kb_space_id: event.target.value }) }}
              >
                <option value="">{t('desk:requestTypes.noKbSpace')}</option>
                {(kbSpaces.data ?? []).map((space) => (
                  <option key={space.id} value={space.id}>
                    {space.key} · {space.name}
                  </option>
                ))}
              </Select>
            </div>

            <fieldset className="flex flex-col gap-2">
              <legend className="text-xs font-medium text-muted">
                {t('desk:requestTypes.fields')}
              </legend>
              {draft.fields.map((field, index) => {
                const reserved = RESERVED.includes(field.key)
                return (
                  <div
                    // 자리가 곧 키다. 값을 키에 넣으면 글자마다 줄이 새로
                    // 만들어져 입력 칸이 초점을 잃는다(`SlaScreen` 과 같다).
                    key={index}
                    className="flex flex-wrap items-end gap-2 rounded border border-border p-2"
                  >
                    <Field
                      label={t('desk:requestTypes.fieldKey')}
                      className="w-32"
                      required
                      readOnly={reserved}
                      value={field.key}
                      onChange={(event) => {
                        const next = [...draft.fields]
                        next[index] = { ...field, key: event.target.value }
                        setDraft({ ...draft, fields: next })
                      }}
                    />
                    <Field
                      label={t('desk:requestTypes.fieldLabel')}
                      required
                      value={field.label}
                      onChange={(event) => {
                        const next = [...draft.fields]
                        next[index] = { ...field, label: event.target.value }
                        setDraft({ ...draft, fields: next })
                      }}
                    />
                    {reserved ? (
                      <span className="pb-2 text-xs text-muted">
                        {t('desk:requestTypes.reserved')}
                      </span>
                    ) : (
                      <Select
                        label={t('desk:requestTypes.fieldMapping')}
                        hint={t('desk:requestTypes.fieldMappingHint')}
                        required
                        value={field.mapsTo}
                        onChange={(event) => {
                          const next = [...draft.fields]
                          next[index] = { ...field, mapsTo: event.target.value }
                          setDraft({ ...draft, fields: next })
                        }}
                      >
                        <option value="">{t('desk:requestTypes.unmapped')}</option>
                        {candidates.map((definition) => (
                          <option key={definition.key} value={definition.key}>
                            {definition.name} ({definition.kind})
                          </option>
                        ))}
                      </Select>
                    )}
                    {/* 표 줄 안이라 프리미티브의 세로 감싸개가 줄을 무너뜨린다.
                        힌트가 없으므로 라벨만 두르면 접근성 이름은 정확하다. */}
                    <label className="flex items-center gap-1 pb-2 text-xs">
                      <input
                        type="checkbox"
                        // 요약은 서버가 언제나 필수로 다룬다. 여기서 끌 수
                        // 있게 두면 화면과 서버가 어긋난다.
                        disabled={field.key === 'summary'}
                        checked={field.key === 'summary' || field.required === true}
                        onChange={(event) => {
                          const next = [...draft.fields]
                          next[index] = { ...field, required: event.target.checked }
                          setDraft({ ...draft, fields: next })
                        }}
                      />
                      {t('desk:requestTypes.fieldRequired')}
                    </label>
                    {reserved ? null : (
                      <Button
                        type="button"
                        variant="ghost"
                        className="pb-2 text-xs"
                        onClick={() => {
                          setDraft({
                            ...draft,
                            fields: draft.fields.filter((_, i) => i !== index),
                          })
                        }}
                      >
                        {t('desk:requestTypes.removeField')}
                      </Button>
                    )}
                  </div>
                )
              })}
              <Button
                type="button"
                variant="ghost"
                className="self-start text-xs"
                onClick={() => {
                  setDraft({
                    ...draft,
                    fields: [
                      ...draft.fields,
                      { key: '', label: '', required: false, mapsTo: '' },
                    ],
                  })
                }}
              >
                {t('desk:requestTypes.addField')}
              </Button>
            </fieldset>

            <Button type="submit" className="self-start" disabled={create.isPending}>
              {t('common:action.create')}
            </Button>
          </form>
        </Card>
      ) : null}

      {types.isSuccess && rows.length === 0 ? (
        <p className="text-sm text-muted">{t('desk:requestTypes.empty')}</p>
      ) : null}

      <ul className="flex flex-col gap-1">
        {rows.map((row) => (
          <li key={row.id} className="flex flex-wrap items-baseline gap-2 text-sm">
            <span className="font-medium">{row.name}</span>
            <span className="text-xs text-muted">{row.issue_type_name}</span>
            {row.is_enabled ? null : (
              <Badge tone="danger">{t('desk:requestTypes.disabled')}</Badge>
            )}
            <span className="text-xs text-muted">
              {t('desk:requestTypes.ticketCount', { count: row.ticket_count })}
            </span>
            {/* **줄에서 바로 고친다.** 만들 때만 걸 수 있게 두면, 폼을 먼저
                만들고 나중에 문서를 쓴 관리자는(그게 보통 순서다) 이 기능에
                영영 닿지 못한다. 요청 유형에 편집 폼이 없어서 이 한 칸만
                따로 낸다 — 폼 전체를 고치는 것은 다른 이야기다(유형을 갈아
                끼우면 매핑이 무의미해진다). */}
            <label className="flex items-center gap-1 text-xs text-muted">
              {t('desk:requestTypes.kbSpace')}
              <select
                className="rounded border border-border bg-surface px-1 py-0.5 text-xs"
                value={row.kb_space_id ?? ''}
                onChange={(event) => {
                  linkKb.mutate({ id: row.id, spaceId: event.target.value })
                }}
              >
                <option value="">{t('desk:requestTypes.noKbSpace')}</option>
                {(kbSpaces.data ?? []).map((space) => (
                  <option key={space.id} value={space.id}>
                    {space.key} · {space.name}
                  </option>
                ))}
              </select>
            </label>
            {/* 승인 규칙도 줄에서 고친다 (C12). 지식베이스와 같은 이유:
                요청 유형에 편집 폼이 없어서 이 칸만 따로 낸다. */}
            <ApprovalRule requestType={row} onChanged={() => { void types.refetch() }} />
            <Button
              className="ml-auto text-xs"
              variant="ghost"
              onClick={() => { toggle.mutate(row) }}
            >
              {row.is_enabled ? t('desk:requestTypes.disable') : t('desk:requestTypes.enable')}
            </Button>
          </li>
        ))}
      </ul>
    </div>
  )
}
