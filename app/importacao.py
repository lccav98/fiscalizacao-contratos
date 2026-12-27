"""Importação da planilha de controle (modelo CSV) para cadastro e conferência de contratos.

Regra: contrato já cadastrado não tem o cadastro alterado pela planilha. Os valores da planilha
ficam em planilha_*, e a regra de divergência alerta a diferença.
"""
import csv
import io
import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation

from . import config, motor, seguranca, servicos
from .db import auditar
from .regras import br, reais

OBRIGATORIAS = ("numero", "ano", "objeto", "tipo", "contratada", "cnpj_contratada",
                "valor_global", "vigencia_inicio", "vigencia_fim")
ROTULOS = {"numero": "número", "ano": "ano", "tipo": "tipo", "valor_global": "valor global",
           "valor_mensal": "valor mensal", "data_assinatura": "data de assinatura",
           "vigencia_inicio": "início da vigência", "vigencia_fim": "fim da vigência",
           "contratacao_direta": "contratação direta", "essencial": "essencial",
           "garantia_exigida": "garantia exigida", "saldo_empenho": "saldo de empenho",
           "saldo_data": "data do saldo", "cnpj_contratada": "CNPJ da contratada",
           "cnpj_orgao": "CNPJ do órgão"}
SIM = {"sim", "s", "x", "y", "yes", "1", "true"}
NAO = {"nao", "n", "0", "false", ""}


def _norm(s) -> str:
    """Cabeçalho e códigos: sem acento, minúsculo, espaços e hífens viram '_'."""
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[\s\-]+", "_", s.strip().lower())


def _texto_csv(conteudo) -> str:
    if isinstance(conteudo, str):
        return conteudo.lstrip("\ufeff")
    try:
        return conteudo.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return conteudo.decode("cp1252")
        except UnicodeDecodeError:
            raise ValueError("O arquivo não está em UTF-8 nem em cp1252.")


def _separador(texto: str) -> str:
    primeira = next((l for l in texto.splitlines() if l.strip()), "")
    return ";" if primeira.count(";") >= primeira.count(",") else ","


def _data(s: str) -> date:
    s = s.strip()
    try:
        if re.fullmatch(r"\d{2}/\d{2}/\d{4}", s):
            d, m, a = (int(x) for x in s.split("/"))
            return date(a, m, d)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return date.fromisoformat(s)
    except ValueError:
        pass
    raise ValueError(f"'{s}' não é data válida (use dd/mm/aaaa)")


def _valor(s: str):
    s = s.strip().replace("R$", "").replace("\xa0", "").replace(" ", "")
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        v = Decimal(s)
    except InvalidOperation:
        raise ValueError(f"'{s}' não é valor")
    if not v.is_finite():
        raise ValueError(f"'{s}' não é valor")
    return v.quantize(Decimal("0.01"))


def _inteiro(s: str):
    s = s.strip()
    if not s:
        return None
    if not s.isdigit():
        raise ValueError(f"'{s}' não é número")
    return int(s)


def _sim_nao(s: str) -> bool:
    v = _norm(s)
    if v in SIM:
        return True
    if v in NAO:
        return False
    raise ValueError(f"'{s.strip()}' não é sim ou não")


def _linha(valores: dict) -> tuple[dict | None, list[str]]:
    """Converte uma linha. Devolve (dados validados ou None, lista de mensagens de erro)."""
    erros = []

    def campo(nome, conversor):
        bruto = valores.get(nome, "") or ""
        try:
            return conversor(bruto)
        except ValueError as e:
            erros.append(f"{ROTULOS.get(nome, nome)}: {e}.")
            return None

    d = {
        "numero": (valores.get("numero") or "").strip(),
        "ano": campo("ano", _inteiro),
        "objeto": (valores.get("objeto") or "").strip(),
        "tipo": _norm(valores.get("tipo")),
        "contratada_nome": (valores.get("contratada") or "").strip(),
        "contratada_cnpj": (valores.get("cnpj_contratada") or "").strip(),
        "orgao_cnpj": (valores.get("cnpj_orgao") or "").strip() or None,
        "unidade_codigo": (valores.get("uasg") or "").strip() or None,
        "processo_sei": (valores.get("processo_sei") or "").strip() or None,
        "valor_global": campo("valor_global", _valor),
        "valor_mensal": campo("valor_mensal", _valor),
        "data_assinatura": campo("data_assinatura", lambda s: _data(s) if s.strip() else None),
        "vigencia_inicio": campo("vigencia_inicio", lambda s: _data(s) if s.strip() else None),
        "vigencia_fim": campo("vigencia_fim", lambda s: _data(s) if s.strip() else None),
        "contratacao_direta": campo("contratacao_direta", _sim_nao),
        "essencial": campo("essencial", _sim_nao),
        "garantia_exigida": campo("garantia_exigida", _sim_nao),
        "saldo_empenho": campo("saldo_empenho", _valor),
        "saldo_data": campo("saldo_data", lambda s: _data(s) if s.strip() else None),
    }
    if erros:
        return None, erros
    try:
        return servicos.validar_contrato(d), []
    except ValueError as e:
        return None, [str(e)]


