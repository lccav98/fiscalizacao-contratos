"""Testes de integração: PostgreSQL real (fiscal_integra) e PNCP simulado com httpx.MockTransport."""
import os

os.environ["DATABASE_URL"] = "postgresql://fiscal:fiscal@localhost/fiscal_integra"
os.environ["MODO_DEMONSTRACAO"] = "1"

from datetime import date, timedelta  # noqa: E402
from decimal import Decimal  # noqa: E402
from pathlib import Path  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402

from app import checklists, config, db, importacao, pncp, regras, seed, seguranca, servicos  # noqa: E402

HOJE = config.hoje()
CNPJ = seed.cnpj_com_dv("880000000099")
ORGAO = seed.cnpj_com_dv("990000000001")


@pytest.fixture(scope="session", autouse=True)
def _fechar_pool():
    yield
    if db._pool is not None:
        db._pool.close()


@pytest.fixture
def banco(monkeypatch):
    with db.transacao() as con:
        con.execute("drop schema public cascade; create schema public")
    db.preparar()
    pncp._cache.clear()
    monkeypatch.setattr(pncp, "ESPERA_BASE", 0)
    monkeypatch.setattr(pncp, "_TRANSPORTE", None)
    yield


def _sessao(con, perfil="secao_contratos", email=None):
    return con.execute("insert into usuarios (nome,email,perfil,senha_hash) values (%s,%s,%s,%s) returning *",
                       (perfil, email or f"{perfil}@exemplo.invalid", perfil,
                        seguranca.hash_senha("senha-de-teste-1"))).fetchone()


def _contrato(con, secao, **kw):
    d = dict(numero="010", ano=HOJE.year, objeto="Objeto de teste", tipo="continuado",
             contratada_nome="Empresa Fictícia Teste Ltda", contratada_cnpj=CNPJ, orgao_cnpj=ORGAO,
             valor_global=Decimal("100000"), vigencia_inicio=HOJE - timedelta(days=100),
             vigencia_fim=HOJE + timedelta(days=200), data_assinatura=HOJE - timedelta(days=100))
    d.update(kw)
    return servicos.salvar_contrato(con, secao, d)


def _formatado(cnpj: str) -> str:
    return f"{cnpj[:2]}.{cnpj[2:5]}.{cnpj[5:8]}/{cnpj[8:12]}-{cnpj[12:]}"


def _item(cnpj, numero, ano, controle="990000000001-1-000001/2026", valor=100000.0, fim="2027-12-31"):
    return {"numeroControlePNCP": controle, "numeroContratoEmpenho": numero, "anoContrato": ano,
            "niFornecedor": _formatado(cnpj), "valorGlobal": valor, "dataVigenciaFim": fim,
            "dataVigenciaInicio": "2026-01-01", "dataAssinatura": "2026-01-01", "objetoContrato": "Objeto"}


def _resposta(itens, total=1):
    return httpx.Response(200, json={"data": itens, "totalPaginas": total})


def _situacao(cid):
    with db.transacao() as con:
        return con.execute("select * from contratos where id=%s", (cid,)).fetchone()


# ---------- checklist ----------

def test_checklist_idempotente_e_por_tipo(banco):
    with db.transacao() as con:
        s = _sessao(con)
        esperados = {"mao_de_obra": 10, "continuado": 8, "fornecimento": 8, "escopo": 8}
        for i, (tipo, n) in enumerate(esperados.items(), 1):
            cid = _contrato(con, s, numero=str(i), tipo=tipo)
            k1 = checklists.abrir(con, cid, HOJE)
            k2 = checklists.abrir(con, cid, HOJE.replace(day=1))
            k3 = checklists.abrir(con, cid, HOJE)
            assert k1 == k2 == k3
            comp = con.execute("select competencia from checklists where id=%s", (k1,)).fetchone()["competencia"]
            assert comp == HOJE.replace(day=1)
            total = con.execute("select count(*) n from checklist_itens where checklist_id=%s", (k1,)).fetchone()["n"]
            assert total == n, tipo
        aberturas = con.execute("select count(*) n from trilha where acao='checklist_aberto'").fetchone()["n"]
        assert aberturas == len(esperados)


# ---------- PNCP ----------

def _contrato_pncp(con, numero="42", **kw):
    s = _sessao(con, email=f"s{numero}@exemplo.invalid")
    kw.setdefault("data_assinatura", HOJE - timedelta(days=30))
    return _contrato(con, s, numero=numero, **kw)


