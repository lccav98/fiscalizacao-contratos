"""Conferência no Compras.gov.br com respostas no formato real da API (dados fictícios)."""
import os

os.environ["DATABASE_URL"] = os.environ.get("BANCO_TESTE_COMPRAS", "postgresql://fiscal:fiscal@localhost/fiscal_compras")

from datetime import date
from decimal import Decimal as D

import httpx
import pytest

from app import compras, config, db, motor, pncp

CNPJ, ORGAO = "00394452000103", "00394452000103"
CONTROLE = "00394452000103-2-000071/2026"


def item(numero="00042/2026", ug="999001", valor=1000.0, fim="2027-01-27", **k):
    return {"numeroContrato": numero, "niFornecedor": CNPJ, "codigoUnidadeGestora": ug, "valorGlobal": valor,
            "codigoUnidadeGestoraOrigemContrato": ug, "dataVigenciaFinal": f"{fim}T00:00:00",
            "numeroControlePncpContrato": CONTROLE, "contratoExcluido": False, **k}


@pytest.fixture
def api(monkeypatch):
    """Banco limpo, um contrato 42/2026 e uma API simulada; estado['contratos'] define o que ela devolve."""
    with db.transacao() as con:
        con.execute("drop schema public cascade; create schema public")
    db.preparar()
    est = {"contratos": lambda q: [item()], "status": 200, "pedidos": [],
           "empenhos": [{"numeroEmpenho": "2026NE000002", "dataEmissaoEmpenho": "2026-02-01", "aliquidar": -5.0},
                        {"numeroEmpenho": "2026NE000001", "dataEmissaoEmpenho": "2026-01-01", "aliquidar": -5.0}]}

    def responder(req):
        q, c = dict(req.url.params), req.url.path
        est["pedidos"].append((c, q))
        if est["status"] != 200:
            return httpx.Response(est["status"])
        if "consultarUasg" in c:
            r = [{"codigoUasg": "999001", "codigoOrgao": 52121}] if q["codigoUasg"] == "999001" else []
        elif "consultarContratos" in c:
            r = est["contratos"](q)
        else:
            r = est["empenhos"]
        return httpx.Response(200, json={"resultado": r, "totalRegistros": len(r), "totalPaginas": 1 if r else 0})

    monkeypatch.setattr(compras, "_TRANSPORTE", httpx.MockTransport(responder))
    monkeypatch.setattr(pncp, "ESPERA_BASE", 0)
    with db.transacao() as con:
        est["id"] = con.execute(
            "insert into contratos (numero,ano,objeto,tipo,contratada_nome,contratada_cnpj,orgao_cnpj,unidade_codigo,"
            "valor_global,data_assinatura,vigencia_inicio,vigencia_fim) values ('42',2026,'x','continuado','x',%s,%s,"
            "'999001',1000,'2026-01-28','2026-01-28','2027-01-27') returning id", (CNPJ, ORGAO)).fetchone()["id"]
    return est


def conferir(est):
    with db.transacao() as con:
        return compras.conferir(con, est["id"])


def contrato(est):
    with db.transacao() as con:
        return con.execute("select * from contratos where id=%s", (est["id"],)).fetchone()


def test_localizado_guarda_dados_e_nao_toca_no_cadastro(api):
    api["contratos"] = lambda q: [item(valor=1200.0)]
    assert conferir(api) == "localizado"
    c = contrato(api)
    assert (c["orgao_codigo"], c["compras_valor_global"], c["compras_vigencia_fim"]) == ("52121", D(1200), date(2027, 1, 27))
    assert c["compras_empenhos"] == [{"numero": "2026NE000001", "emissao": "2026-01-01"},
                                     {"numero": "2026NE000002", "emissao": "2026-02-01"}]
    assert c["valor_global"] == D(1000) and c["saldo_empenho"] is None      # nem valor nem saldo são sobrescritos
    with db.transacao() as con:
        motor.recalcular(con, api["id"], date(2026, 6, 1))
        a = con.execute("select * from alertas where regra='divergencia'").fetchall()
    assert len(a) == 1 and "Compras.gov.br R$ 1.200,00" in a[0]["evidencia"]


def test_repetir_sem_mudanca_nao_polui_a_trilha(api):
    conferir(api), conferir(api)
    with db.transacao() as con:
        assert con.execute("select count(*) n from trilha where acao='compras_conferido'").fetchone()["n"] == 1


def test_nao_localizado_procura_no_ano_seguinte_e_ignora_excluido(api):
    api["contratos"] = lambda q: [item(contratoExcluido=True), item("00043/2026"), item("00042/2025")]
    assert conferir(api) == "nao_localizado"
    anos = [q["dataVigenciaInicialMin"][:4] for c, q in api["pedidos"] if "consultarContratos" in c]
    assert anos == ["2026", "2027"]


def test_homonimo_desempata_pela_uasg_ou_falha(api):
    api["contratos"] = lambda q: [item(ug="111111", valor=5.0), item(valor=7.0)]
    assert conferir(api) == "localizado" and contrato(api)["compras_valor_global"] == D(7)
    api["contratos"] = lambda q: [item(ug="111111"), item(ug="222222")]
    with pytest.raises(pncp.ErroConsulta):
        conferir(api)


@pytest.mark.parametrize("status", [400, 429, 500])
def test_falha_nao_altera_nada(api, status):
    conferir(api)
    antes = contrato(api)
    api["status"] = status
    with pytest.raises(pncp.ErroConsulta):
        conferir(api)
    assert contrato(api) == antes


def test_uasg_ausente_ou_inexistente_tem_mensagem(api):
    for uasg, trecho in ((None, "Informe a UASG"), ("123", "não foi encontrada")):
        with db.transacao() as con:
            con.execute("update contratos set unidade_codigo=%s", (uasg,))
        with pytest.raises(ValueError, match=trecho):
            conferir(api)


def test_pncp_usa_o_controle_do_compras(api, monkeypatch):
    conferir(api)
    urls = []

    def direto(req):
        urls.append(req.url.path)
        return httpx.Response(200, json={"niFornecedor": CNPJ, "anoContrato": 2026, "numeroContratoEmpenho": "00042",
                                         "numeroControlePNCP": CONTROLE, "valorGlobal": 1000, "dataVigenciaFim": "2027-01-27"})
    monkeypatch.setattr(pncp, "_TRANSPORTE", httpx.MockTransport(direto))
    with db.transacao() as con:
        assert pncp.conferir(con, api["id"]) == "localizado"
    assert urls == ["/api/pncp/v1/orgaos/00394452000103/contratos/2026/71"]
    assert contrato(api)["pncp_controle"] == CONTROLE


def test_pncp_controle_de_outro_contrato_nao_vale(api, monkeypatch):
    conferir(api)
    pncp._cache.clear()

    def outro(req):
        if "/v1/contratos" in req.url.path:
            return httpx.Response(204)
        return httpx.Response(200, json={"niFornecedor": CNPJ, "anoContrato": 2026, "numeroContratoEmpenho": "99"})
    monkeypatch.setattr(pncp, "_TRANSPORTE", httpx.MockTransport(outro))
    with db.transacao() as con:
        assert pncp.conferir(con, api["id"]) == "nao_localizado"
