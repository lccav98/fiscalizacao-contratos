"""Apoio das telas: sessão, CSRF, renderização, leitura de formulários e permissões de leitura."""
import logging
import re
import secrets
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import psycopg
from fastapi import Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from .. import config, regras
from ..db import transacao
from ..seguranca import FISCAIS, PERFIS, Negado, permissoes

log = logging.getLogger("telas")
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))

PAPEIS = {p: PERFIS[p] for p in ("gestor", "fiscal_tecnico", "fiscal_administrativo", "fiscal_setorial")}
TIPOS_CONTRATO = {"mao_de_obra": "Serviço com mão de obra", "continuado": "Serviço continuado",
                  "fornecimento": "Fornecimento", "escopo": "Escopo definido"}
TIPOS_ADITIVO = {"prorrogacao": "Prorrogação", "valor": "Alteração de valor", "reajuste": "Reajuste",
                 "repactuacao": "Repactuação", "outro": "Outro"}
TIPOS_MINUTA = {"notificacao": "Notificação à contratada", "relatorio_mensal": "Relatório mensal de fiscalização",
                "recebimento_provisorio": "Termo de recebimento provisório",
                "recebimento_definitivo": "Termo de recebimento definitivo", "encaminhamento": "Encaminhamento ao gestor"}
GRAVIDADES = {"leve": "Leve", "media": "Média", "grave": "Grave"}
STATUS_OC = {"aberta": "Aberta", "em_tratamento": "Em tratamento", "resolvida": "Resolvida"}
RESPOSTAS = {"conforme": "Conforme", "problema": "Problema", "nao_se_aplica": "Não se aplica"}
PNCP = {"nao_verificado": "Não conferido", "localizado": "Localizado", "nao_localizado": "Não localizado"}
SITUACOES = {"vermelho": "Crítico", "amarelo": "Atenção", "verde": "Em dia"}
ESCALONAMENTO = {0: "Com o responsável", 1: "Subiu ao gestor", 2: "Subiu à chefia"}


class NaoLogado(Exception):
    pass


# ---------- formatação ----------

def data_br(v):
    if not v:
        return "—"
    if isinstance(v, datetime):
        v = v.astimezone(config.FUSO) if v.tzinfo else v
    return regras.br(v)


def datahora(v):
    if not v:
        return "—"
    if not isinstance(v, datetime):
        return data_br(v)
    v = v.astimezone(config.FUSO) if v.tzinfo else v
    return v.strftime("%d/%m/%Y %H:%M")


def dinheiro(v):
    return "—" if v is None else regras.reais(v)


def valor_campo(v):
    """Valor de banco no formato que o campo de formulário espera."""
    if v is None:
        return ""
    if isinstance(v, Decimal):
        s = f"{v:f}"
        inteiro, _, frac = s.partition(".")
        frac = frac.rstrip("0")
        if frac and len(frac) < 2:
            frac += "0"
        inteiro = f"{int(inteiro):,}".replace(",", ".")
        return f"{inteiro},{frac}" if frac else inteiro
    return str(v)


def quando(d: date) -> str:
    n = (d - config.hoje()).days
    if n < -1:
        return f"venceu há {-n} dias"
    return {-1: "venceu ontem", 0: "vence hoje", 1: "vence amanhã"}.get(n, f"vence em {n} dias")


def autonomia(c):
    a = regras.autonomia_meses(c)
    if a is None:
        return "—"
    n = f"{a:.1f}".replace(".", ",")
    return f"{n} {'mês' if a < 2 else 'meses'}"


templates.env.filters.update(br=data_br, datahora=datahora, reais=dinheiro, campo=valor_campo, quando=quando,
                             numero=lambda v: "—" if v is None else regras.numero(v),
                             mes=lambda d: f"{d:%m/%Y}")
templates.env.globals.update(PERFIS=PERFIS, PAPEIS=PAPEIS, TIPOS_CONTRATO=TIPOS_CONTRATO, TIPOS_ADITIVO=TIPOS_ADITIVO,
                             TIPOS_MINUTA=TIPOS_MINUTA, GRAVIDADES=GRAVIDADES, STATUS_OC=STATUS_OC,
                             RESPOSTAS=RESPOSTAS, PNCP=PNCP, SITUACOES=SITUACOES, ESCALONAMENTO=ESCALONAMENTO,
                             NOMES_REGRAS=regras.NOMES_REGRAS, autonomia=autonomia)


# ---------- sessão ----------

