"""Касания «Возврата клиентов»: кто начал круг, с какого момента считать, сколько ушло.

Revision ID: 0005_campaign_winback
Revises: 0004_campaign_send_attempt
Create Date: 2026-11-26

На Railway колонки добавляет ``app/storage/upgrade.py`` при запуске; ревизия — для тех,
кто накатывает базу через ``make migrate``. Идемпотентна, как и прежние.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0005_campaign_winback"
down_revision: Union[str, None] = "0004_campaign_send_attempt"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TS = sa.DateTime(timezone=True)

_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column("started_by", sa.Text(), nullable=True),
    sa.Column("winback_since", TS, nullable=True),
    sa.Column("winback_step", sa.Integer(), nullable=True),
    sa.Column("winback_last_at", TS, nullable=True),
)


def upgrade() -> None:
    present: set[str] = set()
    if not context.is_offline_mode():
        present = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("campaign_contact")}
    for column in _COLUMNS:
        if column.name not in present:
            op.add_column("campaign_contact", column.copy())


def downgrade() -> None:
    for column in reversed(_COLUMNS):
        op.drop_column("campaign_contact", column.name)
