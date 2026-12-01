"""Track form submissions to prevent duplicate inserts.

Revision ID: 20261114_form_submission
Revises: 20260525_whatsapp_optin
"""

from alembic import op
import sqlalchemy as sa


revision = "20261114_form_submission"
down_revision = "20260525_whatsapp_optin"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "form_submission",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("endpoint", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade():
    op.drop_table("form_submission")
