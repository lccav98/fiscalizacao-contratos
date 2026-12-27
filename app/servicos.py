"""Todas as gravações do sistema. Cada função confere permissão, grava, registra na trilha e recalcula alertas.

As telas nunca gravam direto no banco: chamam estas funções. ValueError traz mensagem pronta para o usuário.
"""
import hashlib
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from psycopg import sql

from . import config, motor
from .db import auditar
from .regras import calcular_imr
from .seguranca import PERFIS, exigir, hash_senha

CAMPOS_CONTRATO = ("numero", "ano", "objeto", "tipo", "contratada_nome", "contratada_cnpj", "orgao_cnpj", "unidade_codigo",
                   "processo_sei", "valor_global", "valor_mensal", "data_assinatura", "vigencia_inicio",
                   "vigencia_fim", "contratacao_direta", "essencial", "nova_contratacao_andamento",
                   "garantia_exigida", "saldo_empenho", "saldo_data", "imr_teto_pct")
OBRIGATORIOS = {"numero": "número", "ano": "ano", "objeto": "objeto", "tipo": "tipo",
                "contratada_nome": "contratada", "contratada_cnpj": "CNPJ", "valor_global": "valor global",
                "vigencia_inicio": "início da vigência", "vigencia_fim": "fim da vigência"}
ROTULOS_ATO = {**OBRIGATORIOS, "saldo_empenho": "saldo de empenho", "saldo_data": "data do saldo",
               "valor_mensal": "valor mensal", "nova_contratacao_andamento": "nova contratação em andamento",
               "essencial": "serviço essencial", "garantia_exigida": "garantia exigida",
               "data_assinatura": "data de assinatura", "contratacao_direta": "contratação direta",
               "processo_sei": "processo SEI", "orgao_cnpj": "CNPJ do órgão", "unidade_codigo": "UASG", "imr_teto_pct": "teto do IMR"}
MIMES = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG", "image/webp": b"RIFF", "application/pdf": b"%PDF"}
MAX_ANEXO = 10 * 1024 * 1024


