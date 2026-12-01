"""Allow date-only requests and persist automatic approval for missed punches."""

import sqlalchemy as sa
from alembic import op


revision = "20261201_just_ponto_simples"
down_revision = "20261201_just_ponto"
branch_labels = None
depends_on = None

_STATUS_CHECK = "ck_esquecimento_ponto_status"


def upgrade():
    op.add_column("esquecimento_ponto", sa.Column("status", sa.String(16), nullable=True))
    op.execute(
        "UPDATE esquecimento_ponto SET status = CASE WHEN "
        "hora_primeira_entrada IS NOT NULL OR hora_primeira_saida IS NOT NULL "
        "OR hora_segunda_entrada IS NOT NULL OR hora_segunda_saida IS NOT NULL "
        "THEN 'deferido' ELSE 'registrado' END WHERE status IS NULL"
    )
    with op.batch_alter_table("esquecimento_ponto") as batch:
        batch.alter_column("status", existing_type=sa.String(16), nullable=False, server_default="deferido")
        batch.create_check_constraint(_STATUS_CHECK, "status IN ('registrado', 'deferido')")

    with op.batch_alter_table("justificativa_ponto") as batch:
        batch.alter_column("hora_inicio", existing_type=sa.Time(), nullable=True)
        batch.alter_column("hora_fim", existing_type=sa.Time(), nullable=True)


def downgrade():
    # Não descarte nem preencha com valores fictícios as solicitações sem horário.
    bind = op.get_bind()
    if bind.execute(sa.text(
        "SELECT 1 FROM justificativa_ponto WHERE hora_inicio IS NULL OR hora_fim IS NULL LIMIT 1"
    )).first():
        raise RuntimeError("Existem justificativas sem horário. Use uma versão do código compatível com elas.")

    with op.batch_alter_table("justificativa_ponto") as batch:
        batch.alter_column("hora_inicio", existing_type=sa.Time(), nullable=False)
        batch.alter_column("hora_fim", existing_type=sa.Time(), nullable=False)
    with op.batch_alter_table("esquecimento_ponto") as batch:
        batch.drop_constraint(_STATUS_CHECK, type_="check")
        batch.drop_column("status")
