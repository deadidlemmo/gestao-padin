"""Add institutional requests without changing existing point records."""

from alembic import op
import sqlalchemy as sa


revision = "20261201_just_ponto"
down_revision = "20261114_form_submission"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "justificativa_ponto",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("motivo", sa.String(32), nullable=False),
        sa.Column("descricao", sa.String(180)),
        sa.Column("data", sa.Date(), nullable=False),
        sa.Column("data_fim", sa.Date()),
        sa.Column("hora_inicio", sa.Time(), nullable=False),
        sa.Column("hora_fim", sa.Time(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("conferido", sa.Boolean(), nullable=False),
        sa.Column("solicitado_em", sa.DateTime(), nullable=False),
        sa.Column("decidido_em", sa.DateTime()),
        sa.Column("decidido_por_id", sa.Integer(), sa.ForeignKey("user.id")),
        sa.CheckConstraint("status IN ('em_espera', 'deferido', 'indeferido')", name="ck_just_ponto_status"),
        sa.CheckConstraint("data_fim IS NULL OR data_fim >= data", name="ck_just_ponto_periodo"),
        sa.CheckConstraint("hora_fim > hora_inicio", name="ck_just_ponto_horario"),
    )
    for coluna in ("user_id", "status", "data"):
        op.create_index(f"ix_justificativa_ponto_{coluna}", "justificativa_ponto", [coluna])


def downgrade():
    op.drop_table("justificativa_ponto")
