"""Minutas, linha do tempo, relatório semanal e pacote de evidências.

Os textos são montados por modelo fixo a partir dos dados do banco, sem modelo de IA. Dado ausente
vira "[preencher: ...]" visível; nada é presumido.
"""
import csv
import hashlib
import io
import json
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from fpdf import FPDF
from fpdf.fonts import FontFace

from . import config, motor, servicos
from .regras import autonomia_meses, br, numero, reais

AVISO = "**MINUTA — documento não assinado. Conferir, ajustar e assinar no SEI.**"
LEI = "Lei nº 14.133/2021"
MESES = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro",
         "outubro", "novembro", "dezembro")
PAPEIS = {"gestor": "Gestor do contrato", "fiscal_tecnico": "Fiscal técnico",
          "fiscal_administrativo": "Fiscal administrativo", "fiscal_setorial": "Fiscal setorial"}
TIPOS_CONTRATO = {"mao_de_obra": "serviço com dedicação de mão de obra", "continuado": "serviço continuado",
                  "fornecimento": "fornecimento", "escopo": "contrato por escopo"}
STATUS = {"aberta": "aberta", "em_tratamento": "em tratamento", "resolvida": "resolvida",
          "aberto": "aberto", "resolvido": "resolvido"}
GRAVIDADE = {"leve": "leve", "media": "média", "grave": "grave"}
RESPOSTAS = {"conforme": "Conforme", "problema": "Problema", "nao_se_aplica": "Não se aplica", None: "Sem resposta"}
ADITIVOS = {"prorrogacao": "Prorrogação", "valor": "Alteração de valor", "reajuste": "Reajuste",
            "repactuacao": "Repactuação", "outro": "Aditivo"}
NOMES_MINUTA = {"notificacao": "Notificação", "relatorio_mensal": "Relatório mensal de fiscalização",
                "recebimento_provisorio": "Termo de recebimento provisório",
                "recebimento_definitivo": "Termo de recebimento definitivo",
                "encaminhamento": "Encaminhamento ao superior"}
_CONTROLE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


# ---------- formatação ----------

def _t(v, falta: str = "") -> str:
    """Dado do banco em uma linha, sem poder interferir na marcação. Ausente vira campo a preencher."""
    s = "" if v is None else _CONTROLE.sub("", str(v))
    s = " ".join(s.split()).replace("|", "/").replace("**", "*")
    return s or (f"[preencher: {falta}]" if falta else "")


def _data(v, falta="data") -> str:
    if v is None:
        return f"[preencher: {falta}]"
    if isinstance(v, datetime):
        return v.astimezone(config.FUSO).strftime("%d/%m/%Y")
    return br(v)


def _data_hora(v, falta="data e hora") -> str:
    return v.astimezone(config.FUSO).strftime("%d/%m/%Y às %H:%M") if v else f"[preencher: {falta}]"


def _valor(v, falta="valor") -> str:
    return f"[preencher: {falta}]" if v is None else reais(v)


def _cnpj(v) -> str:
    if v and len(v) == 14:
        return f"{v[:2]}.{v[2:5]}.{v[5:8]}/{v[8:12]}-{v[12:]}"
    return _t(v, "CNPJ da contratada")


def _ponto(s: str) -> str:
    return s if s.endswith((".", "!", "?")) else s + "."


def _tabela(cabecalho, linhas) -> list[str]:
    return ["\n".join(["| " + " | ".join(cabecalho) + " |", "|" + "---|" * len(cabecalho)]
                      + ["| " + " | ".join(x) + " |" for x in linhas])]


def _lista(itens) -> list[str]:
    return ["\n".join(f"- {i}" for i in itens)]


def _meia_noite(d: date) -> datetime:
    return datetime.combine(d, time(), config.FUSO)


