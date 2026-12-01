"""Run with a disposable PostgreSQL instance named jp-pg on an isolated network."""

import os
import re
import unittest
from datetime import date
from unittest.mock import patch
from urllib.parse import urlparse


url = urlparse(os.environ.get("DATABASE_URL", ""))
if os.environ.get("FOLGA_JUSTIFICATIVA_TESTS") != "1" or url.hostname != "jp-pg" or url.path != "/folga_just_test":
    raise unittest.SkipTest("Requires the isolated jp-pg/folga_just_test database.")

import app as system
from flask.testing import FlaskClient
from flask_migrate import downgrade, stamp, upgrade
from sqlalchemy import inspect, text


class JustificativasTests(unittest.TestCase):
    def setUp(self):
        self.app = system.app
        self.app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)
        self.app.test_client_class = RequestIsolatedClient
        self.context = self.app.app_context()
        self.context.push()
        system.db.session.execute(text("DROP TABLE IF EXISTS alembic_version"))
        system.db.session.commit()
        system.db.drop_all()
        system.db.create_all()
        self.user = self.criar_usuario("101")
        self.outro = self.criar_usuario("102")
        self.admin = self.criar_usuario("103", "administrador")
        system.db.session.commit()
        self.client = self.client_com_login(self.user)
        self.outro_client = self.client_com_login(self.outro)
        self.admin_client = self.client_com_login(self.admin)

    def tearDown(self):
        system.db.session.remove()
        self.context.pop()

    def criar_usuario(self, rf, tipo="funcionario"):
        usuario = system.User(
            nome=f"Servidor Ficticio {rf}", registro=rf, email=f"teste{rf}@example.invalid",
            senha="unused", tipo=tipo, status="aprovado", ativo=True, cpf=rf, rg=rf,
            aceitou_termo=True, versao_termo=system.TERMO_VERSION,
            celular="11000000000", cargo="Cargo de teste", data_nascimento=date(1990, 1, 1),
        )
        system.db.session.add(usuario)
        return usuario

    def client_com_login(self, user):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(user.id)
            session["_fresh"] = True
        return client

    def form(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        return {
            nome: re.search(r'name="' + nome + r'" value="([^"]+)"', html).group(1)
            for nome in ("csrf_token", "submission_token")
        }

    def enviar(self, motivo="CAPACITACAO", **changes):
        dados = dict(
            self.form(self.client, f"/justificar_ponto?motivo={motivo}"),
            motivo=motivo, data="2026-12-01", data_fim="2026-12-03",
            hora_inicio="10:00", hora_fim="12:00",
        )
        dados.update(changes)
        return self.client.post("/justificar_ponto", data=dados)

    def decidir(self, pedido_id, status):
        resposta = self.admin_client.get("/admin/justificativas-ponto")
        self.assertEqual(resposta.status_code, 200)
        pagina = resposta.get_data(as_text=True)
        csrf = re.search(r'name="csrf-token" content="([^"]+)"', pagina).group(1)
        return self.admin_client.post(
            "/admin/justificativas-ponto",
            data=dict(csrf_token=csrf, pedido_id=pedido_id, status=status),
        )

    def test_menu_e_motivos_institucionais(self):
        home = self.client.get("/index")
        self.assertIn(b'href="/justificar_ponto"', home.data)
        self.assertNotIn(b'href="/relatar_esquecimento"', home.data)
        pagina = self.client.get("/justificar_ponto").get_data(as_text=True)
        self.assertEqual(len(system.MOTIVOS_DECLARACAO_PONTO), 19)
        for code in system.MOTIVOS_DECLARACAO_PONTO:
            self.assertIn(f'value="{code}"', pagina)
        for code in ("AB", "BH", "TRE", "LM", "FS"):
            resposta = self.client.get(f"/justificar_ponto?motivo={code}", follow_redirects=True)
            self.assertEqual(resposta.status_code, 200)
            self.assertIn(f'value="{code}" selected'.encode(), resposta.data)

    def test_esquecimento_liberado_sem_assinatura_e_sem_fila(self):
        dados = dict(self.form(self.client, "/relatar_esquecimento"),
                     data_esquecimento="2026-12-01", hora_segunda_saida="17:00")
        for _ in range(2):
            self.assertEqual(self.client.post("/relatar_esquecimento", data=dados).status_code, 303)
        registro = system.EsquecimentoPonto.query.one()
        self.assertFalse(registro.conferido)
        self.assertEqual(system.JustificativaPonto.query.count(), 0)
        url = f"/esquecimentos-ponto/{registro.id}/declaracao"
        historico = self.client.get("/minhas_justificativas?q=esquecimento")
        self.assertIn(url.encode(), historico.data)
        self.assertEqual(self.outro_client.get(url).status_code, 403)
        with patch.object(system, "_assinatura_diretora_abs_path") as chefia, patch.object(
            system, "_render_declaracao_ponto", wraps=system._render_declaracao_ponto
        ) as render:
            documento = self.client.get(url)
            self.assertEqual(documento.status_code, 200)
            self.assertTrue(documento.data.startswith(b"%PDF"))
            chefia.assert_not_called()
            self.assertEqual(render.call_args.kwargs["horario"], "2ª saída às 17:00")
            self.assertTrue(render.call_args.kwargs["sem_deferimento"])
        self.assertIn(url.encode(), self.admin_client.get("/relatorio_ponto?mes=12&ano=2026").data)
        self.assertNotIn(url.encode(), self.outro_client.get("/minhas_justificativas").data)

    def test_aprovacao_e_relatorio_sem_interferencia_em_folgas(self):
        self.assertEqual(self.enviar().status_code, 303)
        pedido = system.JustificativaPonto.query.one()
        url = f"/justificativas-ponto/{pedido.id}/declaracao"
        self.assertEqual(pedido.status, "em_espera")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get("/admin/justificativas-ponto").status_code, 403)
        self.assertNotIn(url.encode(), self.admin_client.get("/relatorio_ponto?mes=12&ano=2026").data)
        self.assertEqual(self.decidir(pedido.id, "deferido").status_code, 303)
        self.assertEqual(self.decidir(pedido.id, "indeferido").status_code, 303)
        system.db.session.refresh(pedido)
        self.assertEqual(pedido.status, "deferido")
        self.assertEqual(pedido.decidido_por_id, self.admin.id)
        self.assertEqual(system.Agendamento.query.count(), 0)
        self.assertEqual(self.outro_client.get(url).status_code, 403)
        with patch.object(system, "_assinatura_diretora_abs_path", return_value=None) as chefia, patch.object(
            system, "_render_declaracao_ponto", wraps=system._render_declaracao_ponto
        ) as render:
            self.assertTrue(self.client.get(url).data.startswith(b"%PDF"))
            chefia.assert_called_once()
            self.assertEqual(render.call_args.args[4], system.MOTIVOS_DECLARACAO_PONTO["CAPACITACAO"])
        self.assertIn(url.encode(), self.admin_client.get("/relatorio_ponto?mes=12&ano=2026").data)
        self.assertIn(url.encode(), self.client.get("/minhas_justificativas?q=02/12/2026").data)

    def test_indeferimento_validacao_e_csrf(self):
        self.assertEqual(self.enviar("OUTROS").status_code, 400)
        self.assertEqual(self.enviar(hora_fim="09:00").status_code, 400)
        self.assertEqual(self.enviar(csrf_token="").status_code, 400)
        self.assertEqual(self.enviar("OUTROS", descricao="Teste institucional").status_code, 303)
        pedido = system.JustificativaPonto.query.one()
        self.assertEqual(self.decidir(pedido.id, "indeferido").status_code, 303)
        system.db.session.refresh(pedido)
        self.assertEqual(pedido.status, "indeferido")
        self.assertEqual(self.client.get(f"/justificativas-ponto/{pedido.id}/declaracao").status_code, 404)

    def test_migracao_aditiva_e_reversivel(self):
        system.db.session.rollback()
        system.JustificativaPonto.__table__.drop(system.db.engine)
        stamp(revision="20261114_form_submission")
        upgrade(revision="20261201_just_ponto")
        self.assertTrue(inspect(system.db.engine).has_table("justificativa_ponto"))
        downgrade(revision="20261114_form_submission")
        self.assertFalse(inspect(system.db.engine).has_table("justificativa_ponto"))
        self.assertTrue(inspect(system.db.engine).has_table("esquecimento_ponto"))
        self.assertEqual(system.User.query.count(), 3)


class RequestIsolatedClient(FlaskClient):
    def open(self, *args, **kwargs):
        # A fixture's context must not reuse Flask-Login's cached user across clients.
        with self.application.app_context():
            return super().open(*args, **kwargs)


if __name__ == "__main__":
    unittest.main()
