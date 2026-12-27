"""Alertas, ocorrências, rotina mensal, IMR e minutas."""
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from .. import config, db, servicos
from ..seguranca import exigir, permissoes
from .comum import (DESIGNADO, TIPOS_MINUTA, args, aviso, campo, competencia, contrato_basico, data, dec, executar,
                    inteiro, ir, logado, markup, render, ver)

rotas = APIRouter()

TIPOS_OCORRENCIA = ("Posto descoberto", "Serviço mal executado", "Material inadequado", "Atraso",
                    "Falta de documento", "Segurança", "Outro")


def _registro(con, tabela, rid, nome):
    r = con.execute(f"select * from {tabela} where id=%s", (rid,)).fetchone()
    if not r:
        raise LookupError(f"{nome} não encontrado")
    return r


# ---------- alertas ----------

@rotas.get("/alertas/{aid}")
def alerta(aid: int, request: Request, usuario=Depends(logado)):
    with db.transacao() as con:
        a = _registro(con, "alertas", aid, "Alerta")
        perms = ver(con, usuario, a["contrato_id"])
        c = contrato_basico(con, a["contrato_id"])
        nomes = {r["id"]: r["nome"] for r in con.execute(
            "select id,nome from usuarios where id=any(%s)",
            ([a["responsavel_id"] or 0, a["resolvido_por"] or 0],))}
    return render(request, "alerta.html", usuario, a=a, c=c, perms=perms, nomes=nomes)


@rotas.post("/alertas/{aid}")
def resolver(aid: int, request: Request, usuario=Depends(logado)):
    with db.transacao() as con:
        ver(con, usuario, _registro(con, "alertas", aid, "Alerta")["contrato_id"])
    return executar(request, f"/alertas/{aid}", lambda con: servicos.resolver_alerta(
        con, usuario, aid, campo(request.state.form, "providencia")), "Providência registrada.")


# ---------- ocorrências ----------

def _contratos_para_ocorrencia(con, usuario):
    lista = con.execute(f"select c.id,c.numero,c.ano,c.objeto from contratos c where c.status='ativo' and {DESIGNADO}"
                        " order by c.ano,c.numero", args(usuario)).fetchall()
    return [c for c in lista if "ocorrencia" in permissoes(con, usuario, c["id"])]


def _form_ocorrencia(request, usuario, contratos, v, erro=None):
    return render(request, "ocorrencia_nova.html", usuario, 422 if erro else 200, contratos=contratos, v=v, erro=erro,
                  tipos=TIPOS_OCORRENCIA)


@rotas.get("/ocorrencias/nova")
def nova(request: Request, contrato: str = "", usuario=Depends(logado)):
    with db.transacao() as con:
        contratos = _contratos_para_ocorrencia(con, usuario)
        if contrato.isdigit() and len(contrato) < 10:
            ver(con, usuario, int(contrato))
            exigir(con, usuario, "ocorrencia", int(contrato))
    if not contrato and len(contratos) == 1:
        contrato = str(contratos[0]["id"])
    return _form_ocorrencia(request, usuario, contratos,
                            {"contrato_id": contrato, "ocorrida_em": f"{config.agora():%Y-%m-%dT%H:%M}"})


ASSINATURAS = ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG", "image/png"), (b"%PDF", "application/pdf"),
               (b"RIFF", "image/webp"))


def _anexos(f):
    arquivos = [a for a in f.getlist("foto") + f.getlist("arquivo") if getattr(a, "filename", "")]
    if len(arquivos) > 5:
        raise ValueError("Envie no máximo 5 arquivos.")
    lista = []
    for a in arquivos:
        conteudo = a.file.read(servicos.MAX_ANEXO + 1)
        mime = next((m for inicio, m in ASSINATURAS if conteudo.startswith(inicio)), a.content_type or "")
        lista.append((a.filename.replace("\\", "/").rsplit("/", 1)[-1], mime, conteudo))
    return lista


