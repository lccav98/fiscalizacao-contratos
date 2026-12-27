"""Conferência do contrato no Compras.gov.br Dados Abertos (API pública, somente leitura).

Só grava os campos compras_* e orgao_codigo. Falha de consulta levanta ErroConsulta e não altera nada.

Os empenhos entram apenas como referência (número e data de emissão). Os valores da API não servem para calcular
saldo: em consulta de 27/12/2026, vários empenhos vinham com "a liquidar" negativo.
"""
from datetime import date

import httpx
from psycopg.types.json import Jsonb

from .db import auditar
from .pncp import USER_AGENT, ErroConsulta, _alfanum, _data, _decimal, _numero_normalizado, pedir

URL = "https://dadosabertos.compras.gov.br"
_TRANSPORTE = None           # substituído nos testes (httpx.MockTransport)


def _listar(cliente, caminho, **params) -> list[dict]:
    itens, pagina = [], 1
    while True:
        corpo = pedir(cliente, URL + caminho, {**params, "pagina": pagina}, "Compras.gov.br")
        if corpo is None:
            return itens
        if not isinstance(corpo, dict) or not isinstance(corpo.get("resultado"), list) \
                or not isinstance(corpo.get("totalPaginas"), int):
            raise ErroConsulta("Resposta do Compras.gov.br fora do formato esperado.")
        itens += corpo["resultado"]
        if pagina >= corpo["totalPaginas"]:
            return itens
        pagina += 1


def _orgao_da_uasg(cliente, uasg: str) -> str:
    for u in _listar(cliente, "/modulo-uasg/1_consultarUasg", codigoUasg=uasg, statusUasg="true"):
        if str(u.get("codigoUasg")) == uasg and u.get("codigoOrgao"):
            return str(u["codigoOrgao"])
    raise ValueError(f"A UASG {uasg} não foi encontrada entre as ativas no Compras.gov.br. Confira o código.")


def _escolher(itens, c) -> dict | None:
    """Mesmo fornecedor, número e ano. Havendo mais de um, vale o da UASG do contrato."""
    def casa(i):
        numero, _, ano = str(i.get("numeroContrato") or "").rpartition("/")
        return (not i.get("contratoExcluido") and ano == str(c["ano"])
                and _numero_normalizado(numero) == _numero_normalizado(c["numero"])
                and _alfanum(i.get("niFornecedor")) == _alfanum(c["contratada_cnpj"]))
    achados = [i for i in itens if casa(i)]
    if len(achados) > 1:
        achados = [i for i in achados if c["unidade_codigo"] in
                   (i.get("codigoUnidadeGestora"), i.get("codigoUnidadeGestoraOrigemContrato"))]
        if len(achados) != 1:
            raise ErroConsulta("Há mais de um contrato com este número e fornecedor no Compras.gov.br.")
    return achados[0] if achados else None


def conferir(con, contrato_id: int) -> str:
    """Consulta o Compras.gov.br e grava os campos compras_*. Devolve 'localizado' ou 'nao_localizado'."""
    c = con.execute("select * from contratos where id=%s", (contrato_id,)).fetchone()
    if c is None:
        raise LookupError("Contrato não encontrado")
    if not c["unidade_codigo"]:
        raise ValueError("Informe a UASG do contrato para conferir no Compras.gov.br.")
    with httpx.Client(timeout=60.0, headers={"User-Agent": USER_AGENT}, transport=_TRANSPORTE) as cliente:
        # Consulta sempre: a UASG do cadastro pode ter sido corrigida desde a última conferência.
        orgao = _orgao_da_uasg(cliente, c["unidade_codigo"])
        achado = None
        # A API exige o período de início da vigência e aceita no máximo 365 dias por consulta.
        for ano in dict.fromkeys((c["vigencia_inicio"].year, c["ano"], c["ano"] + 1)):
            achado = _escolher(_listar(
                cliente, "/modulo-contratos/1_consultarContratos", tamanhoPagina=100, codigoOrgao=orgao,
                niFornecedor=_alfanum(c["contratada_cnpj"]), dataVigenciaInicialMin=date(ano, 1, 1).isoformat(),
                dataVigenciaInicialMax=date(ano, 12, 31).isoformat()), c)
            if achado:
                break
        empenhos = []
        if achado and achado.get("numeroControlePncpContrato"):
            for e in _listar(cliente, "/modulo-contratos/4_consultarEmpenho", tamanhoPagina=100,
                             numeroControlePncpContrato=achado["numeroControlePncpContrato"]):
                if e.get("numeroEmpenho"):
                    empenhos.append({"numero": str(e["numeroEmpenho"]), "emissao": str(e.get("dataEmissaoEmpenho") or "")[:10]})
            empenhos.sort(key=lambda e: (e["emissao"], e["numero"]))
    achado = achado or {}
    nova = {"orgao_codigo": orgao, "compras_situacao": "localizado" if achado else "nao_localizado",
            "compras_controle_pncp": achado.get("numeroControlePncpContrato") or None,
            "compras_valor_global": _decimal(achado.get("valorGlobal")),
            "compras_vigencia_fim": _data(achado.get("dataVigenciaFinal")), "compras_empenhos": empenhos}
    antes = {k: c[k] for k in nova}
    con.execute("update contratos set orgao_codigo=%s,compras_situacao=%s,compras_controle_pncp=%s,"
                "compras_valor_global=%s,compras_vigencia_fim=%s,compras_empenhos=%s,compras_verificado_em=now()"
                " where id=%s", (*list(nova.values())[:-1], Jsonb(empenhos), contrato_id))
    if antes != nova:
        auditar(con, None, "compras_conferido", "contrato", contrato_id, contrato_id, antes=antes, depois=nova)
    return nova["compras_situacao"]
