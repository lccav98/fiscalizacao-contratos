"""Conferência do contrato na publicação do PNCP (API pública de consulta).

Só grava os campos pncp_*. Falha de consulta levanta ErroConsulta e não altera nada:
falha de consulta nunca vira "não localizado".

A API é lenta para órgãos grandes: em 27/12/2026, um ano do Comando do Exército passou de 55 s e um trimestre de uma
única UASG levou 23 s. Por isso a busca é mês a mês, filtra pela UASG e aproveita o cache entre contratos.
"""
import re
import time
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

import httpx

from . import config
from .db import auditar

URL = "https://pncp.gov.br/api/consulta/v1/contratos"
URL_DIRETA = "https://pncp.gov.br/api/pncp/v1/orgaos/{cnpj}/contratos/{ano}/{seq}"
TAMANHO_PAGINA = 500
CACHE_SEGUNDOS = 3600
TENTATIVAS = 3
ESPERA_BASE = 2.0            # segundos; dobra a cada nova tentativa
USER_AGENT = "fiscalizacao-contratos-piloto"
_TRANSPORTE = None           # substituído nos testes (httpx.MockTransport)
_cache: dict = {}            # (cnpj_orgao, uasg, ini, fim, pagina) -> (instante, corpo ou None para 204)


class ErroConsulta(RuntimeError):
    """A consulta ao PNCP falhou. Nada foi gravado no contrato."""


def _alfanum(s) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", str(s or "")).upper()


def _numero_normalizado(s) -> str:
    """Ignora sufixo '/ano', pontuação e zeros à esquerda: 0042 == 42/2026 == 00042/2026."""
    s = re.sub(r"/\s*\d{4}\s*$", "", str(s or "").strip())
    return re.sub(r"[^0-9A-Za-z]", "", s).lstrip("0").upper()


def _janelas(inicio: date, fim: date):
    """Meses de calendário, iguais para todos os contratos, para o cache ser aproveitado."""
    atual = inicio.replace(day=1)
    while atual <= fim:
        proximo = (atual.replace(day=28) + timedelta(days=4)).replace(day=1)
        yield atual, min(proximo - timedelta(days=1), fim)
        atual = proximo


def _validar(corpo):
    if not isinstance(corpo, dict) or not isinstance(corpo.get("data"), list) \
            or not isinstance(corpo.get("totalPaginas"), int):
        raise ErroConsulta("Resposta do PNCP fora do formato esperado.")
    return corpo


def pedir(cliente, url, params, fonte="PNCP", tentativas=TENTATIVAS):
    """GET com novas tentativas em 429, 5xx e falha de rede. Devolve o JSON, ou None em 204 (vazio)."""
    motivo = "sem resposta"
    for tentativa in range(tentativas):
        try:
            r = cliente.get(url, params=params)
        except httpx.TransportError as e:            # inclui timeout
            motivo = f"sem resposta ({type(e).__name__})"
        else:
            if r.status_code == 204:
                return None
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError:
                    raise ErroConsulta(f"Resposta do {fonte} não é JSON válido.")
            if r.status_code == 429 or r.status_code >= 500:
                motivo = f"HTTP {r.status_code}" + (" (limite de consultas)" if r.status_code == 429 else "")
            else:
                raise ErroConsulta(f"{fonte} recusou a consulta: HTTP {r.status_code}.")
        if tentativa < tentativas - 1:
            time.sleep(ESPERA_BASE * 2 ** tentativa)
    raise ErroConsulta(f"{fonte} indisponível após {tentativas} tentativa(s): {motivo}.")


def _buscar(cliente, cnpj_orgao, uasg, ini, fim, pagina):
    """Devolve o corpo validado da página, ou None quando o PNCP responde 204 (vazio)."""
    chave = (cnpj_orgao, uasg, ini, fim, pagina)
    hit = _cache.get(chave)
    if hit and time.monotonic() - hit[0] < CACHE_SEGUNDOS:
        return hit[1]
    params = {"dataInicial": ini.strftime("%Y%m%d"), "dataFinal": fim.strftime("%Y%m%d"),
              "cnpjOrgao": cnpj_orgao, "pagina": pagina, "tamanhoPagina": TAMANHO_PAGINA}
    if uasg:
        params["codigoUnidadeAdministrativa"] = uasg
    corpo = pedir(cliente, URL, params)
    if corpo is not None:
        _validar(corpo)
    _cache[chave] = (time.monotonic(), corpo)
    return corpo


