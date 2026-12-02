"""Patient summary: the Immunization and DeviceUsage tables (operator 2026-12-02).

Revision ID: 3e8b1d6fa47c
Revises: c9299081d0e0
Create Date: 2026-12-02

The patient summary's entries are entered on eps.pdhc's "Ändra" page and
stored in ONE place, the CDR, every change a logged version. Flag,
AllergyIntolerance, MedicationStatement and Procedure already have their
tables. This adds `immunization` / `immunization_history` and
`device_usage` / `device_usage_history` (FHIR R5 DeviceUsage, NOT R4's
DeviceUseStatement) and makes both histories append-only like every other
type (history_guard).

The tables are created from the ORM model so they cannot drift from it: each
spec in app/models/resources.py is the common columns plus `status`.
"""
from alembic import op
import sqlalchemy as sa

revision = "3e8b1d6fa47c"
down_revision = "c9299081d0e0"
branch_labels = None
depends_on = None

_TYPES = (("Immunization", "immunization"), ("DeviceUsage", "device_usage"))


def upgrade():
    from app.models.resources import live_model, history_model
    from app.models.history_guard import ddl_for
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for rtype, table in _TYPES:
        for model in (live_model(rtype), history_model(rtype)):
            if model.__tablename__ not in existing:
                model.__table__.create(bind)
        for stmt in ddl_for(f"{table}_history", bind.dialect.name):
            op.execute(sa.text(stmt))


def downgrade():
    """Drops the two summary tables -- take a pg_dump first."""
    dialect = op.get_bind().dialect.name
    for _rtype, table in _TYPES:
        h = f"{table}_history"
        if dialect == "postgresql":
            op.execute(sa.text(f"DROP TRIGGER IF EXISTS {h}_append_only_trg ON {h}"))
            op.execute(sa.text(f"DROP FUNCTION IF EXISTS {h}_append_only()"))
        elif dialect == "sqlite":
            op.execute(sa.text(f"DROP TRIGGER IF EXISTS {h}_no_update"))
            op.execute(sa.text(f"DROP TRIGGER IF EXISTS {h}_no_delete"))
        op.drop_table(h)
        op.drop_table(table)
