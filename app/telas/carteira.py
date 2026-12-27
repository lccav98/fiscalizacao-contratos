"""O que fazer hoje, painel, equipe e ficha do contrato."""
import logging
from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from .. import config, db, motor, regras, servicos
from ..seguranca import FISCAIS, Negado, exigir, permissoes
from .comum import (DESIGNADO, TIPOS_CONTRATO, args, aviso, campo, competencia, contrato_basico, data, dec, executar,
                    inteiro, ir, logado, render, valor_campo, ver, visiveis)

rotas = APIRouter()
log = logging.getLogger("telas")


def _plural(n, um, varios):
    return f"{n} {um if n == 1 else varios}"


@rotas.get("/hoje")
def hoje(request: Request, usuario=Depends(logado)):
    h = config.hoje()
    mes = h.replace(day=1)
    with db.transacao() as con:
        p = config.parametros(con)
        a = args(usuario, mes=mes)
        contratos = con.execute(f"select c.* from contratos c where c.status='ativo' and {DESIGNADO}"
                                " order by c.ano,c.numero", a).fetchall()
        itens = []
        for x in con.execute(
                "select a.*,c.numero,c.ano,c.objeto from alertas a join contratos c on c.id=a.contrato_id"
                " join alerta_destinatarios d on d.alerta_id=a.id and d.usuario_id=%(uid)s"
                f" where a.status='aberto' and c.status='ativo' and {visiveis(usuario)}", a):
            itens.append({"prazo": x["prazo"], "peso": 0 if x["severidade"] == "critico" else 1, "tipo": "alerta", "x": x})
        checklists = con.execute(
            "select k.id,k.competencia,k.concluido_em,k.contrato_id,c.numero,c.ano,c.objeto,count(i.id) as total,"
            " count(i.resposta) as respondidos from checklists k join contratos c on c.id=k.contrato_id"
            " left join checklist_itens i on i.checklist_id=k.id"
            f" where c.status='ativo' and {DESIGNADO} and k.competencia<=%(mes)s group by k.id,c.id", a).fetchall()
        for x in checklists:
            if not x["concluido_em"]:
                itens.append({"prazo": regras.limite_rotina(x["competencia"], p["rotina_dia_limite"]), "peso": 2,
                              "tipo": "rotina", "x": x})
        com_mes = {x["contrato_id"] for x in checklists if x["competencia"] == mes}
        for c in contratos:
            if c["id"] not in com_mes and "checklist" in permissoes(con, usuario, c["id"]):
                itens.append({"prazo": regras.limite_rotina(mes, p["rotina_dia_limite"]), "peso": 2,
                              "tipo": "abrir", "x": c})
        for x in con.execute(
                "select o.*,c.numero,c.ano from ocorrencias o join contratos c on c.id=o.contrato_id"
                f" where o.status<>'resolvida' and c.status='ativo' and {DESIGNADO}", a):
            limite = x["prazo_correcao"] or (x["ultima_movimentacao"].astimezone(config.FUSO).date()
                                             + timedelta(days=p["ocorrencia_parada_dias"]))
            itens.append({"prazo": limite, "peso": 0 if x["gravidade"] == "grave" else 1, "tipo": "ocorrencia", "x": x})
        # Rotina e ocorrência já aparecem na lista; concluí-las encerra o alerta. Não mostrar em dobro.
        cobertos = {(i["x"]["contrato_id"], f"rotina:{i['x']['competencia']}") for i in itens if i["tipo"] == "rotina"}
        cobertos |= {(i["x"]["contrato_id"], f"ocorrencia:{i['x']['id']}") for i in itens if i["tipo"] == "ocorrencia"}
        itens = [i for i in itens if i["tipo"] != "alerta" or i["x"]["condicao_cessou_em"]
                 or (i["x"]["contrato_id"], i["x"]["chave"]) not in cobertos]
        itens.sort(key=lambda i: (i["prazo"], i["peso"]))
        proxima = None
        if not itens and contratos:
            datas = [(regras.limite_rotina(mes, p["rotina_dia_limite"]), f"prazo da rotina de {mes:%m/%Y}")]
            datas += [(c["vigencia_fim"], f"fim da vigência do contrato {c['numero']}/{c['ano']}") for c in contratos]
            ids = [c["id"] for c in contratos]
            for tabela, nome in (("garantias", "garantia"), ("certidoes", "certidão")):
                for r in con.execute(f"select validade from {tabela} where contrato_id=any(%s)", (ids,)):
                    datas.append((r["validade"], f"validade de {nome}"))
            proxima = min((d for d in datas if d[0] and d[0] >= h), default=None)
        pode_registrar = any("ocorrencia" in permissoes(con, usuario, c["id"]) for c in contratos)
    return render(request, "hoje.html", usuario, itens=itens, contratos=contratos, proxima=proxima,
                  pode_registrar=pode_registrar, mes=mes)