@rotas.post("/ocorrencias/nova")
def registrar(request: Request, usuario=Depends(logado)):
    f = request.state.form
    v = {k: campo(f, k) for k in ("contrato_id", "tipo", "local", "descricao", "gravidade", "ocorrida_em",
                                  "prazo_correcao", "preposto_nome")} | {"preposto_ciente": bool(f.get("preposto_ciente"))}
    tem_arquivo = any(getattr(a, "filename", "") for a in f.getlist("foto") + f.getlist("arquivo"))
    try:
        cid = inteiro(v["contrato_id"], "o contrato")
        if v["tipo"] not in TIPOS_OCORRENCIA:
            raise ValueError("Escolha o tipo da ocorrência.")
        try:
            quando = datetime.strptime(v["ocorrida_em"], "%Y-%m-%dT%H:%M").replace(tzinfo=config.FUSO)
        except ValueError:
            raise ValueError("Informe a data e a hora do fato.") from None
        if quando.year < 1990:
            raise ValueError("Informe a data e a hora do fato.")
        with db.transacao() as con:
            ver(con, usuario, cid)
            oid = servicos.registrar_ocorrencia(
                con, usuario, cid, v["tipo"], v["local"], v["descricao"], v["gravidade"], quando,
                data(v["prazo_correcao"], "o prazo de correção"), v["preposto_nome"], v["preposto_ciente"], _anexos(f))
    except ValueError as e:
        with db.transacao() as con:
            contratos = _contratos_para_ocorrencia(con, usuario)
        erro = str(e) + (" Anexe a foto ou o arquivo novamente." if tem_arquivo else "")
        return _form_ocorrencia(request, usuario, contratos, v, erro)
    aviso(request, "Ocorrência registrada.")
    return ir(f"/ocorrencias/{oid}")


@rotas.get("/ocorrencias/{oid}")
def ocorrencia(oid: int, request: Request, usuario=Depends(logado)):
    with db.transacao() as con:
        o = _registro(con, "ocorrencias", oid, "Ocorrência")
        perms = ver(con, usuario, o["contrato_id"])
        c = contrato_basico(con, o["contrato_id"])
        anexos = con.execute("select id,nome,mime from ocorrencia_anexos where ocorrencia_id=%s order by id", (oid,)).fetchall()
        tratamentos = con.execute("select t.*,u.nome from ocorrencia_tratamentos t left join usuarios u on u.id=t.autor_id"
                                  " where t.ocorrencia_id=%s order by t.id", (oid,)).fetchall()
        autor = con.execute("select nome from usuarios where id=%s", (o["criado_por"],)).fetchone()
        minutas = con.execute("select id,titulo from minutas where ocorrencia_id=%s order by id", (oid,)).fetchall()
    return render(request, "ocorrencia.html", usuario, o=o, c=c, perms=perms, anexos=anexos, tratamentos=tratamentos,
                  autor=autor, minutas=minutas)


def _da_ocorrencia(usuario, oid):
    with db.transacao() as con:
        o = _registro(con, "ocorrencias", oid, "Ocorrência")
        ver(con, usuario, o["contrato_id"])
    return o


@rotas.post("/ocorrencias/{oid}/tratamentos")
def tratar(oid: int, request: Request, usuario=Depends(logado)):
    _da_ocorrencia(usuario, oid)
    f = request.state.form
    return executar(request, f"/ocorrencias/{oid}", lambda con: servicos.tratar_ocorrencia(
        con, usuario, oid, campo(f, "texto"), campo(f, "novo_status"), campo(f, "preposto_nome") or None),
        "Andamento registrado.")


def _gerar(con, usuario, cid, tipo, ocorrencia_id=None, comp=None):
    from .. import documentos
    exigir(con, usuario, "minuta", cid)
    titulo, texto = documentos.gerar_minuta(con, cid, tipo, ocorrencia_id=ocorrencia_id, competencia=comp)
    mid = servicos.criar_minuta(con, usuario, cid, tipo, titulo, texto, ocorrencia_id=ocorrencia_id, competencia=comp)
    return f"/minutas/{mid}"


@rotas.post("/ocorrencias/{oid}/minutas")
def minuta_da_ocorrencia(oid: int, request: Request, usuario=Depends(logado)):
    o = _da_ocorrencia(usuario, oid)
    tipo = campo(request.state.form, "tipo")
    if tipo not in ("notificacao", "encaminhamento"):
        raise LookupError("Tipo de minuta não encontrado")
    return executar(request, f"/ocorrencias/{oid}",
                    lambda con: _gerar(con, usuario, o["contrato_id"], tipo, ocorrencia_id=oid))


