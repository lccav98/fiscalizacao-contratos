"""Entrada, avisos, trilha, relatórios, importação e administração."""
import base64
import binascii
import logging

import psycopg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from .. import config, db, servicos
from ..seguranca import FISCAIS, PERFIS, Negado, autenticar, exigir
from .comum import (args, aviso, campo, executar, inteiro, ir, logado, render, visiveis)

rotas = APIRouter()
log = logging.getLogger("telas")

PARAMETROS = {
    "continuidade_dias": "Continuidade: alertar serviço essencial sem sucessor (dias antes do fim)",
    "garantia_dias": "Garantia: alertar antes do vencimento (dias)",
    "saldo_atencao_meses": "Saldo: atenção quando cobrir menos de (meses)",
    "saldo_critico_meses": "Saldo: crítico quando cobrir menos de (meses)",
    "certidao_dias": "Certidões: alertar antes do vencimento (dias)",
    "ocorrencia_parada_dias": "Ocorrência considerada parada após (dias sem tratamento)",
    "rotina_dia_limite": "Rotina: dia limite no mês seguinte",
    "prazo_critico_dias": "Prazo para responder alerta crítico (dias)",
    "prazo_atencao_dias": "Prazo para responder alerta de atenção (dias)",
    "escalona_chefia_dias": "Subir à chefia após o prazo (dias)",
    "reverificacao_dias": "Reabrir se a condição persistir após a providência (dias)",
    "secaae_validade_dias": "Aviso da SECAAE que não se repete deixa de valer após (dias)",
    "relatorio_dia_semana": "Dia do relatório semanal (0 = segunda, 6 = domingo)",
}


def _demo():
    if not config.MODO_DEMONSTRACAO:
        return [], ""
    try:
        from ..seed import ACESSOS, SENHA_DEMO
    except ImportError:
        return [], ""
    return ACESSOS, SENHA_DEMO


def _login(request, email="", erro=None, status=200):
    acessos, senha = _demo()
    return render(request, "entrar.html", status=status, email=email, erro=erro, acessos=acessos, senha_demo=senha)


@rotas.get("/entrar")
def entrar(request: Request):
    if request.session.get("uid"):
        return ir("/")
    return _login(request)


@rotas.post("/entrar")
def entrar_post(request: Request):
    f = request.state.form
    email, senha = campo(f, "email"), f.get("senha") or ""
    with db.transacao() as con:        # sem exceção aqui dentro: a contagem de falhas precisa ser gravada
        u = autenticar(con, email, senha if isinstance(senha, str) else "")
    if not u:
        return _login(request, email, "E-mail ou senha não conferem. Após cinco erros o acesso fica "
                      "bloqueado por 15 minutos.", 401)
    request.session.clear()
    request.session["uid"] = u["id"]
    return ir("/")


@rotas.post("/sair")
def sair(request: Request):
    request.session.clear()
    return ir("/entrar")


@rotas.get("/")
def inicio(usuario=Depends(logado)):
    if usuario["perfil"] in FISCAIS:
        return ir("/hoje")
    return ir("/admin" if usuario["perfil"] == "admin" else "/painel")


@rotas.get("/avisos")
def avisos(request: Request, usuario=Depends(logado)):
    with db.transacao() as con:
        itens = con.execute(
            "select n.* from notificacoes n left join alertas a on a.id=n.alerta_id"
            " left join contratos c on c.id=a.contrato_id"
            f" where n.usuario_id=%(uid)s and (a.id is null or {visiveis(usuario)}) order by n.id desc limit 100",
            args(usuario)).fetchall()
    return render(request, "avisos.html", usuario, itens=itens)


# ---------- trilha ----------

@rotas.get("/trilha")
def trilha(request: Request, contrato: str = "", pessoa: str = "", acao: str = "", pagina: int = 1,
           usuario=Depends(logado)):
    if usuario["perfil"] not in ("consulta", "chefia", "admin", "secao_contratos"):
        raise Negado("A trilha é consultada pelo controle interno, chefia, Seção de Contratos e administração.")
    filtros, valores = [], []
    for coluna, v in (("t.contrato_id", contrato), ("t.usuario_id", pessoa)):
        if v.isdigit() and len(v) < 10:
            filtros.append(f"{coluna}=%s")
            valores.append(int(v))
    if acao:
        filtros.append("t.acao=%s")
        valores.append(acao)
    onde = " where " + " and ".join(filtros) if filtros else ""
    pagina = min(max(pagina, 1), 100000)
    with db.transacao() as con:
        linhas = con.execute(
            "select t.*,u.nome,c.numero,c.ano from trilha t left join usuarios u on u.id=t.usuario_id"
            f" left join contratos c on c.id=t.contrato_id{onde} order by t.id desc limit 51 offset %s",
            (*valores, (pagina - 1) * 50)).fetchall()
        contratos = con.execute("select id,numero,ano from contratos order by ano,numero").fetchall()
        pessoas = con.execute("select id,nome from usuarios order by nome").fetchall()
        acoes = [r["acao"] for r in con.execute("select distinct acao from trilha order by 1")]
        integridade = db.verificar_trilha(con)
    return render(request, "trilha.html", usuario, linhas=linhas[:50], mais=len(linhas) > 50, pagina=pagina,
                  contratos=contratos, pessoas=pessoas, acoes=acoes, integridade=integridade,
                  f={"contrato": contrato, "pessoa": pessoa, "acao": acao})


# ---------- relatórios ----------

