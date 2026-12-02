"""Run with a disposable PostgreSQL instance named jp-pg on an isolated network."""

import os
import re
import unittest
from datetime import date, datetime, time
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
        csrf = self.csrf_da_pagina(self.admin_client, "/deferir_folgas")
        return self.admin_client.post("/deferir_folgas", data=dict(
            csrf_token=csrf, folga_id=f"justificativa:{pedido_id}", status=status,
        ))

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
        self.assertNotIn(b"Esquecimento da marca", self.admin_client.get("/deferir_folgas").data)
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
        with patch.object(system, "_assinatura_diretora_abs_path") as chefia, patch.object(
            system, "_assinatura_servidor_abs_path"
        ) as servidor:
            self.assertTrue(self.client.get(url).data.startswith(b"%PDF"))
            chefia.assert_not_called()
            servidor.assert_not_called()
        self.assertIn(url.encode(), self.client.get("/minhas_justificativas").data)
        self.assertEqual(self.client.get("/admin/justificativas-ponto").status_code, 403)
        self.assertNotIn(url.encode(), self.admin_client.get("/relatorio_ponto?mes=12&ano=2026").data)
        incluindo = self.admin_client.get("/relatorio_ponto?mes=12&ano=2026&incluir_em_espera=1").data
        self.assertIn(url.encode(), incluindo)
        self.assertIn(b'class="ponto-em-espera">Em espera', incluindo)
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

    def test_envio_volta_ao_formulario_limpo_e_ignora_reenvio(self):
        dados = dict(self.form(self.client, "/justificar_ponto?motivo=CAPACITACAO"),
                     motivo="CAPACITACAO", data="2026-12-01")
        primeiro = self.client.post("/justificar_ponto", data=dados)
        self.assertEqual(primeiro.status_code, 303)
        self.assertEqual(primeiro.location, "/justificar_ponto?motivo=CAPACITACAO")
        tela = self.client.get(primeiro.location)
        self.assertIn(b"Justificativa enviada", tela.data)
        self.assertIn(b"Solicitar Justificativa", tela.data)
        self.assertRegex(tela.data, rb'id="data"[^>]*value=""')
        self.assertEqual(self.client.post("/justificar_ponto", data=dados).status_code, 303)
        self.assertEqual(system.JustificativaPonto.query.count(), 1)
        self.assertEqual(self.enviar(data="2026-12-02").status_code, 303)
        self.assertEqual(system.JustificativaPonto.query.count(), 2)

    def csrf_da_pagina(self, client, caminho):
        pagina = client.get(caminho).get_data(as_text=True)
        return re.search(r'name="csrf-token" content="([^"]+)"', pagina).group(1)

    def test_fila_unificada_ordena_por_chegada_e_deferimento_misto_nao_repete(self):
        data = date(2026, 12, 1)
        system.db.session.add_all([
            system.Agendamento(id=41, funcionario_id=self.user.id, motivo="BH", data=data,
                               data_referencia=data, status="em_espera", horas=1,
                               solicitado_em=datetime(2026, 11, 24, 9)),
            system.JustificativaPonto(id=41, user_id=self.user.id, motivo="CAPACITACAO", data=data,
                                     solicitado_em=datetime(2026, 11, 24, 8)),
            system.JustificativaPonto(id=42, user_id=self.outro.id, motivo="OUTROS", data=data,
                                     descricao="Detalhe do registro antigo", hora_inicio=time(8),
                                     hora_fim=time(9), solicitado_em=datetime(2026, 11, 24, 10)),
            system.BancoDeHoras(funcionario_id=self.user.id, horas=2, minutos=0, total_minutos=120,
                                data_realizacao=data, motivo="Plantão", status="Deferida"),
        ])
        system.db.session.commit()
        rota = "/deferir_folgas"
        tela = self.admin_client.get(rota).get_data(as_text=True)
        self.assertIn("Deferir Justificativas", tela)
        self.assertNotIn("Analisar justificativas de ponto", tela)
        self.assertEqual(tela.count('class="cargo-header"'), 1)
        self.assertLess(tela.index('value="justificativa:41"'), tela.index('value="41" data-selecionar-folga'))
        self.assertLess(tela.index('value="41" data-selecionar-folga'), tela.index('value="justificativa:42"'))
        self.assertIn('title="Capacitação/treinamento"', tela)
        self.assertRegex(tela, r">\s+CAP\s+</span>")
        self.assertIn("Detalhe do registro antigo", tela)
        self.assertIn("08:00 às 09:00", tela)
        self.assertNotIn(b'value="justificativa:42"', self.client.get(rota).data)
        csrf = self.csrf_da_pagina(self.admin_client, rota)
        dados = dict(csrf_token=csrf, folga_ids=["41", "justificativa:41", "justificativa:41"],
                     em_lote="1", status="deferido")
        self.assertEqual(self.admin_client.post(rota, data={**dados, "csrf_token": ""}).status_code, 400)
        csrf_servidor = self.csrf_da_pagina(self.client, rota)
        self.assertEqual(self.client.post(rota, data={**dados, "csrf_token": csrf_servidor}).status_code, 403)
        cabecalho = {"Accept": "application/json"}
        revisao = self.admin_client.post(rota, data=dados, headers=cabecalho).json["revisao"]
        self.assertIn("2 solicitações selecionadas", revisao)
        self.assertIn('value="justificativa:41"', revisao)
        self.assertEqual(system.Agendamento.query.one().status, "em_espera")
        self.assertEqual(system.db.session.get(system.JustificativaPonto, 41).status, "em_espera")
        dados["confirmacao"] = re.search(r'name="confirmacao" value="([^"]+)"', revisao).group(1)
        with patch.object(system, "_comunicar_decisao_folga", return_value=True) as aviso_folga, patch.object(
            system, "_create_user_notification", wraps=system._create_user_notification
        ) as aviso_ponto:
            for _ in range(2):
                self.assertEqual(self.admin_client.post(rota, data=dados, headers=cabecalho).json, {"redirect": rota})
            aviso_folga.assert_called_once()
            aviso_ponto.assert_called_once()
        self.assertEqual(system.Agendamento.query.one().status, "deferido")
        pedido = system.db.session.get(system.JustificativaPonto, 41)
        self.assertEqual(pedido.status, "deferido")
        self.assertEqual(pedido.decidido_por_id, self.admin.id)
        self.assertIsNotNone(pedido.decidido_em)
        self.assertEqual(system.BancoDeHoras.query.filter_by(motivo="BH").count(), 1)
        self.assertEqual(system._calcular_bh_usuario(self.user.id)["saldo_disponivel_min"], 60)
        self.assertNotIn(b'value="justificativa:41"', self.admin_client.get(rota).data)
        link = b"/justificativas-ponto/41/declaracao"
        self.assertIn(link, self.admin_client.get("/relatorio_ponto?mes=12&ano=2026").data)

    def test_rota_anterior_redireciona_e_aceita_formulario_antigo(self):
        self.assertEqual(self.enviar().status_code, 303)
        pedido = system.JustificativaPonto.query.one()
        caminho = "/admin/justificativas-ponto"
        resposta = self.admin_client.get(caminho)
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(resposta.location, "/deferir_folgas")
        self.assertEqual(self.client.get(caminho).status_code, 403)
        csrf = self.csrf_da_pagina(self.admin_client, resposta.location)
        dados = dict(csrf_token=csrf, pedido_id=pedido.id, status="indeferido")
        self.assertEqual(self.admin_client.post(caminho, data={**dados, "pedido_id": 999}).status_code, 404)
        self.assertEqual(self.admin_client.post(caminho, data=dados).location, "/deferir_folgas")
        system.db.session.refresh(pedido)
        self.assertEqual(pedido.status, "indeferido")

    def test_gestao_reune_origens_e_exclui_apenas_o_tipo_selecionado(self):
        data = date(2026, 12, 1)
        system.db.session.add_all([
            system.Agendamento(id=42, funcionario_id=self.user.id, motivo="AB",
                               data=data, status="deferido"),
            system.JustificativaPonto(id=42, user_id=self.user.id, motivo="CAPACITACAO",
                                     data=data, status="em_espera"),
            system.JustificativaPonto(id=43, user_id=self.outro.id, motivo="DM",
                                     data=data, data_fim=date(2026, 12, 2), status="em_espera"),
            system.EsquecimentoPonto(id=42, user_id=self.user.id, nome="Servidor Teste",
                                    registro="101", data_esquecimento=data, status="registrado"),
        ])
        system.db.session.commit()
        caminho = "/admin/justificativas"
        self.assertIn(b"Gerenciar Justificativas", self.admin_client.get(caminho).data)
        self.assertEqual(self.admin_client.get("/admin/agendamentos").status_code, 200)
        self.assertEqual(self.client.get(f"{caminho}/ajax").status_code, 403)
        resposta = self.admin_client.get(f"{caminho}/ajax")
        self.assertEqual(resposta.status_code, 200)
        dados = resposta.json["dados"]
        self.assertEqual(len(dados), 2)
        itens = {r["tipo"]: r for r in dados[0]["agendamentos"]}
        self.assertEqual(set(itens), {"agendamento", "justificativa", "esquecimento"})
        self.assertEqual({r["id"] for r in itens.values()}, {42})
        self.assertEqual(dados[1]["agendamentos"][0]["data"], "01/12/2026 a 02/12/2026")
        self.assertIsNotNone(itens["agendamento"]["substituto_url"])
        self.assertIsNone(itens["justificativa"]["substituto_url"])
        self.assertIsNone(itens["esquecimento"]["substituto_url"])
        pendentes = self.admin_client.get(f"{caminho}/ajax?status=em_espera").json
        self.assertEqual(pendentes["total"], 2)
        self.assertTrue(all(r["tipo"] == "justificativa" for s in pendentes["dados"] for r in s["agendamentos"]))
        registrados = self.admin_client.get(f"{caminho}/ajax?status=registrado").json
        self.assertEqual(registrados["total"], 1)
        self.assertEqual(registrados["dados"][0]["agendamentos"][0]["tipo"], "esquecimento")
        csrf = self.csrf_da_pagina(self.admin_client, caminho)
        headers = {"X-CSRFToken": csrf}
        excluir = itens["justificativa"]["delete_url"]
        self.assertEqual(self.admin_client.post(excluir).status_code, 400)
        csrf_servidor = self.csrf_da_pagina(self.client, "/minhas_justificativas")
        self.assertEqual(self.client.post(excluir, headers={"X-CSRFToken": csrf_servidor}).status_code, 403)
        resultado = self.admin_client.post(excluir, headers=headers)
        self.assertEqual(resultado.status_code, 200)
        self.assertEqual(resultado.json["removidos"], [42])
        self.assertEqual(self.admin_client.post(excluir, headers=headers).status_code, 404)
        self.assertEqual(system.Agendamento.query.count(), 1)
        self.assertEqual(system.EsquecimentoPonto.query.count(), 1)
        self.assertEqual(system.JustificativaPonto.query.one().id, 43)
        self.assertEqual(self.admin_client.post(itens["esquecimento"]["delete_url"], headers=headers).status_code, 200)
        self.assertEqual(system.EsquecimentoPonto.query.count(), 0)

    def test_servidor_cancela_apenas_seus_pedidos_em_espera(self):
        data = date(2026, 12, 1)
        system.db.session.add_all([
            system.JustificativaPonto(id=51, user_id=self.user.id, motivo="CAPACITACAO", data=data),
            system.JustificativaPonto(id=52, user_id=self.outro.id, motivo="CAPACITACAO", data=data),
            system.Agendamento(id=53, funcionario_id=self.user.id, motivo="AB", data=data, status="deferido"),
        ])
        system.db.session.commit()
        csrf = self.csrf_da_pagina(self.client, "/minhas_justificativas")
        caminho = "/minhas_justificativas/justificativa/"
        self.assertIn(f'data-url="{caminho}51/cancelar"'.encode(), self.client.get("/minhas_justificativas").data)
        self.assertEqual(self.client.post(f"{caminho}52/cancelar", data={"csrf_token": csrf}).status_code, 404)
        self.assertEqual(self.client.post("/delete_agendamento/53", data={"csrf_token": csrf}).status_code, 303)
        self.assertEqual(system.Agendamento.query.count(), 1)
        self.assertEqual(self.client.post(f"{caminho}51/cancelar", data={"csrf_token": csrf}).status_code, 303)
        self.assertEqual(system.JustificativaPonto.query.one().id, 52)

    def test_exclusao_admin_recalcula_saldos_e_preserva_agrupamento_lm(self):
        data = date(2026, 12, 1)
        self.user.banco_horas = 90
        self.user.tre_total = 2
        self.user.tre_usufruidas = 1
        system.db.session.add_all([
            system.BancoDeHoras(funcionario_id=self.user.id, horas=2, minutos=0, total_minutos=120,
                                data_realizacao=data, motivo="Crédito", status="Deferida"),
            system.TRE(funcionario_id=self.user.id, dias_folga=2, status="deferida"),
            system.Agendamento(id=61, funcionario_id=self.user.id, motivo="BH", data=data,
                               status="deferido", horas=0, minutos=30),
            system.Agendamento(id=62, funcionario_id=self.user.id, motivo="TRE", data=data, status="deferido"),
            system.Agendamento(id=63, funcionario_id=self.user.id, motivo="LM", data=data,
                               status="deferido", lote_id="teste"),
            system.Agendamento(id=64, funcionario_id=self.user.id, motivo="LM", data=date(2026, 12, 2),
                               status="deferido", lote_id="teste"),
            system.Agendamento(id=65, funcionario_id=self.outro.id, motivo="LM", data=data,
                               status="deferido", lote_id="teste"),
        ])
        system.db.session.commit()
        headers = {"X-CSRFToken": self.csrf_da_pagina(self.admin_client, "/admin/justificativas")}
        for id, removidos in ((61, [61]), (62, [62]), (63, [63, 64])):
            resposta = self.admin_client.post(f"/admin/delete_agendamento/{id}", headers=headers)
            self.assertEqual(resposta.status_code, 200)
            self.assertEqual(resposta.json["removidos"], removidos)
        system.db.session.refresh(self.user)
        self.assertEqual(self.user.banco_horas, 120)
        self.assertEqual(self.user.tre_usufruidas, 0)
        self.assertEqual(self.user.tre_total, 2)
        self.assertEqual(system.Agendamento.query.one().id, 65)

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