def _fim_do_mes(comp: date) -> date:
    return (comp.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def _dia_local(v: datetime) -> date:
    return v.astimezone(config.FUSO).date()


# ---------- consultas ----------

def _contrato(con, contrato_id) -> dict:
    c = con.execute("select * from contratos where id=%s", (contrato_id,)).fetchone()
    if not c:
        raise LookupError("Contrato não encontrado")
    return c


def _todos(con, consulta, *args) -> list[dict]:
    return con.execute(consulta, args).fetchall()


def _designados(con, contrato_id, inicio: date, fim: date) -> list[dict]:
    return _todos(con, "select d.*,u.nome from designacoes d join usuarios u on u.id=d.usuario_id"
                       " where d.contrato_id=%s and d.inicio<=%s and (d.fim is null or d.fim>=%s)"
                       " order by d.papel,d.inicio,d.id", contrato_id, fim, inicio)


def _tratamentos(con, ocorrencia_ids) -> list[dict]:
    return _todos(con, "select t.*,u.nome as autor,o.protocolo from ocorrencia_tratamentos t"
                       " join ocorrencias o on o.id=t.ocorrencia_id left join usuarios u on u.id=t.autor_id"
                       " where t.ocorrencia_id=any(%s) order by t.criado_em,t.id", list(ocorrencia_ids))


def _linha_tratamento(t) -> str:
    return (f"{_data_hora(t['criado_em'])}, {_t(t['autor'], 'autor')}: {_ponto(_t(t['texto']))} "
            f"Situação registrada: {STATUS.get(t['novo_status'], _t(t['novo_status']))}.")


# ---------- minutas ----------

def _identificacao(c) -> list[str]:
    linhas = [("Contrato", f"{_t(c['numero'])}/{c['ano']}"),
              ("Contratada", _t(c["contratada_nome"], "nome da contratada")),
              ("CNPJ", _cnpj(c["contratada_cnpj"])),
              ("Objeto", _t(c["objeto"], "objeto")),
              ("Processo SEI", _t(c["processo_sei"], "número do processo SEI")),
              ("Vigência", f"{_data(c['vigencia_inicio'])} a {_data(c['vigencia_fim'])}")]
    return ["## Identificação"] + _tabela(("Dado", "Informação"), linhas)


def _assinatura(con, contrato_id, papeis) -> list[str]:
    hoje = config.hoje()
    vigentes = _designados(con, contrato_id, hoje, hoje)
    escolhidos = next((v for p in papeis if (v := [d for d in vigentes if d["papel"] == p])), [])
    blocos = [f"[preencher: local], {hoje.day} de {MESES[hoje.month - 1]} de {hoje.year}."]
    for d in escolhidos[:1]:
        blocos += ["________________________________________", _t(d["nome"], "nome"),
                   f"{PAPEIS[d['papel']]} — Portaria {_t(d['portaria'], 'número da portaria')}"]
    if not escolhidos:
        blocos += ["________________________________________", "[preencher: nome de quem assina]",
                   f"{PAPEIS[papeis[0]]} — Portaria [preencher: número da portaria de designação]"]
    return blocos


def _notificacao(con, c, o):
    anexos = _todos(con, "select nome from ocorrencia_anexos where ocorrencia_id=%s order by id", o["id"])
    b = [f"# Notificação — ocorrência {_t(o['protocolo'])}",
         f"À contratada {_t(c['contratada_nome'], 'nome da contratada')}, CNPJ {_cnpj(c['contratada_cnpj'])}."]
    b += _identificacao(c)
    b += ["## Fato registrado",
          f"Comunica-se a ocorrência abaixo, anotada no registro próprio da fiscalização, nos termos do art. 117, § 1º, "
          f"da {LEI}."]
    b += _lista([f"**Protocolo:** {_t(o['protocolo'])}", f"**Tipo:** {_t(o['tipo'], 'tipo')}",
                 f"**Gravidade:** {GRAVIDADE.get(o['gravidade'], _t(o['gravidade']))}",
                 f"**Data e hora do fato:** {_data_hora(o['ocorrida_em'])}",
                 f"**Local:** {_t(o['local'], 'local')}",
                 f"**Descrição:** {_t(o['descricao'], 'descrição do fato')}"])
    if o["preposto_ciente_em"]:
        b.append(f"O preposto {_t(o['preposto_nome'], 'nome do preposto')} tomou ciência em "
                 f"{_data_hora(o['preposto_ciente_em'])}.")
    b.append("## Evidências anexas")
    b += _lista([_t(a["nome"]) for a in anexos]) if anexos else ["Não há arquivo anexado ao registro da ocorrência."]
    prazo = _data(o["prazo_correcao"], "data limite para a correção")
    b += ["## Providências solicitadas",
          f"Solicita-se que a contratada corrija a situação descrita até {prazo} e apresente manifestação por escrito "
          "até [preencher: prazo para manifestação], informando as medidas adotadas e juntando os comprovantes.",
          "Esta notificação não aplica sanção."]
    return f"Notificação — ocorrência {o['protocolo']}", b, ("fiscal_tecnico", "fiscal_setorial")


def _rel_checklist(con, c, comp):
    b = ["## Resultado do checklist"]
    k = con.execute("select * from checklists where contrato_id=%s and competencia=%s", (c["id"], comp)).fetchone()
    itens = _todos(con, "select * from checklist_itens where checklist_id=%s order by ordem,id", k["id"]) if k else []
    if not itens:
        return b + ["Não há checklist com itens registrado para a competência. "
                    "[preencher: verificações realizadas no mês]"]
    b.append(f"Checklist concluído em {_data(k['concluido_em'])}." if k["concluido_em"]
             else "**Checklist não concluído na data de geração desta minuta.**")
    problemas = [i for i in itens if i["resposta"] == "problema"]
    if problemas:
        b.append(f"**Itens com problema ({len(problemas)}):**")
        b += _lista([f"**{_ponto(_t(i['verificar']))}** Observação: "
                     f"{_t(i['observacao'], 'descrição do problema')}" for i in problemas])
    else:
        b.append("Nenhum item foi marcado com problema.")
    linhas = []
    for i in itens:
        r = RESPOSTAS.get(i["resposta"], _t(i["resposta"]))
        linhas.append((_t(i["verificar"]), f"**{r}**" if i["resposta"] == "problema" else r,
                       _t(i["observacao"]) or "-"))
    return b + _tabela(("Verificação", "Resultado", "Observação"), linhas)


def _rel_ocorrencias(con, c, comp, fim):
    fuso = str(config.FUSO)
    ocs = _todos(con, "select * from ocorrencias o where contrato_id=%s and ("
                      " (ocorrida_em at time zone %s)::date between %s and %s or exists (select 1 from"
                      " ocorrencia_tratamentos t where t.ocorrencia_id=o.id and"
                      " (t.criado_em at time zone %s)::date between %s and %s)) order by ocorrida_em,id",
                 c["id"], fuso, comp, fim, fuso, comp, fim)
    b = ["## Ocorrências do mês e tratamentos"]
    if not ocs:
        return b + ["Não há ocorrência registrada no sistema com fato ou tratamento na competência."]
    trat = _tratamentos(con, [o["id"] for o in ocs])
    for o in ocs:
        b.append(f"**{_t(o['protocolo'])} — {_t(o['tipo'])}** (gravidade {GRAVIDADE.get(o['gravidade'])}; situação "
                 f"atual: {STATUS.get(o['status'])}). Fato em {_data_hora(o['ocorrida_em'])}, local: "
                 f"{_ponto(_t(o['local'], 'local'))} {_ponto(_t(o['descricao']))}")
        ts = [_linha_tratamento(t) for t in trat if t["ocorrencia_id"] == o["id"]]
        b += _lista(ts) if ts else ["Sem tratamento registrado."]
    return b


def _rel_imr(con, c, comp):
    r = servicos.imr_do_mes(con, c["id"], comp)
    b = ["## IMR e glosa"]
    if not r["indicadores"]:
        return b + ["Não há indicadores de IMR cadastrados para este contrato. "
                    "[preencher: forma de medição e eventual glosa]"]
    validos = [f for f in r["fatos"] if f["anulado_em"] is None]
    if not validos:
        return b + ["Não há fato de IMR válido lançado no sistema para a competência."]
    b += _tabela(("Data do lançamento", "Indicador", "Quantidade", "Fato"),
                 [(_data(f["criado_em"]), _t(f["codigo"]), f"{numero(f['quantidade'])} {_t(f['unidade'])}",
                   _t(f["descricao"])) for f in validos])
    if c["valor_mensal"] is None:
        return b + ["O valor mensal não está cadastrado; o ajuste não pode ser calculado. "
                    "[preencher: valor mensal e memória de cálculo da glosa]"]
    b += ["**Memória de cálculo**"]
    b += _tabela(("Indicador", "Cláusula", "Cálculo", "Valor"),
                 [(f"{_t(x['codigo'])} — {_t(x['descricao'])}", _t(x["clausula"], "cláusula"), _t(x["conta"]),
                   reais(x["valor"])) for x in r["linhas"]])
    b += _lista([f"Valor mensal: {reais(r['valor_mensal'])}", f"Desconto por desempenho: {reais(r['desempenho'])}",
                 f"Parcela não executada: {reais(r['nao_executado'])}", f"**Glosa total: {reais(r['total'])}**",
                 f"Valor líquido: {reais(r['liquido'])}"] + [_t(o) for o in r["observacoes"]])
    return b


def _rel_situacao(con, c):
    hoje = config.hoje()
    dias = (c["vigencia_fim"] - hoje).days
    prazo = f"faltam {dias} dia(s)" if dias >= 0 else f"vencida há {-dias} dia(s)"
    decisao = {"prorrogar": "prorrogar", "encerrar": "encerrar"}.get(c["decisao_vigencia"])
    b = [f"## Situação em {br(hoje)}",
         f"**Vigência:** {_data(c['vigencia_inicio'])} a {_data(c['vigencia_fim'])} ({prazo}). "
         + (f"Decisão registrada em {_data(c['decisao_em'])}: {decisao}." if decisao
            else "Não há decisão registrada sobre prorrogação ou encerramento.")]
    gs = _todos(con, "select * from garantias where contrato_id=%s order by validade desc,id", c["id"])
    if gs:
        b += ["**Garantia:**"] + _lista(
            [f"{_t(g['tipo'])}, {reais(g['valor'])}, validade {br(g['validade'])}"
             f"{' (vencida)' if g['validade'] < hoje else ''}" for g in gs])
    else:
        b.append("**Garantia:** exigida e não registrada. [preencher: situação da garantia]" if c["garantia_exigida"]
                 else "**Garantia:** não há garantia registrada nem marcada como exigida no cadastro.")
    cs = _todos(con, "select * from certidoes where contrato_id=%s order by tipo", c["id"])
    b.append("**Certidões:**")
    if cs:
        b += _tabela(("Certidão", "Validade", "Situação"),
                     [(_t(x["tipo"]), _data(x["validade"], "validade"),
                       "Sem validade registrada" if x["validade"] is None
                       else "Vencida" if x["validade"] < hoje else "Dentro da validade") for x in cs])
    else:
        b.append("[preencher: certidões verificadas e respectivas validades]")
    saldo = _valor(c["saldo_empenho"], "saldo de empenho")
    if c["saldo_empenho"] is not None:
        saldo += f", informado com data de {_data(c['saldo_data'], 'data do saldo')}"
    return b + [f"**Saldo de empenho:** {saldo}."]


def _rel_alertas(con, c, comp, fim):
    fuso = str(config.FUSO)
    als = _todos(con, "select a.*,u.nome as resolvedor from alertas a left join usuarios u on u.id=a.resolvido_por"
                      " where a.contrato_id=%s and (a.aberto_em at time zone %s)::date<=%s"
                      " and coalesce((a.resolvido_em at time zone %s)::date, a.condicao_cessou_em, %s)>=%s"
                      " order by a.aberto_em,a.id", c["id"], fuso, fim, fuso, fim, comp)
    b = ["## Alertas do mês e providências"]
    if not als:
        return b + ["Não há alerta registrado no sistema para a competência."]
    linhas = []
    for a in als:
        if a["status"] == "resolvido":
            prov = (f"{_t(a['providencia'], 'providência')} ({_t(a['resolvedor'], 'autor')}, "
                    f"{_data(a['resolvido_em'])})")
        elif a["condicao_cessou_em"]:
            prov = f"Sem providência registrada; a condição cessou em {br(a['condicao_cessou_em'])}."
        else:
            prov = f"[preencher: providência] (prazo {br(a['prazo'])})"
        linhas.append((_t(a["titulo"]), _t(a["evidencia"]), prov))
    return b + _tabela(("Alerta", "Evidência", "Providência"), linhas)


def _relatorio(con, c, comp):
    fim = _fim_do_mes(comp)
    rotulo = f"{comp:%m/%Y}"
    b = [f"# Relatório mensal de fiscalização — {rotulo}"] + _identificacao(c)
    b.append(f"Acompanhamento e fiscalização nos termos do art. 117 da {LEI}. Valor global: "
             f"{_valor(c['valor_global'])}; valor mensal: {_valor(c['valor_mensal'], 'valor mensal, se houver')}.")
    b.append("## Fiscais designados")
    des = _designados(con, c["id"], comp, fim)
    b += (_tabela(("Nome", "Papel", "Portaria", "Período"),
                  [(_t(d["nome"]), PAPEIS[d["papel"]], _t(d["portaria"], "portaria"),
                    f"desde {br(d['inicio'])}" + (f" até {br(d['fim'])}" if d["fim"] else "")) for d in des])
          if des else ["[preencher: fiscais designados e respectivas portarias]"])
    b += _rel_checklist(con, c, comp) + _rel_ocorrencias(con, c, comp, fim) + _rel_imr(con, c, comp)
    b += _rel_situacao(con, c) + _rel_alertas(con, c, comp, fim)
    b += ["## Conclusão", "[preencher: conclusão do fiscal sobre a execução no período e encaminhamentos]"]
    return (f"Relatório mensal {rotulo} — contrato {c['numero']}/{c['ano']}", b,
            ("fiscal_tecnico", "fiscal_setorial"))


def _recebimento(con, c, definitivo, comp):
    especie = "definitivo" if definitivo else "provisório"
    fornecimento = c["tipo"] == "fornecimento"
    inciso, natureza = ("II", "compras") if fornecimento else ("I", "obras e serviços")
    b = [f"# Termo de recebimento {especie}"] + _identificacao(c)
    b += [f"**Natureza:** {TIPOS_CONTRATO[c['tipo']]}. "
          f"**Valor global:** {_valor(c['valor_global'])}.",
          f"Termo relativo ao recebimento {especie} previsto no art. 140, inciso {inciso}, da {LEI}, aplicável a "
          f"{natureza}.",
          "## O que foi " + ("entregue" if fornecimento else "executado")]
    periodo = f"{comp:%m/%Y}" if comp else "[preencher: período ou etapa a que se refere o recebimento]"
    b.append(f"**Referência:** {periodo}")
    if fornecimento:
        b += _lista(["Itens e quantidades entregues: [preencher: itens, quantidades e especificações]",
                     "Data e local da entrega: [preencher: data e local]",
                     "Documento fiscal: [preencher: número, data e valor]"])
    else:
        b += _lista(["Serviços ou etapas executados: [preencher: descrição e quantitativos]",
                     "Período e local de execução: [preencher: período e local]",
                     "Medição e documento fiscal: [preencher: número, data e valor]"])
    b.append("## Verificação")
    if definitivo:
        b += _lista(["Recebimento provisório: [preencher: data e referência do termo]",
                     "Atendimento às exigências contratuais: [preencher: verificação realizada e resultado]",
                     "Pendências, correções ou glosas: [preencher: descrever ou informar que não houve]"])
    else:
        b += _lista(["Verificação realizada: [preencher: o que foi conferido e como]",
                     "Resultado da verificação: [preencher: resultado]",
                     "Pendências e prazo para correção: [preencher: descrever ou informar que não houve]"])
    abertas = _todos(con, "select * from ocorrencias where contrato_id=%s and status<>'resolvida'"
                          " order by ocorrida_em,id", c["id"])
    b.append("## Ocorrências não resolvidas na data desta minuta")
    b += (_lista([f"{_t(o['protocolo'])} ({_data(o['ocorrida_em'])}): {_t(o['tipo'])} — {_t(o['descricao'])}"
                  for o in abertas]) if abertas else ["Não há ocorrência em aberto registrada no sistema."])
    b += ["## Conclusão", "[preencher: decisão sobre o recebimento e ressalvas]"]
    papeis = ("gestor",) if definitivo else ("fiscal_tecnico", "fiscal_setorial")
    return f"Termo de recebimento {especie} — contrato {c['numero']}/{c['ano']}", b, papeis


def _encaminhamento(con, c, o):
    ocs = [o] if o else _todos(con, "select * from ocorrencias where contrato_id=%s and status<>'resolvida'"
                                    " order by ocorrida_em,id", c["id"])
    b = ["# Encaminhamento ao superior",
         "Ao(À) [preencher: cargo e nome do destinatário].",
         f"Informa-se, nos termos do art. 117, § 2º, da {LEI}, situação que demanda decisão ou providência que "
         "ultrapassa a competência do fiscal."] + _identificacao(c)
    b.append("## Fatos")
    if ocs:
        b += _lista([f"**{_t(x['protocolo'])}** — {_t(x['tipo'])}, em {_data_hora(x['ocorrida_em'])}, local: "
                     f"{_ponto(_t(x['local'], 'local'))} {_ponto(_t(x['descricao']))} Situação: "
                     f"{STATUS.get(x['status'])}; prazo de correção: {_data(x['prazo_correcao'], 'prazo de correção')}."
                     for x in ocs])
    else:
        b.append("[preencher: fatos que motivam o encaminhamento]")
    ids = [x["id"] for x in ocs]
    hist = []
    for x in ocs:
        if x["preposto_ciente_em"]:
            hist.append((x["preposto_ciente_em"], f"Ciência do preposto {_t(x['preposto_nome'], 'nome')} sobre a "
                         f"ocorrência {_t(x['protocolo'])} em {_data_hora(x['preposto_ciente_em'])}."))
    hist += [(t["criado_em"], f"Ocorrência {_t(t['protocolo'])} — {_linha_tratamento(t)}")
             for t in _tratamentos(con, ids)]
    for m in _todos(con, "select titulo,criado_em from minutas where contrato_id=%s and tipo='notificacao'"
                         " and ocorrencia_id=any(%s)", c["id"], ids):
        hist.append((m["criado_em"], f"Minuta gerada em {_data_hora(m['criado_em'])}: {_t(m['titulo'])} "
                     "([preencher: se foi assinada e enviada, informar o número SEI e a data])."))
    for n in _todos(con, "select n.assunto,n.criado_em,n.enviado_em,u.nome from notificacoes n"
                         " join alertas a on a.id=n.alerta_id join usuarios u on u.id=n.usuario_id"
                         " where a.contrato_id=%s order by n.criado_em,n.id", c["id"]):
        envio = f"e-mail enviado em {_data(n['enviado_em'])}" if n["enviado_em"] else "aviso registrado no sistema"
        hist.append((n["criado_em"], f"{_data_hora(n['criado_em'])}, aviso interno a {_t(n['nome'])} "
                     f"({envio}): {_t(n['assunto'])}"))
    b.append("## Histórico de cobranças e tratamentos")
    b += (_lista([x for _, x in sorted(hist, key=lambda h: h[0])]) if hist
          else ["Não há cobrança ou tratamento registrado no sistema. [preencher: contatos já realizados]"])
    als = _todos(con, "select * from alertas where contrato_id=%s and status='aberto' and condicao_cessou_em is null"
                      " order by severidade='critico' desc,prazo,id", c["id"])
    b.append("## Alertas abertos")
    b += (_tabela(("Alerta", "Evidência", "Prazo"),
                  [(_t(a["titulo"]), _t(a["evidencia"]), br(a["prazo"])) for a in als])
          if als else ["Não há alerta aberto para este contrato."])
    b += ["## Por que ultrapassa a competência do fiscal",
          "[preencher: decisão ou providência necessária e por que não cabe ao fiscal]",
          "## Pedido", "[preencher: providência solicitada e prazo sugerido]"]
    ref = f"ocorrência {o['protocolo']}" if o else f"contrato {c['numero']}/{c['ano']}"
    return f"Encaminhamento — {ref}", b, ("fiscal_tecnico", "fiscal_setorial", "fiscal_administrativo")


def gerar_minuta(con, contrato_id, tipo, ocorrencia_id=None, competencia=None) -> tuple[str, str]:
    """Devolve (título, texto marcado). Não grava nada."""
    if tipo not in NOMES_MINUTA:
        raise ValueError("Tipo de minuta inválido.")
    if tipo == "notificacao" and not ocorrencia_id:
        raise ValueError("Escolha a ocorrência que será objeto da notificação.")
    if tipo == "relatorio_mensal" and not competencia:
        raise ValueError("Informe o mês de competência do relatório.")
    c = _contrato(con, contrato_id)
    comp = competencia.replace(day=1) if competencia else None
    o = None
    if ocorrencia_id and tipo in ("notificacao", "encaminhamento"):
        o = con.execute("select * from ocorrencias where id=%s and contrato_id=%s",
                        (ocorrencia_id, contrato_id)).fetchone()
        if not o:
            raise LookupError("Ocorrência não encontrada neste contrato")
    if tipo == "notificacao":
        titulo, blocos, papeis = _notificacao(con, c, o)
    elif tipo == "relatorio_mensal":
        titulo, blocos, papeis = _relatorio(con, c, comp)
    elif tipo == "encaminhamento":
        titulo, blocos, papeis = _encaminhamento(con, c, o)
    else:
        titulo, blocos, papeis = _recebimento(con, c, tipo == "recebimento_definitivo", comp)
    blocos = [AVISO] + blocos + _assinatura(con, contrato_id, papeis)
    return titulo, "\n\n".join(blocos) + "\n"


# ---------- Word ----------

def _runs(paragrafo, texto, negrito=False):
    partes = texto.split("**")
    if len(partes) % 2 == 0:              # marcador sem par: mantém o texto como está
        partes[-2:] = ["**".join(partes[-2:])]
    for i, parte in enumerate(partes):
        if parte:
            paragrafo.add_run(parte).bold = True if negrito or i % 2 == 1 else None


def _campo(paragrafo, instrucao):
    f = OxmlElement("w:fldSimple")
    f.set(qn("w:instr"), instrucao)
    r, t = OxmlElement("w:r"), OxmlElement("w:t")
    t.text = "1"
    r.append(t)
    f.append(r)
    paragrafo._p.append(f)


def _tabela_word(doc, linhas):
    dados = [[x.strip() for x in ln.strip().strip("|").split("|")] for ln in linhas]
    dados = [d for d in dados if not all(re.fullmatch(r":?-{2,}:?", x) for x in d)]
    if not dados:
        return
    n = max(len(d) for d in dados)
    tab = doc.add_table(rows=len(dados), cols=n)
    tab.style = "Table Grid"
    # largura proporcional ao conteúdo, para colunas curtas não ocuparem o espaço das longas
    pesos = [min(max(max((len(d[j]) for d in dados if j < len(d)), default=0), 9), 55) for j in range(n)]
    larguras = [Cm(16 * p / sum(pesos)) for p in pesos]
    tab.autofit = False
    for j, coluna in enumerate(tab.columns):
        coluna.width = larguras[j]
    for i, linha in enumerate(tab.rows):
        for j, celula in enumerate(linha.cells):
            celula.width = larguras[j]
            p = celula.paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            _runs(p, dados[i][j] if j < len(dados[i]) else "", negrito=i == 0)
    tr = tab.rows[0]._tr.get_or_add_trPr()
    tr.append(OxmlElement("w:tblHeader"))
    doc.add_paragraph().paragraph_format.space_after = Pt(0)


def minuta_docx(con, minuta_id) -> bytes:
    m = con.execute("select m.*,c.numero,c.ano from minutas m join contratos c on c.id=m.contrato_id where m.id=%s",
                    (minuta_id,)).fetchone()
    if not m:
        raise LookupError("Minuta não encontrada")
    doc = Document()
    s = doc.sections[0]
    s.page_width, s.page_height = Cm(21), Cm(29.7)
    s.left_margin = s.right_margin = s.top_margin = s.bottom_margin = Cm(2.5)
    for nome, tam in (("Normal", 11), ("Heading 1", 14), ("Heading 2", 12), ("List Bullet", 11),
                      ("Header", 9), ("Footer", 9)):
        estilo = doc.styles[nome]
        estilo.font.name, estilo.font.size = "Calibri", Pt(tam)
        fontes = estilo.element.get_or_add_rPr().get_or_add_rFonts()
        for a in ("ascii", "hAnsi", "eastAsia", "cs"):
            fontes.set(qn(f"w:{a}"), "Calibri")
        for a in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
            fontes.attrib.pop(qn(f"w:{a}"), None)
        if nome.startswith("Heading"):
            estilo.font.color.rgb = RGBColor(0, 0, 0)
            estilo.font.bold = True
    p = s.header.paragraphs[0]
    p.text, p.alignment = "MINUTA", WD_ALIGN_PARAGRAPH.RIGHT
    p = s.footer.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.add_run(f"Contrato {_t(m['numero'])}/{m['ano']} — página ")
    _campo(p, "PAGE")

    tabela, assinatura = [], False
    for linha in _CONTROLE.sub("", m["texto"]).split("\n") + [""]:
        ln = linha.strip()
        if ln.startswith("|"):
            tabela.append(ln)
            continue
        if tabela:
            _tabela_word(doc, tabela)
            tabela = []
        if not ln:
            continue
        if ln.startswith("## "):
            _runs(doc.add_heading(level=2), ln[3:])
        elif ln.startswith("# "):
            _runs(doc.add_heading(level=1), ln[2:])
        elif ln.startswith("- "):
            _runs(doc.add_paragraph(style="List Bullet"), ln[2:])
        else:
            if ln.startswith("________"):     # data, linha, nome e papel não se separam na quebra de página
                for anterior in doc.paragraphs[-1:]:
                    anterior.paragraph_format.keep_with_next = True
                assinatura = True
            _runs(p := doc.add_paragraph(), ln)
            p.paragraph_format.keep_with_next = assinatura and not ln.startswith("Fiscal ") \
                and not ln.startswith("Gestor ")
    saida = io.BytesIO()
    doc.save(saida)
    return saida.getvalue()


# ---------- linha do tempo ----------

def linha_do_tempo(con, contrato_id) -> list[dict]:
    """Eventos do contrato, do mais recente para o mais antigo."""
    c = _contrato(con, contrato_id)
    ev = []

    def add(em, categoria, titulo, detalhe="", autor=""):
        if em is None:
            return
        em = em.astimezone(config.FUSO) if isinstance(em, datetime) else _meia_noite(em)
        ev.append({"em": em, "categoria": categoria, "titulo": titulo, "detalhe": detalhe or "", "autor": autor or ""})

    def q(consulta):
        return _todos(con, consulta, contrato_id)

    add(c["data_assinatura"], "Contrato", "Assinatura do contrato", f"Contrato {c['numero']}/{c['ano']}")
    add(c["decisao_em"], "Vigência", f"Decisão de {c['decisao_vigencia']}", c["decisao_justificativa"])
    for a in q("select * from aditivos where contrato_id=%s order by id"):
        det = [_ponto(a["descricao"].strip())]
        if a["nova_vigencia_fim"]:
            det.append(f"Nova vigência até {br(a['nova_vigencia_fim'])}.")
        if a["novo_valor_global"] is not None:
            det.append(f"Novo valor global: {reais(a['novo_valor_global'])}.")
        if a["novo_valor_mensal"] is not None:
            det.append(f"Novo valor mensal: {reais(a['novo_valor_mensal'])}.")
        add(a["data"], "Aditivo", f"{ADITIVOS[a['tipo']]} — {a['numero']}", " ".join(det))
    for d in q("select d.*,u.nome from designacoes d join usuarios u on u.id=d.usuario_id where contrato_id=%s"
               " order by d.id"):
        det = f"{d['nome']}, portaria {d['portaria']}"
        add(d["inicio"], "Designação", f"Designação: {PAPEIS[d['papel']]}", det)
        add(d["fim"], "Designação", f"Fim da designação: {PAPEIS[d['papel']]}", det)
    for g in q("select * from garantias where contrato_id=%s order by id"):
        add(g["criado_em"], "Garantia", f"Garantia registrada: {g['tipo']}",
            f"{reais(g['valor'])}, validade {br(g['validade'])}")
    for x in q("select * from certidoes where contrato_id=%s order by id"):
        add(x["atualizado_em"], "Certidão", f"Certidão registrada: {x['tipo']}",
            f"Validade {br(x['validade'])}" if x["validade"] else "Sem validade registrada")
    for o in q("select o.*,u.nome from ocorrencias o left join usuarios u on u.id=o.criado_por where contrato_id=%s"
               " order by o.id"):
        add(o["ocorrida_em"], "Ocorrência", f"Ocorrência {o['protocolo']}: {o['tipo']}",
            f"{o['local']} — {o['descricao']} (registrada em {_data_hora(o['criado_em'])})", o["nome"])
    for t in q("select t.*,o.protocolo,u.nome from ocorrencia_tratamentos t join ocorrencias o on o.id=t.ocorrencia_id"
               " left join usuarios u on u.id=t.autor_id where o.contrato_id=%s order by t.id"):
        add(t["criado_em"], "Tratamento", f"Tratamento da ocorrência {t['protocolo']}",
            f"{t['texto']} (situação: {STATUS.get(t['novo_status'], t['novo_status'])})", t["nome"])
    for k in q("select k.*,u.nome from checklists k left join usuarios u on u.id=k.concluido_por where contrato_id=%s"
               " and concluido_em is not null order by k.id"):
        add(k["concluido_em"], "Checklist", f"Checklist de {k['competencia']:%m/%Y} concluído", "", k["nome"])
    for f in q("select f.*,i.codigo,i.unidade,u.nome from imr_fatos f join indicadores i on i.id=f.indicador_id"
               " left join usuarios u on u.id=f.criado_por where f.contrato_id=%s order by f.id"):
        ref = f"{f['codigo']}, competência {f['competencia']:%m/%Y}"
        add(f["criado_em"], "IMR", f"Fato de IMR: {ref}",
            f"{numero(f['quantidade'])} {f['unidade']} — {f['descricao']}", f["nome"])
        add(f["anulado_em"], "IMR", f"Fato de IMR anulado: {ref}", f["anulado_motivo"])
    for a in q("select a.*,u.nome from alertas a left join usuarios u on u.id=a.resolvido_por where contrato_id=%s"
               " order by a.id"):
        add(a["aberto_em"], "Alerta", f"Alerta aberto: {a['titulo']}", a["evidencia"], "Sistema")
        add(a["resolvido_em"], "Alerta", f"Alerta resolvido: {a['titulo']}", a["providencia"], a["nome"])
    for m in q("select m.*,u.nome from minutas m left join usuarios u on u.id=m.criado_por where contrato_id=%s"
               " order by m.id"):
        add(m["criado_em"], "Minuta", f"Minuta gerada: {m['titulo']}", NOMES_MINUTA.get(m["tipo"], m["tipo"]),
            m["nome"] or "Sistema")
    return sorted(ev, key=lambda e: e["em"], reverse=True)


# ---------- PDF ----------

_PASTA_FONTES = Path("/usr/share/fonts/truetype/dejavu")
_TROCAS = str.maketrans({"—": "-", "–": "-", "‘": "'", "’": "'", "“": '"', "”": '"', "−": "-", "×": "x",
                         "…": "...", "•": "-"})
VERMELHO, AMBAR, VERDE = (170, 0, 0), (150, 95, 0), (0, 110, 40)
SITUACOES = {"vermelho": ("Vermelho", VERMELHO), "amarelo": ("Âmbar", AMBAR), "verde": ("Verde", VERDE)}


class _Pdf(FPDF):
    def __init__(self, titulo):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.titulo = titulo
        regular, negrito = _PASTA_FONTES / "DejaVuSans.ttf", _PASTA_FONTES / "DejaVuSans-Bold.ttf"
        self.unicode = regular.exists() and negrito.exists()
        if self.unicode:
            self.add_font("DejaVu", "", str(regular))
            self.add_font("DejaVu", "B", str(negrito))
        self.fonte = "DejaVu" if self.unicode else "Helvetica"
        self.set_title(titulo)
        self.set_margins(12, 12, 12)
        self.set_auto_page_break(True, 16)
        self.add_page()

    def limpo(self, s, maximo=600) -> str:
        s = " ".join(_CONTROLE.sub("", str(s)).split())
        if len(s) > maximo:               # uma linha de tabela não pode passar da altura da página
            s = s[:maximo] + "…"
        return s if self.unicode else s.translate(_TROCAS).encode("latin-1", "replace").decode("latin-1")

    def footer(self):
        self.set_y(-12)
        self.set_font(self.fonte, "", 8)
        self.set_text_color(90)
        self.cell(0, 6, self.limpo(f"página {self.page_no()} de {{nb}}"), align="R")
        self.set_text_color(0)

    def texto(self, s, tam=9, negrito=False, cor=(0, 0, 0)):
        self.set_font(self.fonte, "B" if negrito else "", tam)
        self.set_text_color(*cor)
        self.multi_cell(0, tam * 0.5, self.limpo(s, 2000), new_x="LMARGIN", new_y="NEXT", align="L")
        self.set_text_color(0)

    def secao(self, s):
        if self.get_y() > self.h - 45:   # não deixa o título sozinho no pé da página
            self.add_page()
        self.ln(3)
        self.texto(s, 11, True)
        self.ln(1)

    def tabela(self, cabecalho, linhas, larguras, vazio="Nada a registrar."):
        """Célula é texto ou (texto, cor)."""
        if not linhas:
            self.texto(vazio)
            return
        self.set_font(self.fonte, "", 7.5)
        self.set_draw_color(150)
        with self.table(col_widths=larguras, text_align="LEFT", line_height=3.8, padding=0.8, v_align="TOP",
                        headings_style=FontFace(emphasis="BOLD", fill_color=(230, 230, 230))) as t:
            t.row([self.limpo(x) for x in cabecalho])
            for linha in linhas:
                r = t.row()
                for celula in linha:
                    if isinstance(celula, tuple):
                        r.cell(self.limpo(celula[0]), style=FontFace(emphasis="BOLD", color=celula[1]))
                    else:
                        r.cell(self.limpo(celula, 500))


def _nome_contrato(c) -> str:
    return f"{c['numero']}/{c['ano']} — {c['contratada_nome']}"


def relatorio_semanal_pdf(con, hoje) -> bytes:
    p = config.parametros(con)
    cs = _todos(con, "select * from contratos where status='ativo' order by ano,numero,id")
    por_id = {c["id"]: c for c in cs}
    alertas = _todos(con, "select a.*,u.nome as responsavel from alertas a left join usuarios u on u.id=a.responsavel_id"
                          " join contratos c on c.id=a.contrato_id and c.status='ativo'"
                          " where a.status='aberto' and a.condicao_cessou_em is null"
                          " order by a.severidade='critico' desc,a.prazo,a.id")
    abertos = {}
    for a in alertas:
        abertos.setdefault(a["contrato_id"], []).append(a)
    sit = {c["id"]: motor.situacao(abertos.get(c["id"], [])) for c in cs}

    pdf = _Pdf("Relatório semanal da carteira de contratos")
    pdf.texto(pdf.titulo, 15, True)
    pdf.texto(f"Posição em {br(hoje)}. Contratos ativos: {len(cs)}.", 9)
    job = con.execute("select * from execucoes where job='conferir_pncp' order by inicio desc,id desc limit 1").fetchone()
    if not job:
        pdf.texto("Atenção: não há execução registrada da conferência do PNCP. Os dados do PNCP podem estar "
                  "desatualizados.", 9, True, AMBAR)
    elif not job["ok"]:
        estado = "falhou" if job["ok"] is False else "não terminou"
        pdf.texto(f"Atenção: a última conferência do PNCP ({br(job['dia'])}) {estado}. Os dados do PNCP podem estar "
                  f"desatualizados. {job['detalhe'] or ''}", 9, True, AMBAR)

    job = con.execute("select * from execucoes where job='conferir_compras' order by inicio desc,id desc limit 1").fetchone()
    if job and job["ok"] is False:
        pdf.texto(f"Atenção: a última conferência do Compras.gov.br ({br(job['dia'])}) falhou. {job['detalhe'] or ''}",
                  9, True, AMBAR)

    pdf.secao("Resumo da carteira por situação")
    pdf.tabela(("Situação", "Critério", "Contratos"),
               [((SITUACOES[s][0], SITUACOES[s][1]), crit, str(sum(v == s for v in sit.values())))
                for s, crit in (("vermelho", "Há alerta crítico aberto"), ("amarelo", "Há alerta de atenção aberto"),
                                ("verde", "Sem alerta aberto"))], (30, 120, 36))
    ordem = {"vermelho": 0, "amarelo": 1, "verde": 2}
    pdf.ln(2)
    pdf.tabela(("Situação", "Contrato e contratada", "Objeto", "Fim da vigência"),
               [((SITUACOES[sit[c["id"]]][0], SITUACOES[sit[c["id"]]][1]), _nome_contrato(c), c["objeto"],
                 br(c["vigencia_fim"])) for c in sorted(cs, key=lambda c: ordem[sit[c["id"]]])],
               (19, 62, 82, 23), "Não há contratos ativos.")

    pdf.secao("Alertas abertos (críticos primeiro)")
    pdf.tabela(("Contrato", "Alerta", "Evidência", "Ação", "Responsável", "Prazo"),
               [(pdf.limpo(_nome_contrato(por_id[a["contrato_id"]]), 70),
                 (("Crítico: " if a["severidade"] == "critico" else "Atenção: ") + a["titulo"],
                  VERMELHO if a["severidade"] == "critico" else AMBAR),
                 a["evidencia"], a["acao"], a["responsavel"] or "Sem responsável", br(a["prazo"])) for a in alertas],
               (36, 27, 45, 38, 21, 19), "Não há alertas abertos.")

    def dias(d):
        n = (d - hoje).days
        if n < 0:
            return "Vencido", VERMELHO
        return (f"Vence em {n} dia(s)" if n else "Vence hoje"), AMBAR

    pdf.secao("Vencimentos de vigência nos próximos 120 dias (e vencidos)")
    pdf.tabela(("Contrato", "Fim", "Situação", "Decisão"),
               [(_nome_contrato(c), br(c["vigencia_fim"]), dias(c["vigencia_fim"]),
                 c["decisao_vigencia"] or "sem decisão")
                for c in sorted(cs, key=lambda c: c["vigencia_fim"])
                if c["vigencia_fim"] <= hoje + timedelta(days=120)], (96, 24, 36, 30))

    itens = []
    for g in _todos(con, "select distinct on (contrato_id) contrato_id,tipo,validade from garantias"
                         " order by contrato_id,validade desc,id"):
        if g["contrato_id"] in por_id and g["validade"] <= hoje + timedelta(days=p["garantia_dias"]):
            itens.append((g["validade"], g["contrato_id"], f"Garantia: {g['tipo']}"))
    for x in _todos(con, "select contrato_id,tipo,validade from certidoes where validade<=%s",
                    hoje + timedelta(days=p["certidao_dias"])):
        if x["contrato_id"] in por_id:
            itens.append((x["validade"], x["contrato_id"], f"Certidão: {x['tipo']}"))
    pdf.secao("Garantias e certidões vencidas ou a vencer")
    pdf.tabela(("Contrato", "Documento", "Validade", "Situação"),
               [(_nome_contrato(por_id[i]), nome, br(v), dias(v)) for v, i, nome in sorted(itens)], (80, 50, 24, 32))

    pdf.secao(f"Saldos de empenho abaixo de {p['saldo_atencao_meses']} meses")
    baixos = [(a, c) for c in cs if (a := autonomia_meses(c)) is not None and a < p["saldo_atencao_meses"]]
    pdf.tabela(("Contrato", "Saldo", "Data do saldo", "Cobertura"),
               [(_nome_contrato(c), reais(c["saldo_empenho"]),
                 br(c["saldo_data"]) if c["saldo_data"] else "não informada",
                 (f"{numero(a.quantize(Decimal('0.1')))} mês(es)",
                  VERMELHO if a < p["saldo_critico_meses"] else AMBAR))
                for a, c in sorted(baixos, key=lambda x: x[0])], (96, 34, 26, 30))

    pdf.secao("Alertas com prazo de resposta vencido")
    pdf.tabela(("Contrato", "Alerta", "Responsável", "Prazo", "Atraso"),
               [(_nome_contrato(por_id[a["contrato_id"]]), a["titulo"], a["responsavel"] or "Sem responsável",
                 br(a["prazo"]), f"{(hoje - a['prazo']).days} dia(s)") for a in alertas if a["prazo"] < hoje],
               (60, 58, 32, 20, 16))

    pdf.secao("Ocorrências abertas")
    pdf.tabela(("Protocolo", "Contrato", "Ocorrência", "Gravidade", "Situação", "Prazo"),
               [(o["protocolo"], _nome_contrato(o), f"{o['tipo']}: {o['descricao']}", GRAVIDADE[o["gravidade"]],
                 STATUS[o["status"]], br(o["prazo_correcao"]) if o["prazo_correcao"] else "sem prazo")
                for o in _todos(con, "select o.*,c.numero,c.ano,c.contratada_nome from ocorrencias o"
                                     " join contratos c on c.id=o.contrato_id where o.status<>'resolvida'"
                                     " order by o.ocorrida_em,o.id")], (20, 42, 67, 18, 20, 19))

    desde, fuso = hoje - timedelta(days=6), str(config.FUSO)
    prov = [(r["em"], _nome_contrato(r), "Alerta: " + str((r["antes"] or {}).get("titulo") or ""),
             str((r["depois"] or {}).get("providencia") or ""), r["nome"] or "")
            for r in _todos(con, "select t.*,c.numero,c.ano,c.contratada_nome,u.nome from trilha t"
                                 " join contratos c on c.id=t.contrato_id left join usuarios u on u.id=t.usuario_id"
                                 " where t.acao='alerta_resolvido' and (t.em at time zone %s)::date between %s and %s",
                            fuso, desde, hoje)]
    prov += [(r["criado_em"], _nome_contrato(r), f"Ocorrência {r['protocolo']}", r["texto"], r["nome"] or "")
             for r in _todos(con, "select t.*,o.protocolo,c.numero,c.ano,c.contratada_nome,u.nome"
                                  " from ocorrencia_tratamentos t join ocorrencias o on o.id=t.ocorrencia_id"
                                  " join contratos c on c.id=o.contrato_id left join usuarios u on u.id=t.autor_id"
                                  " where (t.criado_em at time zone %s)::date between %s and %s", fuso, desde, hoje)]
    pdf.secao("Providências registradas nos últimos 7 dias")
    pdf.tabela(("Data", "Contrato", "Referência", "Providência", "Autor"),
               [(_data(em), c, ref, texto, autor) for em, c, ref, texto, autor
                in sorted(prov, key=lambda x: x[0], reverse=True)], (19, 42, 37, 66, 22),
               "Nenhuma providência registrada no período.")
    return bytes(pdf.output())


def _linha_do_tempo_pdf(c, eventos) -> bytes:
    pdf = _Pdf(f"Linha do tempo do contrato {c['numero']}/{c['ano']}")
    pdf.texto(pdf.titulo, 14, True)
    pdf.texto(f"{c['contratada_nome']} — {c['objeto']}")
    pdf.texto(f"Gerada em {br(config.hoje())}. Eventos do mais recente para o mais antigo.", 8)
    pdf.ln(2)
    pdf.tabela(("Data", "Categoria", "Evento", "Autor"),
               [(e["em"].strftime("%d/%m/%Y %H:%M"), e["categoria"],
                 f"{e['titulo']}. {e['detalhe']}" if e["detalhe"] else e["titulo"], e["autor"] or "-")
                for e in eventos], (22, 23, 113, 28), "Nenhum evento registrado.")
    return bytes(pdf.output())


# ---------- pacote de evidências ----------

def _nome_seguro(nome: str, usados: set) -> str:
    """Só o nome do arquivo, sem caminho nem caractere proibido; repetidos ganham sufixo."""
    n = _CONTROLE.sub("", str(nome)).replace("\\", "/").split("/")[-1]
    n = re.sub(r'[<>:"|?*\t\r\n]', "_", n).strip(" .") or "arquivo"
    base, ext = (n.rsplit(".", 1)[0], "." + n.rsplit(".", 1)[1]) if "." in n else (n, "")
    base, ext = base[:80], ext[:12]
    n, i = base + ext, 2
    while n.lower() in usados:
        n, i = f"{base} ({i}){ext}", i + 1
    usados.add(n.lower())
    return n


def _csv_seguro(v) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s.startswith(("=", "+", "-", "@", "\t", "\r")) else s


def _json_simples(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    raise TypeError(type(v).__name__)


def pacote_zip(con, contrato_id) -> bytes:
    import zipfile

    c = _contrato(con, contrato_id)
    arquivos = {"linha-do-tempo.pdf": _linha_do_tempo_pdf(c, linha_do_tempo(con, contrato_id))}

    saida = io.StringIO()
    w = csv.writer(saida, delimiter=";")
    w.writerow(("id", "em", "usuario", "acao", "entidade", "entidade_id", "antes", "depois", "hash_anterior", "hash"))
    for r in _todos(con, "select t.*,u.nome from trilha t left join usuarios u on u.id=t.usuario_id"
                         " where t.contrato_id=%s order by t.id", contrato_id):
        js = [None if r[k] is None else json.dumps(r[k], ensure_ascii=False) for k in ("antes", "depois")]
        w.writerow([_csv_seguro(x) for x in (r["id"], r["em"].astimezone(config.FUSO).isoformat(),
                    r["nome"] or "Sistema", r["acao"], r["entidade"], r["entidade_id"], *js,
                    r["hash_anterior"], r["hash"])])
    arquivos["trilha.csv"] = saida.getvalue().encode("utf-8-sig")

    def q(consulta):
        return _todos(con, consulta, contrato_id)

    dados = {"contrato": c}
    for t in ("garantias", "certidoes", "aditivos", "documentos", "ocorrencias", "checklists", "indicadores",
              "imr_fatos", "alertas", "minutas"):
        dados[t] = q(f"select * from {t} where contrato_id=%s order by id")
    dados["designacoes"] = q("select d.*,u.nome from designacoes d join usuarios u on u.id=d.usuario_id"
                             " where d.contrato_id=%s order by d.id")
    dados["checklist_itens"] = q("select i.* from checklist_itens i join checklists k on k.id=i.checklist_id"
                                 " where k.contrato_id=%s order by i.id")
    dados["ocorrencia_tratamentos"] = q("select t.* from ocorrencia_tratamentos t join ocorrencias o"
                                        " on o.id=t.ocorrencia_id where o.contrato_id=%s order by t.id")
    anexos = q("select a.id,a.ocorrencia_id,a.nome,a.mime,a.sha256,a.criado_em,o.protocolo from ocorrencia_anexos a"
               " join ocorrencias o on o.id=a.ocorrencia_id where o.contrato_id=%s order by a.id")
    dados["ocorrencia_anexos"] = anexos
    dados["alerta_destinatarios"] = q("select d.* from alerta_destinatarios d join alertas a on a.id=d.alerta_id"
                                      " where a.contrato_id=%s order by d.alerta_id,d.usuario_id")
    dados["notificacoes"] = q("select n.* from notificacoes n join alertas a on a.id=n.alerta_id"
                              " where a.contrato_id=%s order by n.id")
    dados["usuarios"] = _todos(con, "select id,nome,perfil from usuarios order by id")
    citados = {v for linhas in dados.values() if isinstance(linhas, list) for x in linhas for k, v in x.items()
               if k in ("usuario_id", "criado_por", "autor_id", "respondido_por", "concluido_por",
                        "responsavel_id", "resolvido_por")}
    dados["usuarios"] = [u for u in dados["usuarios"] if u["id"] in citados]
    arquivos["contrato.json"] = json.dumps(dados, ensure_ascii=False, indent=2, default=_json_simples).encode()

    usados = set()
    for m in dados["minutas"]:
        nome = _nome_seguro(f"{m['id']}-{m['titulo'].replace('/', '-')}"[:80] + ".docx", usados)
        arquivos[f"minutas/{nome}"] = minuta_docx(con, m["id"])
    pastas = {}
    for a in anexos:
        pasta = re.sub(r"[^\w\-]", "-", a["protocolo"])
        nome = _nome_seguro(a["nome"], pastas.setdefault(pasta, set()))
        conteudo = con.execute("select conteudo from ocorrencia_anexos where id=%s", (a["id"],)).fetchone()["conteudo"]
        arquivos[f"anexos/{pasta}/{nome}"] = bytes(conteudo)

    leia = [f"Pacote de evidências — contrato {c['numero']}/{c['ano']} — {c['contratada_nome']}",
            f"Gerado em {config.agora():%d/%m/%Y %H:%M}.", "", "SHA-256  arquivo"]
    leia += [f"{hashlib.sha256(b).hexdigest()}  {n}" for n, b in arquivos.items()]
    arquivos["LEIA-ME.txt"] = ("\n".join(leia) + "\n").encode("utf-8-sig")

    z = io.BytesIO()
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        for nome, conteudo in arquivos.items():
            zf.writestr(nome, conteudo)
    return z.getvalue()