def test_pncp_localizado(banco, monkeypatch):
    chamadas = []

    def handler(req):
        chamadas.append(dict(req.url.params))
        return _resposta([_item(CNPJ, "42/2026", HOJE.year, valor=100000.0)])

    monkeypatch.setattr(pncp, "_TRANSPORTE", httpx.MockTransport(handler))
    with db.transacao() as con:
        cid = _contrato_pncp(con, "42")
        assert pncp.conferir(con, cid) == "localizado"
    c = _situacao(cid)
    assert c["pncp_situacao"] == "localizado"
    assert c["pncp_controle"] == "990000000001-1-000001/2026"
    assert c["pncp_valor_global"] == Decimal("100000")
    assert c["pncp_vigencia_fim"] == date(2027, 12, 31)
    assert c["pncp_verificado_em"] is not None
    assert c["valor_global"] == Decimal("100000")          # cadastro não é alterado
    assert chamadas[0]["cnpjOrgao"] == seed.cnpj_com_dv("990000000001")
    assert chamadas[0]["tamanhoPagina"] == "500"
    assert len(chamadas[0]["dataInicial"]) == 8


def test_pncp_nao_localizado_percorre_janelas_e_paginas(banco, monkeypatch):
    chamadas = []
    primeira = (HOJE - timedelta(days=500)).replace(day=1).strftime("%Y%m%d")

    def handler(req):
        p = req.url.params
        assert p["codigoUnidadeAdministrativa"] == "160482"
        chamadas.append((int(p["pagina"]), p["dataInicial"]))
        if p["dataInicial"] == primeira:
            return _resposta([_item(seed.cnpj_com_dv("880000000077"), "42/2026", HOJE.year)], total=3)
        return httpx.Response(204)

    monkeypatch.setattr(pncp, "_TRANSPORTE", httpx.MockTransport(handler))
    with db.transacao() as con:
        cid = _contrato_pncp(con, "42", data_assinatura=HOJE - timedelta(days=500))
        con.execute("update contratos set unidade_codigo='160482' where id=%s", (cid,))
        assert pncp.conferir(con, cid) == "nao_localizado"
    assert chamadas[:3] == [(1, primeira), (2, primeira), (3, primeira)]
    meses = [ini for _, ini in chamadas[2:]]        # um pedido por mês, sem lacuna, até o mês atual
    assert meses == sorted(set(meses)) and meses[-1] == HOJE.replace(day=1).strftime("%Y%m%d")
    inicio = HOJE - timedelta(days=500)
    assert len(meses) == (HOJE.year - inicio.year) * 12 + HOJE.month - inicio.month + 1
    c = _situacao(cid)
    assert c["pncp_situacao"] == "nao_localizado"
    assert c["pncp_controle"] is None and c["pncp_valor_global"] is None and c["pncp_vigencia_fim"] is None
    assert c["pncp_verificado_em"] is not None


def test_pncp_erro_500_nao_altera_nada(banco, monkeypatch):
    tentativas = []

    def handler(req):
        tentativas.append(1)
        return httpx.Response(500)

    monkeypatch.setattr(pncp, "_TRANSPORTE", httpx.MockTransport(handler))
    with db.transacao() as con:
        cid = _contrato_pncp(con, "42")
        with pytest.raises(pncp.ErroConsulta):
            pncp.conferir(con, cid)
    assert len(tentativas) == pncp.TENTATIVAS
    c = _situacao(cid)
    assert c["pncp_situacao"] == "nao_verificado"
    assert c["pncp_verificado_em"] is None
    with db.transacao() as con:
        assert con.execute("select count(*) n from trilha where acao='pncp_conferido'").fetchone()["n"] == 0


def test_pncp_json_inesperado_nao_altera_nada(banco, monkeypatch):
    monkeypatch.setattr(pncp, "_TRANSPORTE", httpx.MockTransport(lambda req: httpx.Response(200, json={"x": 1})))
    with db.transacao() as con:
        cid = _contrato_pncp(con, "42")
        with pytest.raises(pncp.ErroConsulta):
            pncp.conferir(con, cid)
    assert _situacao(cid)["pncp_verificado_em"] is None


