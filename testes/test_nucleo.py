"""Regras, ciclo de vida do alerta, permissões, IMR e trilha."""
import os

os.environ["DATABASE_URL"] = os.environ.get("BANCO_TESTE", "postgresql://fiscal:fiscal@localhost/fiscal_teste")

from datetime import date, datetime, timedelta
from decimal import Decimal as D

import psycopg
import pytest

from app import config, db, motor, regras, seguranca, servicos

H = date(2026, 12, 27)
CNPJ = "00394452000103"


@pytest.fixture
def con():
    with db.transacao() as c:
        c.execute("drop schema public cascade; create schema public")
    db.preparar()
    with db.transacao() as c:
        yield c
        c.rollback()


def base(**k):
    d = dict(status="ativo", vigencia_fim=H + timedelta(days=400), decisao_vigencia=None, essencial=False,
             nova_contratacao_andamento=False, garantias=[], garantia_exigida=False, valor_mensal=D(1000),
             saldo_empenho=D(10000), saldo_data=H, certidoes=[], data_assinatura=None, contratacao_direta=False,
             pncp_situacao="nao_verificado", compras_situacao="nao_verificado", compras_valor_global=None, compras_vigencia_fim=None,
             pncp_valor_global=None, pncp_vigencia_fim=None, valor_global=D(12000),
             planilha_importada_em=None, planilha_valor_global=None, planilha_vigencia_fim=None, ocorrencias=[], checklists=[], sinais=[])
    return {**d, **k}


def achados(**k):
    return {a.regra: a for a in regras.avaliar(base(**k), H, config.PADROES)}


def test_contrato_em_dia_nao_alerta():
    assert achados() == {}


@pytest.mark.parametrize("dias,nivel,sev", [(121, None, None), (120, 1, "atencao"), (91, 1, "atencao"), (90, 2, "atencao"),
                                            (60, 3, "critico"), (30, 4, "critico"), (0, 4, "critico"), (-1, 5, "critico")])
def test_faixas_de_vigencia(dias, nivel, sev):
    a = achados(vigencia_fim=H + timedelta(days=dias)).get("vigencia")
    assert (a and a.nivel, a and a.severidade) == (nivel, sev)


def test_decisao_silencia_antes_do_fim_mas_nao_depois():
    assert "vigencia" not in achados(vigencia_fim=H + timedelta(days=20), decisao_vigencia="prorrogar")
    assert "vigencia" in achados(vigencia_fim=H - timedelta(days=1), decisao_vigencia="prorrogar")


def test_continuidade():
    k = dict(vigencia_fim=H + timedelta(days=100), essencial=True)
    assert "continuidade" in achados(**k)
    assert "continuidade" in achados(**k, decisao_vigencia="encerrar")
    assert "continuidade" not in achados(**k, decisao_vigencia="prorrogar")
    assert "continuidade" not in achados(**k, nova_contratacao_andamento=True)


@pytest.mark.parametrize("saldo,sev", [(3000, None), (2999, "atencao"), (2000, "atencao"), (1999, "critico"), (0, "critico")])
def test_saldo(saldo, sev):
    a = achados(saldo_empenho=D(saldo)).get("saldo")
    assert (a and a.severidade) == sev


@pytest.mark.parametrize("dias,sev", [(31, None), (30, "atencao"), (0, "atencao"), (-1, "critico")])
def test_garantia_usa_a_mais_recente(dias, sev):
    a = achados(garantias=[{"validade": H - timedelta(days=300)}, {"validade": H + timedelta(days=dias)}]).get("garantia")
    assert (a and a.severidade) == sev


def test_certidoes():
    assert achados(certidoes=[{"tipo": "FGTS", "validade": None}])["certidao"].nivel == 1
    assert "certidao" not in achados(certidoes=[{"tipo": "FGTS", "validade": H + timedelta(days=16)}])
    assert achados(certidoes=[{"tipo": "FGTS", "validade": H - timedelta(days=1)}])["certidao"].severidade == "critico"


def test_pncp_prazo_em_dias_uteis():
    # 01/12/2026 é terça; 25/12 é feriado: o 20º dia útil é 30/12
    assert regras.limite_pncp(date(2026, 12, 1), False) == date(2026, 12, 30)
    assert achados(data_assinatura=date(2026, 12, 1), pncp_situacao="nao_localizado")["pncp"].severidade == "atencao"
    assert achados(data_assinatura=date(2026, 12, 1), pncp_situacao="nao_localizado",
                   contratacao_direta=True)["pncp"].severidade == "critico"