def _ler(con, conteudo):
    """Lê a planilha sem gravar. Devolve (válidos [(linha, dados)], erros [{linha, mensagem}])."""
    texto = _texto_csv(conteudo)
    leitor = csv.reader(io.StringIO(texto), delimiter=_separador(texto))
    cabecalho, validos, erros, vistos = None, [], [], {}
    for linha in leitor:
        linha_num = leitor.line_num
        if cabecalho is None:
            cabecalho = [_norm(h) for h in linha]
            faltam = [c for c in OBRIGATORIAS if c not in cabecalho]
            if faltam:
                return [], [{"linha": 1, "mensagem": "Faltam colunas: " + ", ".join(faltam) + "."}]
            continue
        if not any(c.strip() for c in linha):
            continue
        valores = dict(zip(cabecalho, linha + [""] * (len(cabecalho) - len(linha))))
        dados, msgs = _linha(valores)
        if msgs:
            erros += [{"linha": linha_num, "mensagem": m} for m in msgs]
            continue
        chave = (dados["numero"], dados["ano"], dados["contratada_cnpj"])
        if chave in vistos:
            erros.append({"linha": linha_num, "mensagem": f"Linha repetida: o contrato {dados['numero']}/"
                                                          f"{dados['ano']} já aparece na linha {vistos[chave]}."})
            continue
        vistos[chave] = linha_num
        validos.append((linha_num, dados))
    if cabecalho is None:
        erros.append({"linha": 1, "mensagem": "A planilha está vazia."})
    return validos, erros


def _existente(con, d):
    return con.execute("select * from contratos where numero=%s and ano=%s and contratada_cnpj=%s",
                       (d["numero"], d["ano"], d["contratada_cnpj"])).fetchone()


def _diferencas(c, d) -> list[str]:
    dif = []
    if Decimal(c["valor_global"]) != d["valor_global"]:
        dif.append(f"valor global: cadastro {reais(c['valor_global'])}, planilha {reais(d['valor_global'])}")
    if d["valor_mensal"] is not None and Decimal(c["valor_mensal"] or 0) != d["valor_mensal"]:
        dif.append(f"valor mensal: cadastro {reais(c['valor_mensal'] or 0)}, planilha {reais(d['valor_mensal'])}")
    if c["vigencia_inicio"] != d["vigencia_inicio"]:
        dif.append(f"início da vigência: cadastro {br(c['vigencia_inicio'])}, planilha {br(d['vigencia_inicio'])}")
    if c["vigencia_fim"] != d["vigencia_fim"]:
        dif.append(f"fim da vigência: cadastro {br(c['vigencia_fim'])}, planilha {br(d['vigencia_fim'])}")
    if d["saldo_empenho"] is not None and d["saldo_data"] and \
            (c["saldo_data"] is None or d["saldo_data"] > c["saldo_data"]):
        if Decimal(c["saldo_empenho"] or 0) != d["saldo_empenho"]:
            dif.append(f"saldo de empenho: cadastro {reais(c['saldo_empenho'] or 0)} em "
                       f"{br(c['saldo_data']) if c['saldo_data'] else 'data não informada'}, "
                       f"planilha {reais(d['saldo_empenho'])} em {br(d['saldo_data'])}")
    return dif


def analisar(con, conteudo) -> dict:
    """Confere a planilha sem gravar nada: novos, alterados (diferem do cadastro), iguais e erros."""
    validos, erros = _ler(con, conteudo)
    novos, alterados, iguais = [], [], []
    for linha, d in validos:
        rotulo = f"{d['numero']}/{d['ano']}"
        c = _existente(con, d)
        if c is None:
            novos.append({"linha": linha, "contrato": rotulo, "contratada": d["contratada_nome"]})
            continue
        dif = _diferencas(c, d)
        if dif:
            alterados.append({"contrato": rotulo, "linha": linha, "diferencas": dif})
        else:
            iguais.append({"contrato": rotulo, "linha": linha})
    return {"novos": novos, "alterados": alterados, "iguais": iguais, "erros": erros}


def aplicar(con, usuario, conteudo) -> dict:
    """Cria os contratos novos e registra a planilha nos já cadastrados. Linhas com erro não são gravadas."""
    seguranca.exigir(con, usuario, "importar")
    validos, erros = _ler(con, conteudo)
    agora = config.agora()
    criados = conferidos = 0
    for _linha_num, d in validos:
        c = _existente(con, d)
        if c is None:
            cid = servicos.salvar_contrato(con, usuario, d)
            criados += 1
        else:
            cid = c["id"]
            conferidos += 1
        con.execute("update contratos set planilha_valor_global=%s, planilha_vigencia_fim=%s,"
                    " planilha_importada_em=%s where id=%s", (d["valor_global"], d["vigencia_fim"], agora, cid))
        if c is not None and d["saldo_empenho"] is not None and d["saldo_data"] and \
                (c["saldo_data"] is None or d["saldo_data"] > c["saldo_data"]):
            try:
                with con.transaction():
                    servicos.atualizar_saldo(con, usuario, cid, d["saldo_empenho"], d["saldo_data"])
            except seguranca.Negado:
                pass
        motor.recalcular(con, cid)
    auditar(con, usuario["id"], "planilha_importada", "planilha", None, None,
            depois={"criados": criados, "conferidos": conferidos, "erros": len(erros)})
    return {"criados": criados, "conferidos": conferidos, "erros": erros}