@pytest.mark.parametrize("cadastro,publicado", [("0042", "42/2026"), ("42", "00042/2026")])
def test_pncp_numero_com_zeros_a_esquerda(banco, monkeypatch, cadastro, publicado):
    monkeypatch.setattr(pncp, "_TRANSPORTE",
                        httpx.MockTransport(lambda req: _resposta([_item(CNPJ, publicado, HOJE.year)])))
    with db.transacao() as con:
        cid = _contrato_pncp(con, cadastro)
        assert pncp.conferir(con, cid) == "localizado"


def test_pncp_cache_evita_nova_consulta_do_mesmo_orgao(banco, monkeypatch):
    chamadas = []

    def handler(req):
        chamadas.append(1)
        return httpx.Response(204)

    monkeypatch.setattr(pncp, "_TRANSPORTE", httpx.MockTransport(handler))
    with db.transacao() as con:
        a = _contrato_pncp(con, "41")
        b = _contrato_pncp(con, "43")
        assert pncp.conferir(con, a) == "nao_localizado"
        n = len(chamadas)
        assert pncp.conferir(con, b) == "nao_localizado"
    assert len(chamadas) == n


def test_pncp_sem_orgao_ou_assinatura_levanta_valueerror(banco):
    with db.transacao() as con:
        s = _sessao(con)
        sem_orgao = _contrato(con, s, numero="1", orgao_cnpj=None, data_assinatura=HOJE)
        sem_data = _contrato(con, s, numero="2", data_assinatura=None)
        with pytest.raises(ValueError, match="CNPJ do órgão"):
            pncp.conferir(con, sem_orgao)
        with pytest.raises(ValueError, match="data de assinatura"):
            pncp.conferir(con, sem_data)


# ---------- importação ----------

CAB = ("numero;ano;objeto;tipo;contratada;cnpj_contratada;cnpj_orgao;processo_sei;valor_global;valor_mensal;"
       "data_assinatura;vigencia_inicio;vigencia_fim;contratacao_direta;essencial;garantia_exigida;saldo_empenho;saldo_data")


def _bytes(linhas, enc="utf-8-sig"):
    return ("\n".join(linhas) + "\n").encode(enc)


def test_importacao_formatos_utf8_e_cp1252(banco):
    utf8 = _bytes([CAB,
                   f"001;2026;Objeto um;continuado;Empresa Fictícia Um Ltda;{CNPJ};{ORGAO};SEI-1;R$ 1.234,56;;"
                   "01/02/2026;01/02/2026;31/12/2027;não;sim;s;;",
                   f"002;2026;Objeto dois;fornecimento;Empresa Fictícia Dois Ltda;{CNPJ};{ORGAO};SEI-2;1234.56;100,00;"
                   "2026-02-01;2026-02-01;2027-12-31;n;x;;R$ 500.000,00;31/12/2026"])
    with db.transacao() as con:
        r = importacao.analisar(con, utf8)
    assert r["erros"] == []
    assert [n["linha"] for n in r["novos"]] == [2, 3]

    cp = ("Número,Ano,Objeto,Tipo,Contratada,CNPJ contratada,CNPJ órgão,Processo SEI,Valor global,Valor mensal,"
          "Data assinatura,Vigência início,Vigência fim,Contratação direta,Essencial,Garantia exigida,"
          "Saldo empenho,Saldo data\n"
          f"003,2026,Órgão de teste à vista,escopo,Empresa Fictícia Três Ltda,{CNPJ},{ORGAO},,1234.56,,"
          "2026-02-01,2026-02-01,2027-12-31,não,não,não,,\n")
    with db.transacao() as con:
        r2 = importacao.analisar(con, cp.encode("cp1252"))
    assert r2["erros"] == []
    assert len(r2["novos"]) == 1