def _corte_secaae(con):
    return config.hoje() - timedelta(days=config.parametros(con)["secaae_validade_dias"])


@rotas.get("/secaae")
def secaae(request: Request, usuario=Depends(logado)):
    if usuario["perfil"] in FISCAIS:
        raise Negado("Os avisos da SECAAE de cada contrato estão na ficha do contrato.")
    with db.transacao() as con:
        lidos = con.execute("select * from emails_secaae order by enviado_em desc limit 30").fetchall()
        soltos = con.execute("select * from sinais_secaae where ativo and contrato_id is null and visto_em>=%s"
                             " order by ano desc nulls last,numero,id", (_corte_secaae(con),)).fetchall()
        ultima = con.execute("select inicio,ok,detalhe from execucoes where job='ler_emails' and ok is not null"
                             " order by inicio desc limit 1").fetchone()
    return render(request, "secaae.html", usuario, lidos=lidos, soltos=soltos, ultima=ultima)


@rotas.get("/painel")
def painel(request: Request, q: str = "", s: str = "", encerrados: str = "", usuario=Depends(logado)):
    if usuario["perfil"] in FISCAIS:
        return ir("/hoje")
    h = config.hoje()
    with db.transacao() as con:
        contratos = con.execute("select * from contratos where status=%s order by vigencia_fim,id",
                                ("encerrado" if encerrados else "ativo",)).fetchall()
        alertas = con.execute(
            "select a.*,u.nome as responsavel from alertas a join contratos c on c.id=a.contrato_id and c.status='ativo'"
            " left join usuarios u on u.id=a.responsavel_id where a.status='aberto'").fetchall()
        por_contrato = {}
        for a in alertas:
            por_contrato.setdefault(a["contrato_id"], []).append(a)
        garantias = {r["contrato_id"]: r["v"] for r in
                     con.execute("select contrato_id,max(validade) as v from garantias group by 1")}
        responsaveis = {}
        for r in con.execute(
                "select d.contrato_id,u.nome from designacoes d join usuarios u on u.id=d.usuario_id"
                " where d.inicio<=%s and (d.fim is null or d.fim>=%s)"
                " order by case d.papel when 'gestor' then 0 when 'fiscal_tecnico' then 1 else 2 end,d.id", (h, h)):
            responsaveis.setdefault(r["contrato_id"], r["nome"])
        certidoes = con.execute("select * from certidoes where validade between %s and %s",
                                (h, h + timedelta(days=120))).fetchall()
        tratamento = {r["responsavel_id"]: r["dias"] for r in con.execute(
            "select responsavel_id,avg(extract(epoch from resolvido_em-aberto_em)/86400) as dias from alertas"
            " where resolvido_em is not null group by 1")}
        ultimo = con.execute("select id,referencia from relatorios where tipo='semanal'"
                             " order by referencia desc limit 1").fetchone()
        falhas = [r["job"] for r in con.execute(
            "select distinct on (job) job,ok from execucoes where job in ('conferir_compras','conferir_pncp','ler_emails')"
            " and ok is not null order by job,inicio desc") if not r["ok"]]
        secaae = con.execute("select count(distinct (numero,ano,empresa,case when numero is null then ref end)) as n"
                             " from sinais_secaae where ativo and contrato_id is null and visto_em>=%s",
                             (_corte_secaae(con),)).fetchone()["n"]
        pncp_boa = con.execute("select fim from execucoes where job='conferir_pncp' and ok order by inicio desc limit 1").fetchone()
        pncp_ult = con.execute("select inicio,ok,detalhe from execucoes where job='conferir_pncp' and ok is not null"
                               " order by inicio desc limit 1").fetchone()
    contagem = {"vermelho": 0, "amarelo": 0, "verde": 0}
    for c in contratos:
        ativos = [a for a in por_contrato.get(c["id"], []) if a["condicao_cessou_em"] is None]
        c.update(situacao=motor.situacao(ativos), n_alertas=len(por_contrato.get(c["id"], [])),
                 garantia=garantias.get(c["id"]), responsavel=responsaveis.get(c["id"]),
                 dias=(c["vigencia_fim"] - h).days)
        contagem[c["situacao"]] += 1
    termo = q.strip().lower()
    ordem = {"vermelho": 0, "amarelo": 1, "verde": 2}
    lista = sorted((c for c in contratos
                    if (s not in ordem or c["situacao"] == s) and
                    (not termo or termo in f"{c['numero']}/{c['ano']} {c['objeto']} {c['contratada_nome']} "
                                           f"{c['contratada_cnpj']} {c['responsavel'] or ''}".lower())),
                   key=lambda c: (ordem[c["situacao"]], c["vigencia_fim"]))
    limite = h + timedelta(days=120)
    mapa = {c["id"]: c for c in contratos}
    vencimentos = [(c["vigencia_fim"], "Vigência", c) for c in contratos if c["vigencia_fim"] <= limite]
    vencimentos += [(v, "Garantia", mapa[i]) for i, v in garantias.items() if i in mapa and v <= limite]
    vencimentos += [(x["validade"], x["tipo"], mapa[x["contrato_id"]]) for x in certidoes if x["contrato_id"] in mapa]
    vencimentos.sort(key=lambda v: (v[0], v[2]["id"]))
    grupos = {}
    for a in alertas:
        g = grupos.setdefault(a["responsavel_id"], {"nome": a["responsavel"] or "Sem responsável", "n": 0,
                                                     "vencidos": 0, "idade": 0})
        g["n"] += 1
        g["vencidos"] += a["prazo"] < h
        g["idade"] += (h - a["aberto_em"].astimezone(config.FUSO).date()).days
    for rid, g in grupos.items():
        g["idade"] = round(g["idade"] / g["n"])
        g["tratamento"] = None if tratamento.get(rid) is None else round(tratamento[rid])
    return render(request, "painel.html", usuario, contratos=lista, total=len(contratos), contagem=contagem, q=q, s=s,
                  encerrados=encerrados, vencimentos=vencimentos,
                  grupos=sorted(grupos.values(), key=lambda g: g["nome"]), ultimo=ultimo,
                  pncp_boa=pncp_boa, pncp_ult=pncp_ult, falhas=falhas, secaae=secaae)