def _pelo_controle(cliente, controle):
    """Busca direta pelo número de controle (ex.: 00394452000103-2-000071/2026). None se não der para confirmar."""
    m = re.fullmatch(r"(\w{14})-2-(\d+)/(\d{4})", controle or "")
    if not m:
        return None
    try:
        return pedir(cliente, URL_DIRETA.format(cnpj=m[1], ano=m[3], seq=int(m[2])), {}, tentativas=1)
    except ErroConsulta:
        return None                                  # a busca por período decide


def _casa(item, cnpj, numero, ano) -> bool:
    if not isinstance(item, dict):
        return False
    try:
        ano_item = int(item.get("anoContrato"))
    except (TypeError, ValueError):
        return False
    return (ano_item == int(ano)
            and _alfanum(item.get("niFornecedor")) == _alfanum(cnpj)
            and _numero_normalizado(item.get("numeroContratoEmpenho")) == _numero_normalizado(numero))


def _decimal(v):
    try:
        return None if v is None else Decimal(str(v))
    except InvalidOperation:
        return None


def _data(v):
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def conferir(con, contrato_id: int) -> str:
    """Consulta o PNCP e grava o resultado nos campos pncp_*. Devolve 'localizado' ou 'nao_localizado'."""
    c = con.execute("select * from contratos where id=%s", (contrato_id,)).fetchone()
    if c is None:
        raise LookupError("Contrato não encontrado")
    if not c["orgao_cnpj"]:
        raise ValueError("Informe o CNPJ do órgão do contrato para conferir no PNCP.")
    if not c["data_assinatura"]:
        raise ValueError("Informe a data de assinatura do contrato para conferir no PNCP.")
    hoje = config.hoje()
    orgao = _alfanum(c["orgao_cnpj"])
    achado = None
    with httpx.Client(timeout=60.0, headers={"User-Agent": USER_AGENT}, transport=_TRANSPORTE) as cliente:
        for controle in dict.fromkeys((c["pncp_controle"], c["compras_controle_pncp"])):
            item = _pelo_controle(cliente, controle)
            if _casa(item, c["contratada_cnpj"], c["numero"], c["ano"]):
                achado = item
                break
        for ini, fim in [] if achado else _janelas(min(c["data_assinatura"], hoje), hoje):
            pagina = 1
            while True:
                corpo = _buscar(cliente, orgao, c["unidade_codigo"], ini, fim, pagina)
                if corpo is None:
                    break
                achado = next((i for i in corpo["data"] if _casa(i, c["contratada_cnpj"], c["numero"], c["ano"])), None)
                if achado or pagina >= corpo["totalPaginas"]:
                    break
                pagina += 1
            if achado:
                break
    if achado:
        nova = {"pncp_situacao": "localizado", "pncp_controle": achado.get("numeroControlePNCP"),
                "pncp_valor_global": _decimal(achado.get("valorGlobal")),
                "pncp_vigencia_fim": _data(achado.get("dataVigenciaFim"))}
    else:
        nova = {"pncp_situacao": "nao_localizado", "pncp_controle": None,
                "pncp_valor_global": None, "pncp_vigencia_fim": None}
    antes = {k: c[k] for k in nova}
    con.execute(
        "update contratos set pncp_situacao=%(pncp_situacao)s, pncp_controle=%(pncp_controle)s,"
        " pncp_valor_global=%(pncp_valor_global)s, pncp_vigencia_fim=%(pncp_vigencia_fim)s,"
        " pncp_verificado_em=now() where id=%(id)s",
        {**nova, "id": contrato_id})
    if antes != nova:
        auditar(con, None, "pncp_conferido", "contrato", contrato_id, contrato_id, antes=antes, depois=nova)
    return nova["pncp_situacao"]