def test_importacao_erros_por_linha(banco):
    with db.transacao() as con:
        linhas = [
            CAB,
            f"001;2026;Objeto um;continuado;Empresa Um Ltda;{CNPJ};{ORGAO};;1000;;01/02/2026;01/02/2026;31/12/2027;;;;;",
            f"002;2026;Objeto dois;continuado;Empresa Dois Ltda;{CNPJ};{ORGAO};;1000;;01/02/2026;01/02/2026;32/13/2027;;;;;",
            f"003;2026;Objeto três;continuado;Empresa Três Ltda;11111111111111;{ORGAO};;1000;;01/02/2026;01/02/2026;31/12/2027;;;;;",
            f"004;2026;Objeto quatro;continuado;Empresa Quatro Ltda;{CNPJ};{ORGAO};;abc;;01/02/2026;01/02/2026;31/12/2027;;;;;",
            f"001;2026;Objeto repetido;continuado;Empresa Um Ltda;{CNPJ};{ORGAO};;1000;;01/02/2026;01/02/2026;31/12/2027;;;;;",
        ]
        r = importacao.analisar(con, _bytes(linhas))
    assert [n["linha"] for n in r["novos"]] == [2]
    por_linha = {}
    for e in r["erros"]:
        por_linha.setdefault(e["linha"], []).append(e["mensagem"])
    assert set(por_linha) == {3, 4, 5, 6}
    assert "data" in por_linha[3][0]
    assert "CNPJ" in por_linha[4][0]
    assert "valor" in por_linha[5][0]
    assert "repetida" in por_linha[6][0] and "linha 2" in por_linha[6][0]


def test_importacao_divergencia_nao_sobrescreve_cadastro(banco):
    with db.transacao() as con:
        secao = _sessao(con)
        cid = _contrato(con, secao, numero="001", ano=2026, valor_global=Decimal("1000"),
                        vigencia_inicio=date(2026, 2, 1), vigencia_fim=date(2027, 12, 31),
                        data_assinatura=date(2026, 2, 1))
        linha = (f"001;2026;Objeto;continuado;Empresa Fictícia Teste Ltda;{CNPJ};{ORGAO};;1.500,00;;"
                 "01/02/2026;01/02/2026;31/12/2027;não;não;não;R$ 500.000,00;31/12/2026")
        dados = _bytes([CAB, linha])
        an = importacao.analisar(con, dados)
        assert an["novos"] == [] and an["iguais"] == []
        assert len(an["alterados"]) == 1
        assert any("valor global" in x for x in an["alterados"][0]["diferencas"])
        res = importacao.aplicar(con, secao, dados)
        assert res["criados"] == 0 and res["conferidos"] == 1 and res["erros"] == []
        c = con.execute("select * from contratos where id=%s", (cid,)).fetchone()
        assert c["valor_global"] == Decimal("1000.00")
        assert c["planilha_valor_global"] == Decimal("1500.00")
        assert c["planilha_importada_em"] is not None
        assert c["saldo_empenho"] == Decimal("500000.00")   # saldo mais novo que o cadastro: atualizado
        regras_abertas = {a["regra"] for a in con.execute("select regra from alertas where contrato_id=%s", (cid,))}
        assert "divergencia" in regras_abertas


def test_importacao_negada_para_consulta(banco):
    with db.transacao() as con:
        consulta = _sessao(con, perfil="consulta", email="consulta@exemplo.invalid")
        with pytest.raises(seguranca.Negado):
            importacao.aplicar(con, consulta, _bytes([CAB]))


def test_modelo_csv_do_sistema_e_valido(banco):
    modelo = (Path(__file__).resolve().parents[1] / "app" / "static" / "modelo-importacao.csv").read_bytes()
    with db.transacao() as con:
        r = importacao.analisar(con, modelo)
    assert r["erros"] == []
    assert len(r["novos"]) == 2


# ---------- seed ----------

def test_seed_dispara_todas_as_regras_e_mantem_trilha(banco):
    resumo = seed.semear()
    assert "12 contratos" in resumo
    with db.transacao() as con:
        abertas = {r["regra"] for r in con.execute(
            "select regra from alertas where status='aberto' and condicao_cessou_em is null")}
        sem_alerta = con.execute(
            "select count(*) n from contratos c where not exists (select 1 from alertas a where a.contrato_id=c.id"
            " and a.status='aberto' and a.condicao_cessou_em is null)").fetchone()["n"]
        total = con.execute("select count(*) n from contratos").fetchone()["n"]
        integra = db.verificar_trilha(con)
    assert set(regras.NOMES_REGRAS) <= abertas, set(regras.NOMES_REGRAS) - abertas
    assert sem_alerta >= 3
    assert total == 12
    assert integra["integra"] is True


def test_seed_recusa_banco_com_contratos(banco):
    seed.semear()
    with pytest.raises(RuntimeError, match="Já há contratos"):
        seed.semear()


def test_seed_recusa_sem_modo_demonstracao(banco, monkeypatch):
    monkeypatch.setattr(config, "MODO_DEMONSTRACAO", False)
    with pytest.raises(RuntimeError, match="MODO_DEMONSTRACAO"):
        seed.semear()
