"""Alert information: the Flag table (operator 2026-12-02).

Revision ID: c9299081d0e0
Revises: f7a8b9c0d1e2
Create Date: 2026-12-02

Alert information (allergies and medical alerts) is changed in ONE place,
every change logged; eps and the patient/alert cards derive from it.
AllergyIntolerance already has its tables. This adds `flag` and
`flag_history` and makes the history append-only like every other type
(history_guard).

The tables are created from the ORM model so they cannot drift from it:
Flag's spec in app/models/resources.py is the common columns plus `status`
and `category`, the same build every other type has.
"""
from alembic import op
import sqlalchemy as sa

revision = "c9299081d0e0"
down_revision = "f7a8b9c0d1e2"
branch_labels = None
depends_on = None


def upgrade():
    from app.models.resources import live_model, history_model
    from app.models.history_guard import ddl_for
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for model in (live_model("Flag"), history_model("Flag")):
        if model.__tablename__ not in existing:
            model.__table__.create(bind)
    for stmt in ddl_for("flag_history", bind.dialect.name):
        op.execute(sa.text(stmt))


def downgrade():
    """Drops the alert tables -- take a pg_dump first."""
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(sa.text("DROP TRIGGER IF EXISTS flag_history_append_only_trg ON flag_history"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS flag_history_append_only()"))
    elif dialect == "sqlite":
        op.execute(sa.text("DROP TRIGGER IF EXISTS flag_history_no_update"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS flag_history_no_delete"))
    op.drop_table("flag_history")
    op.drop_table("flag")