def test_rotina_so_apos_o_dia_limite():
    k = [{"competencia": date(2026, 11, 1), "concluido_em": None, "respondidos": 1, "total": 8}]
    assert "rotina" in achados(checklists=k)
    assert not [a for a in regras.avaliar(base(checklists=k), date(2026, 12, 5), config.PADROES)]


def test_divergencia():
    assert "divergencia" in achados(pncp_situacao="localizado", pncp_valor_global=D("12000.01"))
    assert "divergencia" not in achados(pncp_situacao="localizado", pncp_valor_global=D("12000"), pncp_vigencia_fim=None)


def test_divergencia_compras_e_independente_da_do_pncp():
    ds = [a for a in regras.avaliar(base(pncp_situacao="localizado", pncp_valor_global=D(1), compras_situacao="localizado",
          compras_valor_global=D(12000), compras_vigencia_fim=H), H, config.PADROES) if a.regra == "divergencia"]
    assert [a.titulo for a in ds] == ["Cadastro diverge: PNCP", "Cadastro diverge: Compras.gov.br"]
    assert "vigência" in ds[1].evidencia and "valor" not in ds[1].evidencia


def test_imr_memoria_e_tetos():
    ind = [dict(id=1, codigo="P", descricao="x", unidade="dia", modo="valor_unitario", fator=D("150"), tolerancia=0, teto_pct=None, clausula="1"),
           dict(id=2, codigo="Q", descricao="y", unidade="falha", modo="percentual", fator=D("2"), tolerancia=1, teto_pct=D("5"), clausula="2")]
    r = regras.calcular_imr(D(10000), D(4), ind, [{"indicador_id": 1, "quantidade": 2}, {"indicador_id": 2, "quantidade": 6}])
    assert [l["valor"] for l in r["linhas"]] == [D("300.00"), D("500.00")]      # 5 × 2% = 10% → teto 5%
    assert (r["desempenho"], r["total"], r["liquido"]) == (D("400.00"), D("700.00"), D("9300.00"))


# ---------- com banco ----------

def cenario(con):
    adm = {"id": con.execute("insert into usuarios (nome,email,perfil,senha_hash) values ('Adm','adm@x.invalid','admin','x$x') returning id").fetchone()["id"], "perfil": "admin"}
    us = {p: {"id": servicos.salvar_usuario(con, adm, p, f"{p}@x.invalid", p, "senha-longa-1"), "perfil": p}
          for p in ("gestor", "fiscal_tecnico", "fiscal_setorial", "secao_contratos", "chefia", "consulta")}
    h = config.hoje()
    cid = servicos.salvar_contrato(con, us["secao_contratos"], dict(
        numero="1", ano=2026, objeto="Limpeza", tipo="mao_de_obra", contratada_nome="E", contratada_cnpj=CNPJ,
        valor_global=D(12000), valor_mensal=D(1000), saldo_empenho=D(2500), saldo_data=h,
        vigencia_inicio=h - timedelta(days=30), vigencia_fim=h + timedelta(days=400)))
    for p in ("gestor", "fiscal_tecnico"):
        servicos.designar(con, us["secao_contratos"], cid, us[p]["id"], p, "Port. 1", h - timedelta(days=30))
    return us, cid


def alerta(con, regra="saldo"):
    return con.execute("select * from alertas where regra=%s", (regra,)).fetchone()