@rotas.get("/equipe")
def equipe(request: Request, usuario=Depends(logado)):
    if usuario["perfil"] not in ("gestor", "chefia", "secao_contratos", "consulta"):
        raise Negado("A visão por fiscal é usada por gestor, chefia, Seção de Contratos e consulta.")
    h = config.hoje()
    vig = "d.inicio<=%(h)s and (d.fim is null or d.fim>=%(h)s)"
    with db.transacao() as con:
        pessoas = {}
        for r in con.execute(
                "select u.id,u.nome,u.perfil,c.id as cid,c.numero,c.ano from usuarios u"
                f" left join designacoes d on d.usuario_id=u.id and d.papel<>'gestor' and {vig}"
                " left join contratos c on c.id=d.contrato_id and c.status='ativo'"
                " where u.ativo and (u.perfil like 'fiscal%%' or c.id is not null) order by u.nome,c.ano,c.numero", {"h": h}):
            p = pessoas.setdefault(r["id"], {"nome": r["nome"], "perfil": r["perfil"], "contratos": {}})
            if r["cid"]:
                p["contratos"][r["cid"]] = f"{r['numero']}/{r['ano']}"
        for p in pessoas.values():
            ids = list(p["contratos"])
            p["rotinas"] = con.execute("select count(*) as n from checklists where contrato_id=any(%s)"
                                       " and concluido_em is null and competencia<=%s", (ids, h)).fetchone()["n"]
            p["ocorrencias"] = con.execute("select count(*) as n from ocorrencias where contrato_id=any(%s)"
                                           " and status<>'resolvida'", (ids,)).fetchone()["n"]
        vencidos = {r["responsavel_id"]: r["n"] for r in con.execute(
            "select a.responsavel_id,count(*) as n from alertas a join contratos c on c.id=a.contrato_id"
            " and c.status='ativo' where a.status='aberto' and a.condicao_cessou_em is null and a.prazo<%s group by 1", (h,))}
    for uid, p in pessoas.items():
        p["vencidos"] = vencidos.get(uid, 0)
    return render(request, "equipe.html", usuario, pessoas=list(pessoas.values()))


