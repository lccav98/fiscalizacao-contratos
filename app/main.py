"""Aplicação web. `uvicorn app.main:app`."""
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import config, db
from .seguranca import Negado
from .servicos import MAX_ANEXO
from .telas import acesso, carteira, operacao
from .telas.comum import NaoLogado, conferir_csrf, ir, render

log = logging.getLogger("web")
LIMITE_CORPO = 5 * MAX_ANEXO + 2 * 1024 * 1024
CABECALHOS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


@asynccontextmanager
async def vida(_app):
    db.preparar()
    yield


app = FastAPI(lifespan=vida, dependencies=[Depends(conferir_csrf)], docs_url=None, redoc_url=None, openapi_url=None)

segredo = config.SEGREDO
if not segredo:
    segredo = secrets.token_urlsafe(48)
    log.warning("SEGREDO_SESSAO vazio: usando segredo aleatório; as sessões caem a cada reinício.")


@app.middleware("http")
async def protecoes(request: Request, call_next):
    if request.method == "POST":
        tamanho = request.headers.get("content-length", "")
        if not tamanho.isdigit():
            return PlainTextResponse("Envio sem tamanho declarado.", 411, headers=CABECALHOS)
        if int(tamanho) > LIMITE_CORPO:
            return PlainTextResponse("Envio grande demais. Use até 5 arquivos de 10 MB cada.", 413, headers=CABECALHOS)
    r = await call_next(request)
    r.headers.update(CABECALHOS)
    if not request.url.path.startswith("/static/"):
        r.headers.setdefault("Cache-Control", "no-store")
    return r


app.add_middleware(SessionMiddleware, secret_key=segredo, https_only=config.COOKIE_SEGURO, same_site="lax",
                   max_age=8 * 3600)
app.mount("/static", StaticFiles(directory=str(Path(__file__).with_name("static"))), name="static")
for modulo in (acesso, carteira, operacao):
    app.include_router(modulo.rotas)


def _erro(request: Request, status: int, titulo: str, texto: str):
    usuario = None
    uid = request.scope.get("session", {}).get("uid")
    if uid:
        try:
            with db.transacao() as con:
                usuario = con.execute("select id,nome,perfil from usuarios where id=%s and ativo", (uid,)).fetchone()
        except psycopg.Error:
            log.exception("erro ao montar página de erro")
    return render(request, "erro.html", usuario, status, titulo=titulo, texto=texto)


@app.exception_handler(NaoLogado)
def sem_login(request: Request, _exc):
    return ir("/entrar")


@app.exception_handler(Negado)
def negado(request: Request, exc: Negado):
    return _erro(request, 403, "Acesso não permitido", str(exc))


@app.exception_handler(LookupError)
def nao_encontrado(request: Request, exc: LookupError):
    if type(exc) is not LookupError:      # KeyError e IndexError são defeito, não "não encontrado"
        log.error("erro interno", exc_info=exc)
        return _erro(request, 500, "Algo deu errado", "O erro foi registrado. Volte e tente de novo.")
    return _erro(request, 404, "Não encontrado", str(exc) or "O registro pedido não existe.")


@app.exception_handler(RequestValidationError)
def endereco_invalido(request: Request, _exc):
    return _erro(request, 404, "Não encontrado", "O endereço pedido não existe.")


@app.exception_handler(psycopg.DataError)
def dado_invalido(request: Request, _exc):
    return _erro(request, 400, "Valor inválido", "Algum valor informado não é aceito. Volte e confira.")


@app.exception_handler(ImportError)
def indisponivel(request: Request, exc: ImportError):
    log.error("módulo indisponível", exc_info=exc)
    return _erro(request, 503, "Função indisponível", "Esta função não está disponível nesta instalação.")


@app.exception_handler(HTTPException)
def http(request: Request, exc: HTTPException):
    titulo = "Não encontrado" if exc.status_code == 404 else "Pedido não aceito"
    return _erro(request, exc.status_code, titulo, "Confira o endereço ou volte à página anterior.")


@app.get("/saude")
def saude():
    try:
        with db.transacao() as con:
            con.execute("select 1")
    except Exception:
        log.exception("banco indisponível")
        return JSONResponse({"ok": False}, 503)
    return {"ok": True}
