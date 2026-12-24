"""журнал проверенных hunk'ов: таблица reviewed_hunks

Повторное ревью после push отправляет модели только непроверенное (change
`incremental-review`): журнал запоминает показанные ей hunk'и по пути, дайджесту
hunk'а и дайджесту конфигурации. Права роли приложения дают DEFAULT PRIVILEGES
ревизии 0023.

Таблица новая, старый код её не читает и не пишет. Внешние ключи берут короткую
блокировку SHARE ROW EXCLUSIVE на `merge_requests` и `review_runs`.

Откат удаляет таблицу и тип: следующий прогон ревьюит весь PR diff.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-24 12:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# Идентификаторы ревизии, используются Alembic.
revision: str = '0024'
down_revision: str | Sequence[str] | None = '0023'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RECHECK_REASON = postgresql.ENUM(
    "rules_unavailable", "rules_budget", "finding", "rejected", name="recheck_reason", create_type=False
)


def upgrade() -> None:
    """Тип причины перепроверки и таблица журнала."""
    _RECHECK_REASON.create(op.get_bind())
    op.create_table(
        "reviewed_hunks",
        sa.Column("merge_request_id", sa.Uuid(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("hunk_digest", sa.String(length=64), nullable=False),
        sa.Column("config_digest", sa.String(length=64), nullable=False),
        sa.Column("positions", postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column("recheck_reason", _RECHECK_REASON, nullable=True),
        sa.Column("review_run_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["merge_request_id"], ["merge_requests.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["review_run_id"], ["review_runs.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "merge_request_id", "path", "hunk_digest", "config_digest", name="uq_reviewed_hunks_key"
        ),
    )


def downgrade() -> None:
    """Удалить таблицу и тип."""
    op.drop_table("reviewed_hunks")
    _RECHECK_REASON.drop(op.get_bind())
