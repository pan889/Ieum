"""role_assignment 의 유일 제약이 전역 할당도 보게 한다

전역 할당은 `scope_id` 가 비어 있다. Postgres 는 기본으로 NULL 끼리 서로 다르다고
보므로 `uq_role_assignment_unique` 가 전역 할당에는 걸리지 않았다. 같은 사람에게
같은 전역 역할이 두 번 들어갔고, 화면에서 하나를 회수해도 권한이 남았다.

**겹친 행을 먼저 정리한다.** 가장 먼저 준 것 하나만 남긴다 — 누구에게서도 권한을
빼지 않는다(남은 하나가 같은 권한을 준다). 회수하다 하나가 남은 사람은 이
마이그레이션이 알아볼 수 없다. 관리 화면에서 전역 할당을 한 번 훑어야 한다.

Revision ID: a41c7e90d2b6
Revises: 3dfcf757dd4a
Create Date: 2026-12-29 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a41c7e90d2b6"
down_revision: str | None = "3dfcf757dd4a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "uq_role_assignment_unique"
COLUMNS = ["role_id", "scope_kind", "scope_id", "principal_kind", "principal_id"]


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            DELETE FROM role_assignment AS extra
             USING role_assignment AS kept
             WHERE extra.role_id = kept.role_id
               AND extra.scope_kind = kept.scope_kind
               AND extra.scope_id IS NOT DISTINCT FROM kept.scope_id
               AND extra.principal_kind = kept.principal_kind
               AND extra.principal_id = kept.principal_id
               AND (kept.created_at, kept.id) < (extra.created_at, extra.id)
            """
        )
    )
    op.drop_constraint(op.f(NAME), "role_assignment", type_="unique")
    op.create_unique_constraint(
        op.f(NAME), "role_assignment", COLUMNS, postgresql_nulls_not_distinct=True
    )


def downgrade() -> None:
    op.drop_constraint(op.f(NAME), "role_assignment", type_="unique")
    op.create_unique_constraint(op.f(NAME), "role_assignment", COLUMNS)