def cnpj_valido(cnpj: str) -> bool:
    """Aceita o CNPJ numérico e o alfanumérico (valor do caractere = código ASCII − 48)."""
    c = re.sub(r"[.\-/\s]", "", cnpj or "").upper()
    if not re.fullmatch(r"[0-9A-Z]{12}\d{2}", c) or len(set(c)) == 1:
        return False
    v = [ord(x) - 48 for x in c]
    for n in (12, 13):
        pesos = ([5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2] if n == 12 else [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
        r = sum(a * b for a, b in zip(v, pesos)) % 11
        if v[n] != (0 if r < 2 else 11 - r):
            return False
    return True


def so_cnpj(cnpj: str) -> str:
    return re.sub(r"[.\-/\s]", "", cnpj or "").upper()


def _texto(v, nome, minimo=1):
    v = (v or "").strip()
    if len(v) < minimo:
        raise ValueError(f"Preencha {nome}." if minimo == 1 else f"Descreva melhor {nome} (mínimo de {minimo} caracteres).")
    return v


def _um(con, consulta, args, nome="Registro"):
    r = con.execute(consulta, args).fetchone()
    if not r:
        raise LookupError(f"{nome} não encontrado")
    return r


# ---------- cadastro ----------

def validar_contrato(d: dict) -> dict:
    d = {k: (v.strip() or None if isinstance(v, str) else v) for k, v in d.items() if k in CAMPOS_CONTRATO}
    faltam = [n for k, n in OBRIGATORIOS.items() if d.get(k) in (None, "")]
    if faltam:
        raise ValueError("Preencha: " + ", ".join(faltam) + ".")
    if not cnpj_valido(d["contratada_cnpj"]):
        raise ValueError("CNPJ da contratada inválido.")
    d["contratada_cnpj"] = so_cnpj(d["contratada_cnpj"])
    if d.get("orgao_cnpj"):
        if not cnpj_valido(d["orgao_cnpj"]):
            raise ValueError("CNPJ do órgão inválido.")
        d["orgao_cnpj"] = so_cnpj(d["orgao_cnpj"])
    if d.get("unidade_codigo") and not re.fullmatch(r"\d{1,10}", d["unidade_codigo"]):
        raise ValueError("A UASG tem só números.")
    if d["vigencia_fim"] < d["vigencia_inicio"]:
        raise ValueError("O fim da vigência é anterior ao início.")
    if d["tipo"] not in ("mao_de_obra", "continuado", "fornecimento", "escopo"):
        raise ValueError("Tipo de objeto inválido.")
    for k in ("valor_global", "valor_mensal", "saldo_empenho"):
        if d.get(k) is not None and Decimal(d[k]) < 0:
            raise ValueError("Valores não podem ser negativos.")
    return d


def salvar_contrato(con, usuario, dados: dict, contrato_id=None) -> int:
    """Cria (sem contrato_id) ou altera. Na alteração, só os campos enviados mudam."""
    mud = {}
    if contrato_id is None:
        exigir(con, usuario, "importar")
        d = validar_contrato(dados)
        if con.execute("select 1 from contratos where numero=%s and ano=%s and contratada_cnpj=%s",
                       (d["numero"], d["ano"], d["contratada_cnpj"])).fetchone():
            raise ValueError(f"O contrato {d['numero']}/{d['ano']} desta contratada já está cadastrado.")
        cols = list(d)
        contrato_id = con.execute(
            sql.SQL("insert into contratos ({}) values ({}) returning id").format(
                sql.SQL(",").join(map(sql.Identifier, cols)), sql.SQL(",").join(sql.Placeholder() * len(cols))),
            [d[k] for k in cols]).fetchone()["id"]
        auditar(con, usuario["id"], "contrato_criado", "contrato", contrato_id, contrato_id, depois=d)
    else:
        exigir(con, usuario, "cadastro", contrato_id)
        antigo = _um(con, "select * from contratos where id=%s for update", (contrato_id,), "Contrato")
        d = validar_contrato({**{k: antigo[k] for k in CAMPOS_CONTRATO}, **dados})
        mud = {k: v for k, v in d.items() if v != antigo[k]}
        if mud:
            if "vigencia_fim" in mud:
                mud |= {"decisao_vigencia": None, "decisao_justificativa": None, "decisao_em": None}
            con.execute(sql.SQL("update contratos set {} where id=%s").format(
                sql.SQL(",").join(sql.SQL("{}=%s").format(sql.Identifier(k)) for k in mud)), [*mud.values(), contrato_id])
            auditar(con, usuario["id"], "contrato_alterado", "contrato", contrato_id, contrato_id,
                    antes={k: antigo[k] for k in mud}, depois=mud)
    motor.recalcular(con, contrato_id, ato=(usuario["id"], f"Cadastro atualizado: {', '.join(ROTULOS_ATO.get(k, k) for k in mud if not k.startswith('decisao')) or 'sem mudança'}."))
    return contrato_id


def atualizar_saldo(con, usuario, contrato_id, saldo, data_saldo):
    salvar_contrato(con, usuario, {"saldo_empenho": saldo, "saldo_data": data_saldo}, contrato_id)


def designar(con, usuario, contrato_id, usuario_id, papel, portaria, inicio, fim=None):
    exigir(con, usuario, "designar")
    alvo = _um(con, "select * from usuarios where id=%s and ativo", (usuario_id,), "Usuário")
    if papel not in ("gestor", "fiscal_tecnico", "fiscal_administrativo", "fiscal_setorial"):
        raise ValueError("Papel inválido.")
    if alvo["perfil"] in ("consulta", "admin"):
        raise ValueError("Perfis de consulta e de administração não podem ser designados (segregação de funções).")
    conflito = {"gestor"} if papel != "gestor" else {"fiscal_tecnico", "fiscal_administrativo", "fiscal_setorial"}
    if con.execute("select 1 from designacoes where contrato_id=%s and usuario_id=%s and papel=any(%s) and fim is null",
                   (contrato_id, usuario_id, list(conflito))).fetchone():
        raise ValueError("A mesma pessoa não pode ser gestor e fiscal do mesmo contrato (segregação de funções).")
    if con.execute("select 1 from designacoes where contrato_id=%s and usuario_id=%s and papel=%s and fim is null",
                   (contrato_id, usuario_id, papel)).fetchone():
        raise ValueError("Esta designação já está vigente.")
    d = {"usuario_id": usuario_id, "nome": alvo["nome"], "papel": papel,
         "portaria": _texto(portaria, "a portaria"), "inicio": inicio, "fim": fim}
    i = con.execute("insert into designacoes (contrato_id,usuario_id,papel,portaria,inicio,fim)"
                    " values (%s,%s,%s,%s,%s,%s) returning id",
                    (contrato_id, usuario_id, papel, d["portaria"], inicio, fim)).fetchone()["id"]
    auditar(con, usuario["id"], "designacao", "designacao", i, contrato_id, depois=d)
    motor.recalcular(con, contrato_id, ato=(usuario["id"], f"Designação de {alvo['nome']} registrada."))


def encerrar_designacao(con, usuario, designacao_id, fim):
    d = _um(con, "select * from designacoes where id=%s", (designacao_id,), "Designação")
    exigir(con, usuario, "designar")
    if fim < d["inicio"]:
        raise ValueError("O fim da designação é anterior ao início.")
    con.execute("update designacoes set fim=%s where id=%s", (fim, designacao_id))
    auditar(con, usuario["id"], "designacao_encerrada", "designacao", designacao_id, d["contrato_id"], antes=d, depois={"fim": fim})
    motor.recalcular(con, d["contrato_id"], ato=(usuario["id"], "Designação encerrada."))


def salvar_garantia(con, usuario, contrato_id, tipo, valor, validade, referencia=None):
    exigir(con, usuario, "garantia_certidao", contrato_id)
    d = {"tipo": _texto(tipo, "o tipo da garantia"), "valor": valor, "validade": validade, "referencia": referencia}
    i = con.execute("insert into garantias (contrato_id,tipo,valor,validade,referencia) values (%s,%s,%s,%s,%s) returning id",
                    (contrato_id, *d.values())).fetchone()["id"]
    auditar(con, usuario["id"], "garantia_registrada", "garantia", i, contrato_id, depois=d)
    motor.recalcular(con, contrato_id, ato=(usuario["id"], f"Garantia registrada: {d['tipo']}, validade {validade:%d/%m/%Y}."))


def salvar_certidao(con, usuario, contrato_id, tipo, validade=None, referencia=None):
    """Cria a certidão exigida ou atualiza sua validade."""
    exigir(con, usuario, "garantia_certidao", contrato_id)
    tipo = _texto(tipo, "o tipo da certidão")
    antes = con.execute("select validade,referencia from certidoes where contrato_id=%s and tipo=%s", (contrato_id, tipo)).fetchone()
    i = con.execute("insert into certidoes (contrato_id,tipo,validade,referencia) values (%s,%s,%s,%s)"
                    " on conflict (contrato_id,tipo) do update set validade=excluded.validade,"
                    " referencia=excluded.referencia, atualizado_em=now() returning id",
                    (contrato_id, tipo, validade, referencia)).fetchone()["id"]
    auditar(con, usuario["id"], "certidao_registrada", "certidao", i, contrato_id, antes=antes,
            depois={"tipo": tipo, "validade": validade, "referencia": referencia})
    motor.recalcular(con, contrato_id, ato=(usuario["id"], f"Certidão {tipo} atualizada."))


def registrar_aditivo(con, usuario, contrato_id, tipo, numero, data, descricao, nova_vigencia_fim=None,
                      novo_valor_global=None, novo_valor_mensal=None):
    """Registra o aditivo ou apostilamento já assinado e atualiza vigência e valores do cadastro."""
    exigir(con, usuario, "cadastro", contrato_id)
    d = {"tipo": tipo, "numero": _texto(numero, "o número do aditivo"), "data": data,
         "descricao": _texto(descricao, "a descrição"), "nova_vigencia_fim": nova_vigencia_fim,
         "novo_valor_global": novo_valor_global, "novo_valor_mensal": novo_valor_mensal}
    if tipo == "prorrogacao" and not nova_vigencia_fim:
        raise ValueError("Informe o novo fim da vigência.")
    i = con.execute("insert into aditivos (contrato_id,tipo,numero,data,descricao,nova_vigencia_fim,novo_valor_global,"
                    "novo_valor_mensal) values (%s,%s,%s,%s,%s,%s,%s,%s) returning id", (contrato_id, *d.values())).fetchone()["id"]
    auditar(con, usuario["id"], "aditivo_registrado", "aditivo", i, contrato_id, depois=d)
    mud = {"vigencia_fim": nova_vigencia_fim, "valor_global": novo_valor_global, "valor_mensal": novo_valor_mensal}
    salvar_contrato(con, usuario, {k: v for k, v in mud.items() if v is not None}, contrato_id)


def decidir_vigencia(con, usuario, contrato_id, decisao, justificativa):
    exigir(con, usuario, "decidir_vigencia", contrato_id)
    if decisao not in ("prorrogar", "encerrar"):
        raise ValueError("Escolha prorrogar ou encerrar.")
    j = _texto(justificativa, "a justificativa", 10)
    con.execute("update contratos set decisao_vigencia=%s,decisao_justificativa=%s,decisao_em=%s where id=%s",
                (decisao, j, config.hoje(), contrato_id))
    auditar(con, usuario["id"], "decisao_vigencia", "contrato", contrato_id, contrato_id,
            depois={"decisao": decisao, "justificativa": j})
    motor.recalcular(con, contrato_id, ato=(usuario["id"], f"Decisão de {decisao} registrada: {j}"))


def encerrar_contrato(con, usuario, contrato_id, motivo):
    exigir(con, usuario, "decidir_vigencia", contrato_id)
    m = _texto(motivo, "o motivo do encerramento", 10)
    if con.execute("select 1 from ocorrencias where contrato_id=%s and status<>'resolvida'", (contrato_id,)).fetchone():
        raise ValueError("Há ocorrências abertas. Resolva-as antes de encerrar o contrato.")
    con.execute("update contratos set status='encerrado' where id=%s", (contrato_id,))
    auditar(con, usuario["id"], "contrato_encerrado", "contrato", contrato_id, contrato_id, depois={"motivo": m})
    motor.recalcular(con, contrato_id, ato=(usuario["id"], f"Contrato encerrado: {m}"))


def adicionar_documento(con, usuario, contrato_id, tipo, titulo, referencia):
    """Guarda a referência (número SEI ou endereço), não o arquivo: o original fica no sistema oficial."""
    exigir(con, usuario, "documento", contrato_id)
    d = {"tipo": _texto(tipo, "o tipo"), "titulo": _texto(titulo, "o título"), "referencia": _texto(referencia, "a referência")}
    i = con.execute("insert into documentos (contrato_id,tipo,titulo,referencia) values (%s,%s,%s,%s) returning id",
                    (contrato_id, *d.values())).fetchone()["id"]
    auditar(con, usuario["id"], "documento_adicionado", "documento", i, contrato_id, depois=d)


def salvar_indicador(con, usuario, contrato_id, codigo, descricao, unidade, modo, fator, clausula, tolerancia=0, teto_pct=None):
    exigir(con, usuario, "indicador", contrato_id)
    if modo not in ("percentual", "valor_unitario"):
        raise ValueError("Modo de cálculo inválido.")
    d = {"codigo": _texto(codigo, "o código"), "descricao": _texto(descricao, "a descrição"),
         "unidade": _texto(unidade, "a unidade"), "modo": modo, "fator": fator, "tolerancia": tolerancia or 0,
         "teto_pct": teto_pct, "clausula": _texto(clausula, "a cláusula do contrato ou do TR")}
    if con.execute("select 1 from indicadores where contrato_id=%s and codigo=%s", (contrato_id, d["codigo"])).fetchone():
        raise ValueError("Já existe indicador com este código. Use outro código: a regra anterior sustenta cálculos já feitos.")
    i = con.execute("insert into indicadores (contrato_id,codigo,descricao,unidade,modo,fator,tolerancia,teto_pct,clausula)"
                    " values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id", (contrato_id, *d.values())).fetchone()["id"]
    auditar(con, usuario["id"], "indicador_criado", "indicador", i, contrato_id, depois=d)


# ---------- ocorrências ----------

def registrar_ocorrencia(con, usuario, contrato_id, tipo, local, descricao, gravidade, ocorrida_em: datetime,
                         prazo_correcao: date | None = None, preposto_nome=None, preposto_ciente=False,
                         anexos: list[tuple[str, str, bytes]] = ()) -> int:
    """anexos: lista de (nome, mime, conteúdo). Devolve o id da ocorrência."""
    exigir(con, usuario, "ocorrencia", contrato_id)
    if gravidade not in ("leve", "media", "grave"):
        raise ValueError("Informe a gravidade.")
    if ocorrida_em > config.agora() + timedelta(minutes=5):
        raise ValueError("A data do fato está no futuro.")
    if preposto_ciente and not (preposto_nome or "").strip():
        raise ValueError("Informe o nome do preposto que tomou ciência.")
    d = {"tipo": _texto(tipo, "o tipo"), "local": _texto(local, "o local"),
         "descricao": _texto(descricao, "o que aconteceu", 10), "gravidade": gravidade, "ocorrida_em": ocorrida_em,
         "prazo_correcao": prazo_correcao, "preposto_nome": (preposto_nome or "").strip() or None}
    for nome, mime, conteudo in anexos:
        if mime not in MIMES or not conteudo.startswith(MIMES[mime]):
            raise ValueError(f"Anexo {nome}: envie JPG, PNG, WEBP ou PDF.")
        if len(conteudo) > MAX_ANEXO:
            raise ValueError(f"Anexo {nome}: o limite é 10 MB.")
    ano = config.hoje().year
    con.execute("select pg_advisory_xact_lock(7003)")
    n = con.execute("select coalesce(max(split_part(protocolo,'/',1)::int),0)+1 as n from ocorrencias where protocolo like %s",
                    (f"%/{ano}",)).fetchone()["n"]
    protocolo = f"{n:04d}/{ano}"
    i = con.execute("insert into ocorrencias (protocolo,contrato_id,tipo,local,descricao,gravidade,ocorrida_em,prazo_correcao,"
                    "preposto_nome,preposto_ciente_em,criado_por) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id",
                    (protocolo, contrato_id, *d.values(), config.agora() if preposto_ciente else None, usuario["id"])).fetchone()["id"]
    hashes = []
    for nome, mime, conteudo in anexos:
        h = hashlib.sha256(conteudo).hexdigest()
        con.execute("insert into ocorrencia_anexos (ocorrencia_id,nome,mime,sha256,conteudo) values (%s,%s,%s,%s,%s)",
                    (i, nome[:200], mime, h, conteudo))
        hashes.append({"nome": nome, "sha256": h})
    auditar(con, usuario["id"], "ocorrencia_registrada", "ocorrencia", i, contrato_id,
            depois={"protocolo": protocolo, **d, "preposto_ciente": bool(preposto_ciente), "anexos": hashes})
    motor.recalcular(con, contrato_id, ato=(usuario["id"], f"Ocorrência {protocolo} registrada."))
    return i


def tratar_ocorrencia(con, usuario, ocorrencia_id, texto, novo_status, preposto_nome=None):
    """Registra andamento. preposto_nome preenchido registra a ciência do preposto agora."""
    o = _um(con, "select * from ocorrencias where id=%s for update", (ocorrencia_id,), "Ocorrência")
    exigir(con, usuario, "ocorrencia", o["contrato_id"])
    if novo_status not in ("em_tratamento", "resolvida"):
        raise ValueError("Situação inválida.")
    if o["status"] == "resolvida":
        raise ValueError("Esta ocorrência já foi resolvida. Se o problema voltou, registre uma nova.")
    t = _texto(texto, "o que foi feito", 10)
    con.execute("insert into ocorrencia_tratamentos (ocorrencia_id,texto,novo_status,autor_id) values (%s,%s,%s,%s)",
                (ocorrencia_id, t, novo_status, usuario["id"]))
    con.execute("update ocorrencias set status=%s,ultima_movimentacao=now() where id=%s", (novo_status, ocorrencia_id))
    if preposto_nome and not o["preposto_ciente_em"]:
        con.execute("update ocorrencias set preposto_nome=%s,preposto_ciente_em=now() where id=%s", (preposto_nome.strip(), ocorrencia_id))
    auditar(con, usuario["id"], "ocorrencia_tratada", "ocorrencia", ocorrencia_id, o["contrato_id"],
            antes={"status": o["status"]}, depois={"status": novo_status, "texto": t, "preposto_ciente": preposto_nome})
    motor.recalcular(con, o["contrato_id"], ato=(usuario["id"], f"Ocorrência {o['protocolo']}: {t}"))


# ---------- rotina mensal e IMR ----------

def responder_item(con, usuario, item_id, resposta, observacao=None):
    r = _um(con, "select i.*,k.contrato_id,k.concluido_em from checklist_itens i join checklists k on k.id=i.checklist_id"
                 " where i.id=%s for update of k", (item_id,), "Item")
    exigir(con, usuario, "checklist", r["contrato_id"])
    if r["concluido_em"]:
        raise ValueError("O checklist deste mês já foi concluído.")
    if resposta not in ("conforme", "problema", "nao_se_aplica"):
        raise ValueError("Resposta inválida.")
    observacao = (observacao or "").strip() or None
    if resposta == "problema" and not observacao:
        raise ValueError("Diga em uma frase qual foi o problema.")
    con.execute("update checklist_itens set resposta=%s,observacao=%s,respondido_por=%s,respondido_em=now() where id=%s",
                (resposta, observacao, usuario["id"], item_id))
    con.execute("update checklists set iniciado_em=coalesce(iniciado_em,now()) where id=%s", (r["checklist_id"],))
    auditar(con, usuario["id"], "checklist_resposta", "checklist_item", item_id, r["contrato_id"],
            antes={"resposta": r["resposta"], "observacao": r["observacao"]},
            depois={"codigo": r["codigo"], "resposta": resposta, "observacao": observacao})


def concluir_checklist(con, usuario, checklist_id):
    k = _um(con, "select * from checklists where id=%s for update", (checklist_id,), "Checklist")
    exigir(con, usuario, "checklist", k["contrato_id"])
    if k["concluido_em"]:
        raise ValueError("Este checklist já foi concluído.")
    falta = con.execute("select count(*) as n from checklist_itens where checklist_id=%s and resposta is null", (checklist_id,)).fetchone()["n"]
    if falta:
        raise ValueError(f"Faltam {falta} itens para concluir." if falta > 1 else "Falta 1 item para concluir.")
    con.execute("update checklists set concluido_em=now(),concluido_por=%s where id=%s", (usuario["id"], checklist_id))
    auditar(con, usuario["id"], "checklist_concluido", "checklist", checklist_id, k["contrato_id"], depois={"competencia": k["competencia"]})
    motor.recalcular(con, k["contrato_id"], ato=(usuario["id"], "Checklist do mês concluído."))


def lancar_fato(con, usuario, contrato_id, indicador_id, competencia: date, quantidade, descricao, ocorrencia_id=None):
    exigir(con, usuario, "imr", contrato_id)
    _um(con, "select 1 from indicadores where id=%s and contrato_id=%s", (indicador_id, contrato_id), "Indicador")
    if ocorrencia_id:
        _um(con, "select 1 from ocorrencias where id=%s and contrato_id=%s", (ocorrencia_id, contrato_id), "Ocorrência")
    if Decimal(quantidade) <= 0:
        raise ValueError("A quantidade deve ser maior que zero.")
    competencia = competencia.replace(day=1)
    d = {"indicador_id": indicador_id, "competencia": competencia, "quantidade": quantidade,
         "descricao": _texto(descricao, "o fato", 5), "ocorrencia_id": ocorrencia_id}
    i = con.execute("insert into imr_fatos (contrato_id,indicador_id,competencia,quantidade,descricao,ocorrencia_id,criado_por)"
                    " values (%s,%s,%s,%s,%s,%s,%s) returning id", (contrato_id, *d.values(), usuario["id"])).fetchone()["id"]
    auditar(con, usuario["id"], "fato_imr_lancado", "imr_fato", i, contrato_id, depois=d)


def anular_fato(con, usuario, fato_id, motivo):
    f = _um(con, "select * from imr_fatos where id=%s and anulado_em is null", (fato_id,), "Lançamento")
    exigir(con, usuario, "imr", f["contrato_id"])
    m = _texto(motivo, "o motivo da anulação", 5)
    con.execute("update imr_fatos set anulado_em=now(),anulado_motivo=%s where id=%s", (m, fato_id))
    auditar(con, usuario["id"], "fato_imr_anulado", "imr_fato", fato_id, f["contrato_id"], antes=f, depois={"motivo": m})


def imr_do_mes(con, contrato_id, competencia: date) -> dict:
    """Leitura: resultado de calcular_imr mais a lista de fatos do mês (chave 'fatos')."""
    c = _um(con, "select valor_mensal,imr_teto_pct from contratos where id=%s", (contrato_id,), "Contrato")
    ind = con.execute("select * from indicadores where contrato_id=%s order by codigo", (contrato_id,)).fetchall()
    fatos = con.execute("select f.*,i.codigo,i.unidade,u.nome as autor from imr_fatos f join indicadores i on i.id=f.indicador_id"
                        " left join usuarios u on u.id=f.criado_por where f.contrato_id=%s and f.competencia=%s order by f.id",
                        (contrato_id, competencia.replace(day=1))).fetchall()
    r = calcular_imr(c["valor_mensal"], c["imr_teto_pct"], ind, [f for f in fatos if f["anulado_em"] is None])
    return {**r, "fatos": fatos, "indicadores": ind}


# ---------- alertas, minutas, administração ----------

def resolver_alerta(con, usuario, alerta_id, providencia):
    a = _um(con, "select * from alertas where id=%s for update", (alerta_id,), "Alerta")
    exigir(con, usuario, "alerta", a["contrato_id"])
    if a["status"] == "resolvido":
        raise ValueError("Este alerta já teve a providência registrada.")
    t = _texto(providencia, "a providência", 10)
    rever = config.hoje() + timedelta(days=config.parametros(con)["reverificacao_dias"])
    con.execute("update alertas set status='resolvido',resolvido_em=now(),resolvido_por=%s,providencia=%s,reverificar_em=%s where id=%s",
                (usuario["id"], t, rever, alerta_id))
    auditar(con, usuario["id"], "alerta_resolvido", "alerta", alerta_id, a["contrato_id"],
            antes={"titulo": a["titulo"], "evidencia": a["evidencia"]}, depois={"providencia": t, "reverificar_em": rever})


def criar_minuta(con, usuario, contrato_id, tipo, titulo, texto, ocorrencia_id=None, competencia=None) -> int:
    """usuario None = gerada pelo sistema."""
    if usuario:
        exigir(con, usuario, "minuta", contrato_id)
    i = con.execute("insert into minutas (contrato_id,tipo,titulo,texto,ocorrencia_id,competencia,criado_por)"
                    " values (%s,%s,%s,%s,%s,%s,%s) returning id",
                    (contrato_id, tipo, titulo, texto, ocorrencia_id, competencia, usuario["id"] if usuario else None)).fetchone()["id"]
    auditar(con, usuario["id"] if usuario else None, "minuta_gerada", "minuta", i, contrato_id, depois={"tipo": tipo, "titulo": titulo})
    return i


def editar_minuta(con, usuario, minuta_id, texto):
    m = _um(con, "select * from minutas where id=%s for update", (minuta_id,), "Minuta")
    exigir(con, usuario, "minuta", m["contrato_id"])
    t = _texto(texto, "o texto", 20)
    con.execute("update minutas set texto=%s,atualizado_em=now() where id=%s", (t, minuta_id))
    auditar(con, usuario["id"], "minuta_editada", "minuta", minuta_id, m["contrato_id"], antes={"texto": m["texto"]}, depois={"texto": t})


def salvar_usuario(con, usuario, nome, email, perfil, senha=None, ativo=True, usuario_id=None) -> int:
    exigir(con, usuario, "usuarios")
    if perfil not in PERFIS:
        raise ValueError("Perfil inválido.")
    if senha and len(senha) < 10 or not senha and usuario_id is None:
        raise ValueError("A senha precisa de pelo menos 10 caracteres.")
    if usuario_id == usuario["id"] and (not ativo or perfil != "admin"):
        raise ValueError("Você não pode retirar o próprio acesso de administrador.")
    d = {"nome": _texto(nome, "o nome"), "email": _texto(email, "o e-mail").lower(), "perfil": perfil, "ativo": ativo}
    if con.execute("select 1 from usuarios where email=%s and id is distinct from %s", (d["email"], usuario_id)).fetchone():
        raise ValueError("Já existe usuário com este e-mail.")
    if usuario_id is None:
        usuario_id = con.execute("insert into usuarios (nome,email,perfil,ativo,senha_hash) values (%s,%s,%s,%s,%s) returning id",
                                 (*d.values(), hash_senha(senha))).fetchone()["id"]
    else:
        con.execute("update usuarios set nome=%s,email=%s,perfil=%s,ativo=%s where id=%s", (*d.values(), usuario_id))
        if senha:
            con.execute("update usuarios set senha_hash=%s where id=%s", (hash_senha(senha), usuario_id))
    auditar(con, usuario["id"], "usuario_salvo", "usuario", usuario_id, depois={**d, "senha_trocada": bool(senha)})
    return usuario_id


def salvar_parametro(con, usuario, chave, valor: int):
    exigir(con, usuario, "parametros")
    limites = {"rotina_dia_limite": (1, 28), "relatorio_dia_semana": (0, 6)}
    lo, hi = limites.get(chave, (1, 365))
    if chave not in config.PADROES or not lo <= int(valor) <= hi:
        raise ValueError(f"Valor inválido: use de {lo} a {hi}.")
    antes = config.parametros(con)[chave]
    con.execute("insert into parametros values (%s,%s) on conflict (chave) do update set valor=excluded.valor", (chave, str(int(valor))))
    auditar(con, usuario["id"], "parametro_alterado", "parametro", chave, antes={"valor": antes}, depois={"valor": int(valor)})