# ---------- cadastro ----------

TEXTOS = ("numero", "objeto", "tipo", "contratada_nome", "contratada_cnpj", "orgao_cnpj", "unidade_codigo", "processo_sei")
VALORES = {"valor_global": "o valor global", "valor_mensal": "o valor mensal", "saldo_empenho": "o saldo de empenho",
           "imr_teto_pct": "o teto do IMR"}
DATAS = {"data_assinatura": "a data de assinatura", "vigencia_inicio": "o início da vigência",
         "vigencia_fim": "o fim da vigência", "saldo_data": "a data do saldo"}
MARCAS = ("contratacao_direta", "essencial", "nova_contratacao_andamento", "garantia_exigida")


def _dados_contrato(f) -> dict:
    d = {k: campo(f, k) for k in TEXTOS}
    ano = campo(f, "ano")
    d["ano"] = inteiro(ano, "o ano") if ano else None
    if d["ano"] is not None and not 1990 <= d["ano"] <= 2100:
        raise ValueError("Ano inválido.")
    d |= {k: dec(campo(f, k), n) for k, n in VALORES.items()}
    if d["imr_teto_pct"] is not None and not 0 <= d["imr_teto_pct"] <= 100:
        raise ValueError("O teto do IMR é um percentual entre 0 e 100.")
    d |= {k: data(campo(f, k), n) for k, n in DATAS.items()}
    d |= {k: bool(f.get(k)) for k in MARCAS}
    return d


def _form_contrato(request, usuario, valores, cid=None, erro=None):
    return render(request, "contrato_form.html", usuario, 422 if erro else 200, v=valores, cid=cid, erro=erro)


@rotas.get("/contratos/novo")
def novo(request: Request, usuario=Depends(logado)):
    exigir(None, usuario, "importar")
    return _form_contrato(request, usuario, {"ano": str(config.hoje().year)})


@rotas.get("/contratos/{cid}/editar")
def editar(cid: int, request: Request, usuario=Depends(logado)):
    with db.transacao() as con:
        ver(con, usuario, cid)
        exigir(con, usuario, "cadastro", cid)
        c = contrato_basico(con, cid)
    v = {k: valor_campo(c[k]) for k in (*TEXTOS, *VALORES, *DATAS)}
    v["ano"] = str(c["ano"])
    v |= {k: c[k] for k in MARCAS}
    return _form_contrato(request, usuario, v, cid)


def _salvar(request, usuario, cid):
    f = request.state.form
    valores = {k: campo(f, k) for k in (*TEXTOS, *VALORES, *DATAS, "ano")} | {k: bool(f.get(k)) for k in MARCAS}
    try:
        with db.transacao() as con:
            if cid is not None:
                ver(con, usuario, cid)
            novo_id = servicos.salvar_contrato(con, usuario, _dados_contrato(f), cid)
    except ValueError as e:
        return _form_contrato(request, usuario, valores, cid, str(e))
    aviso(request, "Contrato salvo.")
    return ir(f"/contratos/{novo_id}")


@rotas.post("/contratos/novo")
def criar(request: Request, usuario=Depends(logado)):
    exigir(None, usuario, "importar")
    return _salvar(request, usuario, None)


@rotas.post("/contratos/{cid}/editar")
def alterar(cid: int, request: Request, usuario=Depends(logado)):
    return _salvar(request, usuario, cid)


# ---------- ficha ----------

