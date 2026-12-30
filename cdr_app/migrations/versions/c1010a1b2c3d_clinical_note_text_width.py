"""Clinical Note v1.0 (T-0013): value_string holds 1024 characters.

`observation.value_string` and its history twin were VARCHAR(512), so Postgres
would refuse a note of 513..1024 characters. Widening a VARCHAR is a catalogue
change in Postgres: no table is rewritten. SQLite does not enforce the length
and is left alone.

The downgrade refuses to run while a longer value is stored: it would have to
cut a medical record.

Revision ID: c1010a1b2c3d
Revises: 5f1c2a9d7e3b
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa

revision = "c1010a1b2c3d"
down_revision = "5f1c2a9d7e3b"
branch_labels = None
depends_on = None

TABLES = ("observation", "observation_history")
OLD, NEW = 512, 1024


def _tables(bind):
    existing = set(sa.inspect(bind).get_table_names())
    return [t for t in TABLES if t in existing]


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        return
    for table in _tables(bind):
        op.alter_column(table, "value_string", existing_type=sa.String(OLD),
                        type_=sa.String(NEW), existing_nullable=True)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        return
    tables = _tables(bind)
    for table in tables:
        column = sa.column("value_string", sa.String)
        n = bind.execute(
            sa.select(sa.func.count()).select_from(sa.table(table, column))
            .where(sa.func.char_length(column) > OLD)).scalar()
        if n:
            raise RuntimeError(f"{table} holds {n} values longer than {OLD} "
                               "characters; the downgrade would cut them")
    for table in tables:
        op.alter_column(table, "value_string", existing_type=sa.String(NEW),
                        type_=sa.String(OLD), existing_nullable=True)