def test_ciclo_do_alerta(con):
    us, cid = cenario(con)
    a = alerta(con)
    assert (a["status"], a["severidade"], a["responsavel_id"]) == ("aberto", "atencao", us["gestor"]["id"])
    # condição cessa sem ato de ninguém: continua aberto até alguém registrar o que fez
    con.execute("update contratos set saldo_empenho=9000")
    motor.recalcular(con, cid)
    a = alerta(con)
    assert a["status"] == "aberto" and a["condicao_cessou_em"]
    servicos.resolver_alerta(con, us["gestor"], a["id"], "Reforço de empenho recebido.")
    # voltou a acontecer: reabre em novo ciclo
    servicos.atualizar_saldo(con, us["gestor"], cid, D(2500), config.hoje())
    a = alerta(con)
    assert (a["status"], a["ciclo"], a["providencia"]) == ("aberto", 2, None)
    # providência registrada e condição persiste: quieto até a reverificação, depois reabre
    servicos.resolver_alerta(con, us["gestor"], a["id"], "Reforço solicitado por ofício.")
    motor.recalcular(con, cid, config.hoje() + timedelta(days=14))
    assert alerta(con)["status"] == "resolvido"
    motor.recalcular(con, cid, config.hoje() + timedelta(days=15))
    assert alerta(con)["status"] == "aberto"
    # agravamento reabre na hora
    servicos.resolver_alerta(con, us["gestor"], a["id"], "Reforço solicitado de novo.")
    servicos.atualizar_saldo(con, us["gestor"], cid, D(100), config.hoje())
    assert (alerta(con)["status"], alerta(con)["severidade"]) == ("aberto", "critico")
    assert db.verificar_trilha(con)["integra"]


def test_ato_que_resolve_vale_como_providencia(con):
    us, cid = cenario(con)
    servicos.atualizar_saldo(con, us["gestor"], cid, D(9000), config.hoje())
    a = alerta(con)
    assert (a["status"], a["resolvido_por"]) == ("resolvido", us["gestor"]["id"]) and "saldo de empenho" in a["providencia"]


def test_escalonamento(con):
    us, _ = cenario(con)
    a, chefe = alerta(con), us["chefia"]["id"]
    avisos = lambda uid: con.execute("select count(*) n from notificacoes where alerta_id=%s and usuario_id=%s", (a["id"], uid)).fetchone()["n"]
    motor.cobrar(con, a["prazo"])
    assert alerta(con)["escalonamento"] == 0
    motor.cobrar(con, a["prazo"] + timedelta(days=1))
    motor.cobrar(con, a["prazo"] + timedelta(days=1))
    assert alerta(con)["escalonamento"] == 1 and avisos(us["gestor"]["id"]) == 2 and avisos(chefe) == 0
    motor.cobrar(con, a["prazo"] + timedelta(days=6))
    assert alerta(con)["escalonamento"] == 2 and avisos(chefe) == 1
    motor.cobrar(con, a["prazo"] + timedelta(days=11))
    assert avisos(chefe) == 2


def test_permissoes_e_segregacao(con):
    us, cid = cenario(con)
    assert seguranca.permissoes(con, us["fiscal_setorial"], cid) == set()
    assert seguranca.permissoes(con, us["consulta"], cid) == {"ver"}
    for quem in ("fiscal_tecnico", "consulta", "secao_contratos"):
        with pytest.raises(seguranca.Negado):
            servicos.decidir_vigencia(con, us[quem], cid, "prorrogar", "Serviço necessário ao abrigo")
    with pytest.raises(ValueError, match="segregação"):
        servicos.designar(con, us["secao_contratos"], cid, us["gestor"]["id"], "fiscal_tecnico", "Port. 2", H)


def test_trilha_imutavel(con):
    cenario(con)
    for cmd in ("update trilha set acao='x'", "delete from trilha", "truncate trilha"):
        with pytest.raises(psycopg.errors.RaiseException), con.transaction():
            con.execute(cmd)
    con.execute("alter table trilha disable trigger user")     # nem quem é dono do banco altera sem deixar rastro
    con.execute("update trilha set depois='{}' where id=(select min(id)+2 from trilha)")
    assert not db.verificar_trilha(con)["integra"]


def test_ocorrencia_anexo_falso_e_futuro(con):
    us, cid = cenario(con)
    f = us["fiscal_tecnico"]
    ok = dict(tipo="Atraso", local="Abrigo", descricao="Equipe chegou atrasada", gravidade="leve")
    with pytest.raises(ValueError, match="Anexo"):
        servicos.registrar_ocorrencia(con, f, cid, **ok, ocorrida_em=config.agora(), anexos=[("a.jpg", "image/jpeg", b"<script>")])
    with pytest.raises(ValueError, match="futuro"):
        servicos.registrar_ocorrencia(con, f, cid, **ok, ocorrida_em=config.agora() + timedelta(days=1))
    oid = servicos.registrar_ocorrencia(con, f, cid, **ok, ocorrida_em=config.agora())
    assert con.execute("select protocolo from ocorrencias where id=%s", (oid,)).fetchone()["protocolo"] == f"0001/{config.hoje().year}"