@rotas.get("/contratos/{cid}")
def ficha(cid: int, request: Request, tudo: str = "", usuario=Depends(logado)):
    h = config.hoje()
    with db.transacao() as con:
        perms = ver(con, usuario, cid)
        c = motor.carregar(con, cid)

        def todos(consulta):
            return con.execute(consulta, (cid,)).fetchall()

        alertas = todos("select a.*,u.nome as responsavel from alertas a left join usuarios u on u.id=a.responsavel_id"
                        " where a.contrato_id=%s order by (a.status='resolvido'),a.prazo")
        ctx = {
            "alertas": alertas,
            "designacoes": todos("select d.*,u.nome from designacoes d join usuarios u on u.id=d.usuario_id"
                                 " where d.contrato_id=%s order by (d.fim is not null and d.fim<current_date),d.papel,d.id"),
            "aditivos": todos("select * from aditivos where contrato_id=%s order by data desc,id desc"),
            "documentos": todos("select * from documentos where contrato_id=%s order by id desc"),
            "ocorrencias": todos("select * from ocorrencias where contrato_id=%s order by (status='resolvida'),id desc"),
            "minutas": todos("select id,tipo,titulo,atualizado_em from minutas where contrato_id=%s order by id desc"),
            "usuarios": con.execute("select id,nome,perfil from usuarios where ativo and perfil not in"
                                    " ('consulta','admin') order by nome").fetchall() if "designar" in perms else [],
        }
        try:
            from .. import documentos
            with con.transaction():
                linha = documentos.linha_do_tempo(con, cid)
        except ImportError:
            linha = None
        db.auditar(con, usuario["id"], "leitura", "contrato", cid, cid)
    c["checklists"].sort(key=lambda k: k["competencia"], reverse=True)
    abertos = [a for a in alertas if a["status"] == "aberto"]
    return render(request, "contrato.html", usuario, c=c, perms=perms, situacao=motor.situacao(abertos),
                  linha=linha if linha is None or tudo else linha[:30], total_linha=len(linha or []),
                  garantia_ate=max((g["validade"] for g in c["garantias"]), default=None),
                  dias=(c["vigencia_fim"] - h).days, mes=h.replace(day=1),
                  mes_anterior=(h.replace(day=1) - timedelta(days=1)).replace(day=1), **ctx)


def _acao(request, usuario, cid, ancora, funcao, sucesso):
    with db.transacao() as con:
        ver(con, usuario, cid)
    return executar(request, f"/contratos/{cid}#{ancora}", funcao, sucesso)


