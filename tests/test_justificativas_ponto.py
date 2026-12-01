"""Run with a disposable PostgreSQL instance named jp-pg on an isolated network."""

import os
import re
import unittest
from datetime import date, time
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
            motivo=motivo, data="2026-12-01",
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
        self.assertNotIn("<optgroup", pagina)
        self.assertEqual(len(system.MOTIVOS_DECLARACAO_PONTO), 19)
        for code in system.MOTIVOS_DECLARACAO_PONTO:
            self.assertIn(f'value="{code}"', pagina)
        for code in ("AB", "BH", "TRE", "LM", "FS", "DL", "ESQUECIMENTO", "DM"):
            resposta = self.client.get(f"/justificar_ponto?motivo={code}")
            self.assertEqual(resposta.status_code, 200)
            self.assertRegex(resposta.get_data(as_text=True), f'<option value="{code}" [^>]*selected>')

    def test_esquecimento_liberado_sem_assinatura_e_sem_fila(self):
        dados = dict(self.form(self.client, "/justificar_ponto?motivo=ESQUECIMENTO"),
                     motivo="ESQUECIMENTO", data="2026-12-01", hora_segunda_saida="17:00")
        for _ in range(2):
            self.assertEqual(self.client.post("/justificar_ponto", data=dados).status_code, 303)
        registro = system.EsquecimentoPonto.query.one()
        self.assertEqual(registro.status, "deferido")
        self.assertFalse(registro.conferido)
        self.assertEqual(system.JustificativaPonto.query.count(), 0)
        url = f"/esquecimentos-ponto/{registro.id}/declaracao"
        historico = self.client.get("/minhas_justificativas?q=esquecimento&status=deferido")
        self.assertIn(url.encode(), historico.data)
        self.assertIn(b"Deferido", historico.data)
        grade = self.client.get("/calendario/2026/12").data
        self.assertRegex(grade, rb'agenda-deferido\s+ponto-registro')
        self.assertIn(b'>EM</span>', grade)
        self.assertNotIn(b'>EM</span>', self.outro_client.get("/calendario/2026/12").data)
        self.assertEqual(self.outro_client.get(url).status_code, 403)
        with patch.object(system, "_assinatura_diretora_abs_path") as chefia, patch.object(
            system, "_render_declaracao_ponto", wraps=system._render_declaracao_ponto
        ) as render:
            documento = self.client.get(url)
            self.assertEqual(documento.status_code, 200)
            self.assertTrue(documento.data.startswith(b"%PDF"))
            chefia.assert_not_called()
            self.assertEqual(render.call_args.kwargs["horario"], "2ª saída às 17:00")
            self.assertTrue(render.call_args.kwargs["automatico"])
        self.assertIn(url.encode(), self.admin_client.get("/relatorio_ponto?mes=12&ano=2026").data)
        self.assertNotIn(url.encode(), self.outro_client.get("/minhas_justificativas").data)

    def test_aprovacao_e_relatorio_sem_interferencia_em_folgas(self):
        system.db.session.add(system.UserHorarioTrabalho(
            user_id=self.user.id, dia_semana=1, hora_inicio=time(9), hora_fim=time(17),
            vigencia_inicio=date(2026, 11, 1), ativo=True,
        ))
        system.db.session.commit()
        self.assertEqual(self.enviar().status_code, 303)
        pedido = system.JustificativaPonto.query.one()
        url = f"/justificativas-ponto/{pedido.id}/declaracao"
        self.assertEqual(pedido.status, "em_espera")
        self.assertIsNone(pedido.hora_inicio)
        self.assertIsNone(pedido.hora_fim)
        self.assertIsNone(pedido.data_fim)
        self.assertIsNone(pedido.descricao)
        grade = self.client.get("/calendario/2026/12").data
        self.assertRegex(grade, rb'agenda-em-espera\s+ponto-registro')
        self.assertIn(b'>CAP</span>', grade)
        self.assertNotIn(b'>CAP</span>', self.outro_client.get("/calendario/2026/12").data)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get("/admin/justificativas-ponto").status_code, 403)
        self.assertNotIn(url.encode(), self.admin_client.get("/relatorio_ponto?mes=12&ano=2026").data)
        self.assertEqual(self.decidir(pedido.id, "deferido").status_code, 303)
        self.assertEqual(self.decidir(pedido.id, "indeferido").status_code, 303)
        system.db.session.refresh(pedido)
        self.assertEqual(pedido.status, "deferido")
        self.assertEqual(pedido.decidido_por_id, self.admin.id)
        self.assertEqual(system.Agendamento.query.count(), 0)
        grade = self.admin_client.get("/calendario/2026/12").data
        self.assertRegex(grade, rb'agenda-deferido\s+ponto-registro')
        self.assertIn(b'>CAP</span>', grade)
        self.assertNotIn(b'data-ag-id=', grade)
        self.assertEqual(self.outro_client.get(url).status_code, 403)
        with patch.object(system, "_assinatura_diretora_abs_path", return_value=None) as chefia, patch.object(
            system, "_render_declaracao_ponto", wraps=system._render_declaracao_ponto
        ) as render:
            self.assertTrue(self.client.get(url).data.startswith(b"%PDF"))
            chefia.assert_called_once()
            self.assertEqual(render.call_args.args[4], system.MOTIVOS_DECLARACAO_PONTO["CAPACITACAO"])
            self.assertEqual(render.call_args.kwargs["horario"], "09:00 às 17:00")
        self.assertIn(url.encode(), self.admin_client.get("/relatorio_ponto?mes=12&ano=2026").data)
        self.assertIn(url.encode(), self.client.get("/minhas_justificativas?q=01/12/2026").data)

    def test_indeferimento_validacao_e_csrf(self):
        self.assertEqual(self.enviar(data="").status_code, 400)
        self.assertEqual(self.enviar(data="2026-12-32").status_code, 400)
        self.assertEqual(self.enviar(csrf_token="").status_code, 400)
        self.assertEqual(self.enviar("OUTROS").status_code, 303)
        pedido = system.JustificativaPonto.query.one()
        self.assertEqual(self.decidir(pedido.id, "indeferido").status_code, 303)
        system.db.session.refresh(pedido)
        self.assertEqual(pedido.status, "indeferido")
        self.assertEqual(self.client.get(f"/justificativas-ponto/{pedido.id}/declaracao").status_code, 404)
        self.assertRegex(self.client.get("/calendario/2026/12").data, rb'agenda-indeferido\s+ponto-registro')

    def test_legado_de_periodo_e_substituicao_no_calendario(self):
        system.db.session.add(system.JustificativaPonto(
            user_id=self.user.id, motivo="DM", data=date(2026, 11, 30),
            data_fim=date(2026, 12, 2), hora_inicio=time(10), hora_fim=time(12),
            descricao="Observação histórica", status="deferido",
        ))
        system.db.session.add(system.Agendamento(
            funcionario_id=self.user.id, motivo="AB", data=date(2026, 12, 1),
            status="deferido", substituicao="Sim", nome_substituto="M: Professor Substituto",
        ))
        system.db.session.commit()
        grade = self.admin_client.get("/calendario/2026/12").get_data(as_text=True)
        self.assertEqual(grade.count(">DM</span>"), 2)
        self.assertIn('data-sub-nome="M: Professor Substituto"', grade)
        self.assertIn(">AB</span>", grade)
        self.assertEqual(grade.count('onclick="openSubModalFromEl(this)"'), 1)

    def test_migracao_regulariza_apenas_esquecimento_com_marcacoes(self):
        user_id = self.user.id
        system.db.session.rollback()
        stamp(revision="20261201_just_ponto_simples")
        downgrade(revision="20261201_just_ponto")
        system.db.session.execute(text(
            "INSERT INTO esquecimento_ponto (nome, registro, data_esquecimento, user_id, conferido, hora_primeira_entrada) "
            "VALUES ('Teste', '101', '2026-12-01', :user_id, TRUE, '08:00'), "
            "('Teste', '101', '2026-12-02', :user_id, FALSE, NULL)"
        ), {"user_id": user_id})
        system.db.session.commit()
        upgrade(revision="20261201_just_ponto_simples")
        rows = system.EsquecimentoPonto.query.order_by(system.EsquecimentoPonto.data_esquecimento).all()
        self.assertEqual([(r.status, r.conferido) for r in rows], [("deferido", True), ("registrado", False)])
        self.assertIn(b'>EM</span>', self.client.get("/calendario/2026/12").data)
        self.assertEqual(self.client.get(f"/esquecimentos-ponto/{rows[1].id}/declaracao").status_code, 404)
        self.assertEqual(self.enviar().status_code, 303)
        system.db.session.rollback()
        with self.assertRaises(SystemExit) as erro:
            downgrade(revision="20261201_just_ponto")
        self.assertEqual(erro.exception.code, 1)
        self.assertEqual(system.db.session.execute(text("SELECT version_num FROM alembic_version")).scalar(),
                         "20261201_just_ponto_simples")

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
