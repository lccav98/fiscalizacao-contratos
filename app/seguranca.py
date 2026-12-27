"""Senhas, login e matriz de permissões (segregação de funções, art. 5º)."""
import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone

from . import config
from .db import auditar

PERFIS = {
    "gestor": "Gestor do contrato", "fiscal_tecnico": "Fiscal técnico",
    "fiscal_administrativo": "Fiscal administrativo", "fiscal_setorial": "Fiscal setorial",
    "secao_contratos": "Seção de Contratos", "chefia": "Chefia / ordenador",
    "consulta": "Consulta (controle interno)", "admin": "Administrador",
}
FISCAIS = {"fiscal_tecnico", "fiscal_administrativo", "fiscal_setorial"}

# Ações por papel designado no contrato.
POR_PAPEL = {
    "gestor": {"cadastro", "decidir_vigencia", "ocorrencia", "minuta", "alerta", "documento"},
    "fiscal_tecnico": {"ocorrencia", "checklist", "imr", "minuta", "alerta", "documento"},
    "fiscal_setorial": {"ocorrencia", "checklist", "imr", "minuta", "alerta", "documento"},
    "fiscal_administrativo": {"ocorrencia", "checklist", "minuta", "alerta", "documento", "garantia_certidao"},
}
# Ações por perfil, em qualquer contrato.
POR_PERFIL = {
    "secao_contratos": {"cadastro", "designar", "importar", "alerta", "documento", "garantia_certidao", "indicador"},
    "chefia": {"decidir_vigencia", "alerta"},
    "admin": {"usuarios", "parametros"},
}


class Negado(Exception):
    pass


def hash_senha(senha: str) -> str:
    sal = os.urandom(16)
    return sal.hex() + "$" + hashlib.scrypt(senha.encode(), salt=sal, n=2**14, r=8, p=1).hex()


def confere(senha: str, guardado: str) -> bool:
    sal, h = guardado.split("$")
    return hmac.compare_digest(hashlib.scrypt(senha.encode(), salt=bytes.fromhex(sal), n=2**14, r=8, p=1).hex(), h)


_FALSO = hash_senha("inexistente")


def autenticar(con, email: str, senha: str) -> dict | None:
    """Devolve o usuário ou None. Cinco erros bloqueiam o acesso por 15 minutos."""
    u = con.execute("select * from usuarios where email=%s for update", (email.strip().lower(),)).fetchone()
    agora = datetime.now(timezone.utc)
    ok = confere(senha, u["senha_hash"] if u else _FALSO)
    if not u or not u["ativo"] or (u["bloqueado_ate"] and u["bloqueado_ate"] > agora):
        return None
    if not ok:
        falhas = u["falhas_login"] + 1
        ate = agora + timedelta(minutes=15) if falhas >= 5 else None
        con.execute("update usuarios set falhas_login=%s,bloqueado_ate=%s where id=%s", (0 if ate else falhas, ate, u["id"]))
        auditar(con, u["id"], "login_recusado", "usuario", u["id"])
        return None
    con.execute("update usuarios set falhas_login=0,bloqueado_ate=null where id=%s", (u["id"],))
    auditar(con, u["id"], "login", "usuario", u["id"])
    return u


def papeis(con, usuario, contrato_id) -> set:
    hoje = config.hoje()
    return {r["papel"] for r in con.execute(
        "select papel from designacoes where contrato_id=%s and usuario_id=%s and inicio<=%s and (fim is null or fim>=%s)",
        (contrato_id, usuario["id"], hoje, hoje))}


def permissoes(con, usuario, contrato_id=None) -> set:
    """Conjunto de ações permitidas; inclui 'ver' quando o contrato pode ser lido."""
    acoes = set(POR_PERFIL.get(usuario["perfil"], ()))
    if contrato_id is None:
        return acoes
    ps = papeis(con, usuario, contrato_id)
    if usuario["perfil"] not in ("consulta", "admin"):
        for papel in ps:
            acoes |= POR_PAPEL[papel]
    if usuario["perfil"] not in FISCAIS or ps:
        acoes.add("ver")
    return acoes


def exigir(con, usuario, acao, contrato_id=None):
    if acao not in permissoes(con, usuario, contrato_id):
        raise Negado("Seu perfil não permite esta ação neste contrato.")
