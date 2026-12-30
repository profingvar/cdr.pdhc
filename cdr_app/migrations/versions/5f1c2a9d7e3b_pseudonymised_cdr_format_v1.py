"""Common Pseudonymised CDR Format v1.0: three patient columns (Phase 1a).

Adds to `patient` and `patient_history` (docs/pseudonymised_cdr_format.md):

* birth_month       SmallInteger 1..12 (checked on write, not by the DB)
* consent_flags     JSON (JSONB on Postgres): the six-key consent block
* federation_token  String(128): HMAC-SHA256 hex for cross-region
                    deduplication; indexed on the live table only

Additive only: all three nullable with no default, so Postgres adds them as
metadata and rewrites no table. Existing rows read NULL, which for
consent_flags means "no recorded consent" (fail-closed). No back-fill: the
values come from mirror.pdhc, never from a guess here. The index on
federation_token is built over NULLs (a scan, no rewrite).

Idempotent in both directions, like e6f7a8b9c0d1.

Revision ID: 5f1c2a9d7e3b
Revises: 3e8b1d6fa47c
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "5f1c2a9d7e3b"
down_revision = "3e8b1d6fa47c"
branch_labels = None
depends_on = None

TABLES = ("patient", "patient_history")
INDEX = ("ix_patient_federation_token", "patient", "federation_token")


def _columns():
    return [
        sa.Column("birth_month", sa.SmallInteger(), nullable=True),
        sa.Column("consent_flags",
                  sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()),
                                         "postgresql"),
                  nullable=True),
        sa.Column("federation_token", sa.String(128), nullable=True),
    ]


def upgrade():
    insp = sa.inspect(op.get_bind())
    existing = set(insp.get_table_names())
    for table in TABLES:
        if table not in existing:
            continue
        have = {c["name"] for c in insp.get_columns(table)}
        for col in _columns():
            if col.name not in have:
                op.add_column(table, col)
    name, table, column = INDEX
    if table in existing and name not in {i["name"] for i in insp.get_indexes(table)}:
        op.create_index(name, table, [column])


def downgrade():
    insp = sa.inspect(op.get_bind())
    existing = set(insp.get_table_names())
    name, table, _ = INDEX
    if table in existing and name in {i["name"] for i in insp.get_indexes(table)}:
        op.drop_index(name, table_name=table)
    for table in TABLES:
        if table not in existing:
            continue
        have = {c["name"] for c in insp.get_columns(table)}
        for col in _columns():
            if col.name in have:
                op.drop_column(table, col.name)