@rotas.get("/anexos/{aid}")
def anexo(aid: int, usuario=Depends(logado)):
    with db.transacao() as con:
        a = con.execute("select a.*,o.contrato_id from ocorrencia_anexos a join ocorrencias o on o.id=a.ocorrencia_id"
                        " where a.id=%s", (aid,)).fetchone()
        if not a:
            raise LookupError("Anexo não encontrado")
        ver(con, usuario, a["contrato_id"])
        db.auditar(con, usuario["id"], "leitura", "anexo", aid, a["contrato_id"])
    mime = a["mime"] if a["mime"] in servicos.MIMES else "application/octet-stream"
    modo = "inline" if mime.startswith("image/") else "attachment"
    return Response(bytes(a["conteudo"]), media_type=mime, headers={
        "Content-Disposition": f"{modo}; filename*=UTF-8''{quote(a['nome'], safe='')}"})


# ---------- rotina mensal ----------

def _checklist(con, usuario, kid):
    k = _registro(con, "checklists", kid, "Checklist")
    return k, ver(con, usuario, k["contrato_id"])


@rotas.get("/rotina/{kid}")
def rotina(kid: int, request: Request, usuario=Depends(logado)):
    with db.transacao() as con:
        k, perms = _checklist(con, usuario, kid)
        c = contrato_basico(con, k["contrato_id"])
        itens = con.execute("select * from checklist_itens where checklist_id=%s order by ordem,id", (kid,)).fetchall()
    return render(request, "rotina.html", usuario, k=k, c=c, perms=perms, itens=itens,
                  respondidos=sum(1 for i in itens if i["resposta"]),
                  edita="checklist" in perms and not k["concluido_em"])


@rotas.post("/rotina/{kid}/itens/{item}")
def responder(kid: int, item: int, request: Request, usuario=Depends(logado)):
    f = request.state.form

    def gravar(con):
        _checklist(con, usuario, kid)
        if not con.execute("select 1 from checklist_itens where id=%s and checklist_id=%s", (item, kid)).fetchone():
            raise LookupError("Item não encontrado")
        servicos.responder_item(con, usuario, item, campo(f, "resposta"), campo(f, "observacao"))

    if request.headers.get("x-requisicao") == "fetch":
        try:
            with db.transacao() as con:
                gravar(con)
                n = con.execute("select count(resposta) as n from checklist_itens where checklist_id=%s", (kid,)).fetchone()["n"]
        except ValueError as e:
            return JSONResponse({"ok": False, "erro": str(e)}, 422)
        return JSONResponse({"ok": True, "respondidos": n})
    return executar(request, f"/rotina/{kid}#item-{item}", gravar, "Resposta salva.")


@rotas.post("/rotina/{kid}/concluir")
def concluir(kid: int, request: Request, usuario=Depends(logado)):
    with db.transacao() as con:
        _checklist(con, usuario, kid)
    return executar(request, f"/rotina/{kid}#concluir", lambda con: servicos.concluir_checklist(con, usuario, kid),
                    "Rotina do mês concluída.")


# ---------- IMR ----------

@rotas.get("/contratos/{cid}/imr")
def imr(cid: int, request: Request, mes: str = "", usuario=Depends(logado)):
    try:
        comp = competencia(mes)
    except ValueError as e:
        aviso(request, str(e), True)
        return ir(f"/contratos/{cid}/imr")
    with db.transacao() as con:
        perms = ver(con, usuario, cid)
        c = contrato_basico(con, cid)
        r = servicos.imr_do_mes(con, cid, comp)
        ocorrencias = con.execute("select id,protocolo,tipo from ocorrencias where contrato_id=%s order by id desc limit 100",
                                  (cid,)).fetchall()
    return render(request, "imr.html", usuario, c=c, perms=perms, r=r, comp=comp, ocorrencias=ocorrencias)


def _imr_acao(request, usuario, cid, mes, funcao, sucesso):
    with db.transacao() as con:
        ver(con, usuario, cid)
    destino = f"/contratos/{cid}/imr"
    try:
        destino += f"?mes={competencia(mes):%Y-%m}"
    except ValueError:
        pass
    return executar(request, destino, funcao, sucesso)