@rotas.post("/contratos/{cid}/designacoes")
def designar(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form
    return _acao(request, usuario, cid, "responsaveis", lambda con: servicos.designar(
        con, usuario, cid, inteiro(campo(f, "usuario_id"), "a pessoa"), campo(f, "papel"), campo(f, "portaria"),
        data(campo(f, "inicio"), "o início", True), data(campo(f, "fim"), "o fim")), "Designação registrada.")


@rotas.post("/contratos/{cid}/designacoes/{did}/encerrar")
def encerrar_designacao(cid: int, did: int, request: Request, usuario=Depends(logado)):
    f = request.state.form

    def gravar(con):
        if not con.execute("select 1 from designacoes where id=%s and contrato_id=%s", (did, cid)).fetchone():
            raise LookupError("Designação não encontrada")
        servicos.encerrar_designacao(con, usuario, did, data(campo(f, "fim"), "o último dia", True))
    return _acao(request, usuario, cid, "responsaveis", gravar, "Designação encerrada.")


@rotas.post("/contratos/{cid}/garantias")
def garantia(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form
    return _acao(request, usuario, cid, "garantias", lambda con: servicos.salvar_garantia(
        con, usuario, cid, campo(f, "tipo"), dec(campo(f, "valor"), "o valor da garantia", True),
        data(campo(f, "validade"), "a validade", True), campo(f, "referencia") or None), "Garantia registrada.")


@rotas.post("/contratos/{cid}/certidoes")
def certidao(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form
    return _acao(request, usuario, cid, "garantias", lambda con: servicos.salvar_certidao(
        con, usuario, cid, campo(f, "tipo"), data(campo(f, "validade"), "a validade"),
        campo(f, "referencia") or None), "Certidão salva.")


@rotas.post("/contratos/{cid}/saldo")
def saldo(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form

    def gravar(con):
        v = dec(campo(f, "saldo_empenho"), "o saldo", True)
        d = data(campo(f, "saldo_data"), "a data do saldo", True)
        servicos.atualizar_saldo(con, usuario, cid, v, d)
    return _acao(request, usuario, cid, "saldo", gravar, "Saldo atualizado.")


@rotas.post("/contratos/{cid}/aditivos")
def aditivo(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form

    def gravar(con):
        tipo = campo(f, "tipo")
        if tipo not in ("prorrogacao", "valor", "reajuste", "repactuacao", "outro"):
            raise ValueError("Escolha o tipo do aditivo.")
        servicos.registrar_aditivo(
            con, usuario, cid, tipo, campo(f, "numero"), data(campo(f, "data"), "a data", True),
            campo(f, "descricao"), data(campo(f, "nova_vigencia_fim"), "o novo fim da vigência"),
            dec(campo(f, "novo_valor_global"), "o novo valor global"),
            dec(campo(f, "novo_valor_mensal"), "o novo valor mensal"))
    return _acao(request, usuario, cid, "aditivos", gravar, "Aditivo registrado.")


@rotas.post("/contratos/{cid}/documentos")
def documento(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form
    return _acao(request, usuario, cid, "documentos", lambda con: servicos.adicionar_documento(
        con, usuario, cid, campo(f, "tipo"), campo(f, "titulo"), campo(f, "referencia")), "Referência adicionada.")


@rotas.post("/contratos/{cid}/decisao")
def decisao(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form
    return _acao(request, usuario, cid, "decisao", lambda con: servicos.decidir_vigencia(
        con, usuario, cid, campo(f, "decisao"), campo(f, "justificativa")), "Decisão de vigência registrada.")


@rotas.post("/contratos/{cid}/encerrar")
def encerrar(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form

    def gravar(con):
        if not f.get("confirmo"):
            raise ValueError("Marque a confirmação para encerrar o contrato.")
        servicos.encerrar_contrato(con, usuario, cid, campo(f, "motivo"))
    return _acao(request, usuario, cid, "encerramento", gravar, "Contrato encerrado.")


@rotas.post("/contratos/{cid}/rotina")
def abrir_rotina(cid: int, request: Request, usuario=Depends(logado)):
    def gravar(con):
        exigir(con, usuario, "checklist", cid)
        if contrato_basico(con, cid)["status"] != "ativo":
            raise ValueError("Contrato encerrado não tem rotina.")
        from .. import checklists
        return f"/rotina/{checklists.abrir(con, cid, competencia(campo(request.state.form, 'mes')))}"
    return _acao(request, usuario, cid, "rotina", gravar, None)


@rotas.post("/contratos/{cid}/conferir")
def conferir_fontes(cid: int, request: Request, usuario=Depends(logado)):
    """Consulta o Compras.gov.br e o PNCP. A falha de uma fonte não impede a outra."""
    with db.transacao() as con:
        if not ver(con, usuario, cid) & {"cadastro", "alerta"}:
            raise Negado("Seu perfil não permite conferir as fontes oficiais neste contrato.")
        contrato_basico(con, cid)
    if config.MODO_DEMONSTRACAO:
        aviso(request, "Na demonstração os contratos são fictícios; a consulta às fontes oficiais fica desligada.", True)
        return ir(f"/contratos/{cid}")
    from .. import compras, pncp
    for nome, fonte in (("Compras.gov.br", compras), ("PNCP", pncp)):
        try:
            with db.transacao() as con:
                r = fonte.conferir(con, cid)
                motor.recalcular(con, cid)
                db.auditar(con, usuario["id"], "conferencia_pedida", "contrato", cid, cid,
                           depois={"fonte": nome, "resultado": r})
            aviso(request, f"{nome}: contrato {'localizado' if r == 'localizado' else 'não localizado'}.")
        except ValueError as e:
            aviso(request, str(e), True)
        except Exception:
            log.exception("falha na conferência: %s", nome)
            aviso(request, f"Não foi possível consultar o {nome} agora. Tente mais tarde; nada foi alterado.", True)
    return ir(f"/contratos/{cid}")


@rotas.get("/contratos/{cid}/pacote.zip")
def pacote(cid: int, usuario=Depends(logado)):
    with db.transacao() as con:
        ver(con, usuario, cid)
        c = contrato_basico(con, cid)
        db.auditar(con, usuario["id"], "leitura", "pacote", cid, cid)
        from .. import documentos
        conteudo = documentos.pacote_zip(con, cid)
    nome = "".join(x if x.isascii() and x.isalnum() else "-" for x in f"{c['numero']}-{c['ano']}")
    return Response(conteudo, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="contrato-{nome}.zip"'})