def _carteira(usuario):
    if usuario["perfil"] in FISCAIS:
        raise Negado("O relatório semanal cobre a carteira inteira e não está disponível para fiscais.")


@rotas.get("/relatorios")
def relatorios(request: Request, usuario=Depends(logado)):
    _carteira(usuario)
    with db.transacao() as con:
        itens = con.execute("select id,referencia,criado_em from relatorios where tipo='semanal'"
                            " order by referencia desc limit 60").fetchall()
    return render(request, "relatorios.html", usuario, itens=itens,
                  pode_gerar=usuario["perfil"] in ("gestor", "chefia", "secao_contratos"))


@rotas.get("/relatorios/{rid}.pdf")
def relatorio_pdf(rid: int, usuario=Depends(logado)):
    _carteira(usuario)
    with db.transacao() as con:
        r = con.execute("select referencia,pdf from relatorios where id=%s", (rid,)).fetchone()
        if not r:
            raise LookupError("Relatório não encontrado")
        db.auditar(con, usuario["id"], "leitura", "relatorio", rid)
    return Response(bytes(r["pdf"]), media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="relatorio-semanal-{r["referencia"]}.pdf"'})


@rotas.post("/relatorios")
def gerar_relatorio(request: Request, usuario=Depends(logado)):
    if usuario["perfil"] not in ("gestor", "chefia", "secao_contratos"):
        raise Negado("Seu perfil não gera o relatório semanal.")
    try:
        from .. import jobs
        r = jobs.relatorio_semanal(forcar=True)
        aviso(request, "Relatório gerado." if r == "gerado" else "O relatório de hoje já estava gerado.")
    except Exception:
        log.exception("falha ao gerar o relatório semanal")
        aviso(request, "Não foi possível concluir a geração ou o envio. Confira a lista e tente de novo.", True)
    return ir("/relatorios")


# ---------- importação ----------

LIMITE_CSV = 1024 * 1024


@rotas.get("/importar")
def importar(request: Request, usuario=Depends(logado)):
    exigir(None, usuario, "importar")
    return render(request, "importar.html", usuario, analise=None)


@rotas.post("/importar")
def analisar(request: Request, usuario=Depends(logado)):
    exigir(None, usuario, "importar")
    arq = request.state.form.get("arquivo")
    conteudo = arq.file.read(LIMITE_CSV + 1) if getattr(arq, "filename", "") else b""
    if not conteudo or len(conteudo) > LIMITE_CSV:
        aviso(request, "Escolha um arquivo CSV de até 1 MB.", True)
        return ir("/importar")
    from .. import importacao
    try:
        with db.transacao() as con:
            analise = importacao.analisar(con, conteudo)
    except (ValueError, psycopg.DataError) as e:
        aviso(request, str(e) or "Não foi possível ler o arquivo.", True)
        return ir("/importar")
    return render(request, "importar.html", usuario, analise=analise, csv=base64.b64encode(conteudo).decode())


@rotas.post("/importar/confirmar")
def confirmar(request: Request, usuario=Depends(logado)):
    exigir(None, usuario, "importar")
    try:
        conteudo = base64.b64decode(campo(request.state.form, "csv"), validate=True)
    except (binascii.Error, ValueError):
        conteudo = b""
    if not conteudo or len(conteudo) > LIMITE_CSV:
        aviso(request, "Envie o arquivo novamente.", True)
        return ir("/importar")
    from .. import importacao
    try:
        with db.transacao() as con:
            r = importacao.aplicar(con, usuario, conteudo)
    except (ValueError, psycopg.DataError, psycopg.IntegrityError) as e:
        aviso(request, str(e) if isinstance(e, ValueError) else "O arquivo tem valores que não são aceitos.", True)
        return ir("/importar")
    return render(request, "importar.html", usuario, analise=None, resultado=r)


# ---------- administração ----------

@rotas.get("/admin")
def admin(request: Request, usuario=Depends(logado)):
    exigir(None, usuario, "usuarios")
    with db.transacao() as con:
        usuarios = con.execute("select id,nome,email,perfil,ativo from usuarios order by ativo desc,nome").fetchall()
        parametros = config.parametros(con)
    return render(request, "admin.html", usuario, usuarios=usuarios, parametros=parametros, rotulos=PARAMETROS)


@rotas.post("/admin/usuarios")
def salvar_usuario(request: Request, usuario=Depends(logado)):
    f = request.state.form

    def gravar(con):
        servicos.salvar_usuario(con, usuario, campo(f, "nome"), campo(f, "email"), campo(f, "perfil"),
                                senha=f.get("senha") or None, ativo=bool(f.get("ativo")),
                                usuario_id=inteiro(campo(f, "id"), "o usuário", obrigatorio=False))
    return executar(request, "/admin", gravar, "Usuário salvo.")


@rotas.post("/admin/parametros")
def salvar_parametro(request: Request, usuario=Depends(logado)):
    f = request.state.form

    def gravar(con):
        atuais = config.parametros(con)
        for chave in PARAMETROS:
            if chave not in f:
                continue
            t = campo(f, chave)
            if not t.isdigit() or len(t) > 4:
                raise ValueError(f"{PARAMETROS[chave]}: informe um número inteiro.")
            if int(t) != atuais[chave]:
                try:
                    servicos.salvar_parametro(con, usuario, chave, int(t))
                except ValueError as e:
                    raise ValueError(f"{PARAMETROS[chave]}: {e}") from None
    return executar(request, "/admin#parametros", gravar, "Parâmetros salvos.")