@rotas.post("/contratos/{cid}/imr/fatos")
def lancar(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form
    return _imr_acao(request, usuario, cid, campo(f, "mes"), lambda con: servicos.lancar_fato(
        con, usuario, cid, inteiro(campo(f, "indicador_id"), "o indicador"), competencia(campo(f, "mes")),
        dec(campo(f, "quantidade"), "a quantidade", True), campo(f, "descricao"),
        inteiro(campo(f, "ocorrencia_id"), "a ocorrência", obrigatorio=False)), "Fato lançado.")


@rotas.post("/contratos/{cid}/imr/fatos/{fid}/anular")
def anular(cid: int, fid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form

    def gravar(con):
        if not con.execute("select 1 from imr_fatos where id=%s and contrato_id=%s", (fid, cid)).fetchone():
            raise LookupError("Lançamento não encontrado")
        servicos.anular_fato(con, usuario, fid, campo(f, "motivo"))
    return _imr_acao(request, usuario, cid, campo(f, "mes"), gravar, "Lançamento anulado.")


@rotas.post("/contratos/{cid}/imr/indicadores")
def indicador(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form

    def gravar(con):
        fator = dec(campo(f, "fator"), "o fator", True)
        tol = dec(campo(f, "tolerancia"), "a tolerância") or 0
        teto = dec(campo(f, "teto_pct"), "o teto")
        if fator < 0 or tol < 0 or (teto is not None and not 0 <= teto <= 100):
            raise ValueError("Fator e tolerância não podem ser negativos; o teto vai de 0 a 100.")
        servicos.salvar_indicador(con, usuario, cid, campo(f, "codigo"), campo(f, "descricao"), campo(f, "unidade"),
                                  campo(f, "modo"), fator, campo(f, "clausula"), tol, teto)
    return _imr_acao(request, usuario, cid, campo(f, "mes"), gravar, "Indicador cadastrado.")


# ---------- minutas ----------

@rotas.post("/contratos/{cid}/minutas")
def gerar(cid: int, request: Request, usuario=Depends(logado)):
    f = request.state.form
    with db.transacao() as con:
        ver(con, usuario, cid)

    def gravar(con):
        tipo = campo(f, "tipo")
        if tipo not in TIPOS_MINUTA:
            raise ValueError("Escolha o tipo de minuta.")
        comp = competencia(campo(f, "competencia")) if tipo == "relatorio_mensal" else None
        oid = None
        if tipo in ("notificacao", "encaminhamento"):
            oid = inteiro(campo(f, "ocorrencia_id"), "a ocorrência", obrigatorio=False)
            if not oid:
                raise ValueError("Escolha a ocorrência a que a minuta se refere.")
            if not con.execute("select 1 from ocorrencias where id=%s and contrato_id=%s", (oid, cid)).fetchone():
                raise LookupError("Ocorrência não encontrada")
        return _gerar(con, usuario, cid, tipo, oid, comp)
    return executar(request, f"/contratos/{cid}#minutas", gravar)


def _minuta(con, usuario, mid):
    m = _registro(con, "minutas", mid, "Minuta")
    return m, ver(con, usuario, m["contrato_id"])


@rotas.get("/minutas/{mid}")
def minuta(mid: int, request: Request, usuario=Depends(logado)):
    with db.transacao() as con:
        m, perms = _minuta(con, usuario, mid)
        c = contrato_basico(con, m["contrato_id"])
    return render(request, "minuta.html", usuario, m=m, c=c, perms=perms, blocos=markup(m["texto"]), texto=m["texto"])


@rotas.post("/minutas/{mid}")
def salvar_minuta(mid: int, request: Request, usuario=Depends(logado)):
    with db.transacao() as con:
        m, perms = _minuta(con, usuario, mid)
        c = contrato_basico(con, m["contrato_id"])
    texto = request.state.form.get("texto") or ""
    texto = texto.replace("\r\n", "\n") if isinstance(texto, str) else ""
    try:
        with db.transacao() as con:
            servicos.editar_minuta(con, usuario, mid, texto)
    except ValueError as e:
        return render(request, "minuta.html", usuario, 422, m=m, c=c, perms=perms, blocos=markup(texto),
                      texto=texto, erro=str(e))
    aviso(request, "Minuta salva.")
    return ir(f"/minutas/{mid}")


@rotas.get("/minutas/{mid}/docx")
def docx(mid: int, usuario=Depends(logado)):
    with db.transacao() as con:
        m, _ = _minuta(con, usuario, mid)
        from .. import documentos
        conteudo = documentos.minuta_docx(con, mid)
        db.auditar(con, usuario["id"], "leitura", "minuta", mid, m["contrato_id"])
    return Response(conteudo, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f'attachment; filename="minuta-{mid}.docx"'})