def token(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(32)
    return request.session["csrf"]


def aviso(request: Request, texto: str, erro=False):
    lista = request.session.get("flash", [])
    request.session["flash"] = (lista + [[texto[:300], bool(erro)]])[-3:]


def render(request: Request, nome: str, usuario=None, status=200, **ctx) -> Response:
    ctx.update(usuario=usuario, csrf=token(request), flashes=request.session.pop("flash", []),
               demo=config.MODO_DEMONSTRACAO, hoje=config.hoje(),
               fiscal=bool(usuario and usuario["perfil"] in FISCAIS),
               globais=permissoes(None, usuario) if usuario else set())
    return templates.TemplateResponse(request, nome, ctx, status_code=status)


def ir(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def logado(request: Request) -> dict:
    uid = request.session.get("uid")
    if uid:
        with transacao() as con:
            u = con.execute("select id,nome,email,perfil from usuarios where id=%s and ativo", (uid,)).fetchone()
        if u:
            return u
    raise NaoLogado()


async def conferir_csrf(request: Request):
    """Dependência comum: lê o formulário e exige o token em todo POST."""
    if request.method != "POST":
        return
    form = await request.form(max_files=10, max_fields=300, max_part_size=2 * 1024 * 1024)
    enviado = form.get("csrf") or request.headers.get("x-csrf")
    esperado = request.session.get("csrf")
    if not esperado or not isinstance(enviado, str) or not secrets.compare_digest(enviado.encode(), esperado.encode()):
        raise Negado("O formulário expirou ou veio de outro endereço. Volte, atualize a página e envie de novo.")
    request.state.form = form


def executar(request: Request, destino: str, funcao, sucesso: str | None = None) -> Response:
    """Grava numa transação e redireciona. ValueError vira mensagem na tela de destino."""
    try:
        with transacao() as con:
            r = funcao(con)
    except ValueError as e:
        aviso(request, str(e), erro=True)
        return ir(destino)
    except (psycopg.DataError, psycopg.IntegrityError):
        log.warning("valor recusado pelo banco", exc_info=True)
        aviso(request, "Confira os valores informados: algum deles não é aceito.", erro=True)
        return ir(destino)
    if sucesso:
        aviso(request, sucesso)
    return ir(r if isinstance(r, str) else destino)


# ---------- leitura de formulários ----------

def campo(f, nome: str) -> str:
    v = f.get(nome)
    return v.strip() if isinstance(v, str) else ""


def dec(texto: str, nome: str, obrigatorio=False) -> Decimal | None:
    t = (texto or "").replace("R$", "").replace("\xa0", "").replace(" ", "")
    if not t:
        if obrigatorio:
            raise ValueError(f"Preencha {nome}.")
        return None
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        if not re.fullmatch(r"-?\d+(\.\d+)?", t):
            raise InvalidOperation
        v = Decimal(t)
    except InvalidOperation:
        raise ValueError(f"{nome.capitalize()}: número inválido. Escreva como 1.234,56.") from None
    if abs(v) >= Decimal("1e12"):
        raise ValueError(f"{nome.capitalize()}: número grande demais.")
    return v


def data(texto: str, nome: str, obrigatorio=False) -> date | None:
    t = (texto or "").strip()
    if not t:
        if obrigatorio:
            raise ValueError(f"Preencha {nome}.")
        return None
    for formato in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            d = datetime.strptime(t, formato).date()
        except ValueError:
            continue
        if 1990 <= d.year <= 2100:
            return d
    raise ValueError(f"{nome.capitalize()}: data inválida.")


def inteiro(texto: str, nome: str, obrigatorio=True) -> int | None:
    t = (texto or "").strip()
    if not t and not obrigatorio:
        return None
    if not re.fullmatch(r"\d{1,9}", t):
        raise ValueError(f"Preencha {nome} com um número inteiro.")
    return int(t)


def competencia(texto: str) -> date:
    t = (texto or "").strip()
    if not t:
        return config.hoje().replace(day=1)
    m = re.fullmatch(r"(\d{4})-(\d{2})", t) or None
    if not m or not (1990 <= int(m[1]) <= 2100 and 1 <= int(m[2]) <= 12):
        raise ValueError("Mês inválido. Use o formato AAAA-MM.")
    return date(int(m[1]), int(m[2]), 1)


# ---------- leitura de contratos ----------

def ver(con, usuario, contrato_id) -> set:
    """Permissões no contrato; recusa quem não pode lê-lo."""
    p = permissoes(con, usuario, contrato_id)
    if "ver" not in p:
        raise Negado("Você não tem designação vigente neste contrato.")
    return p


DESIGNADO = ("exists(select 1 from designacoes dv where dv.contrato_id=c.id and dv.usuario_id=%(uid)s"
             " and dv.inicio<=%(hoje)s and (dv.fim is null or dv.fim>=%(hoje)s))")


def visiveis(usuario) -> str:
    """Trecho de SQL (tabela contratos com apelido c) que limita o que o usuário enxerga."""
    return DESIGNADO if usuario["perfil"] in FISCAIS else "true"


def args(usuario, **extra) -> dict:
    return {"uid": usuario["id"], "hoje": config.hoje(), **extra}


def contrato_basico(con, contrato_id):
    c = con.execute("select * from contratos where id=%s", (contrato_id,)).fetchone()
    if not c:
        raise LookupError("Contrato não encontrado")
    return c


def markup(texto: str) -> list:
    """Blocos da minuta para a pré-visualização. O escape fica por conta do template."""
    blocos, tabela, lista = [], [], []

    def partes(s):
        return [(t, i % 2 == 1) for i, t in enumerate(s.split("**")) if t]

    def fechar():
        if tabela:
            blocos.append(("tabela", tabela[:]))
            tabela.clear()
        if lista:
            blocos.append(("lista", lista[:]))
            lista.clear()

    for linha in texto.replace("\r", "").split("\n"):
        s = linha.strip()
        if s.startswith("|"):
            if lista:
                fechar()
            if not re.fullmatch(r"\|[\s:\-|]+\|?", s):
                tabela.append([partes(x.strip()) for x in s.strip("|").split("|")])
            continue
        if s.startswith("- "):
            if tabela:
                fechar()
            lista.append(partes(s[2:]))
            continue
        fechar()
        if s.startswith("## "):
            blocos.append(("h3", partes(s[3:])))
        elif s.startswith("# "):
            blocos.append(("h2", partes(s[2:])))
        elif s:
            blocos.append(("p", partes(s)))
    fechar()
    return blocos
