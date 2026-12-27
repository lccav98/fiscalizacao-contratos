"""Conexão com o PostgreSQL e trilha de auditoria encadeada por hash."""
import atexit
import hashlib
import json
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from . import config

_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(config.BANCO, min_size=1, max_size=10, kwargs={"row_factory": dict_row}, open=True)
        atexit.register(_pool.close)
    return _pool


@contextmanager
def transacao():
    """Uma transação por operação: ou grava o ato e a trilha, ou nada."""
    with pool().connection() as con:
        yield con


def preparar():
    with transacao() as con:
        con.execute("select pg_advisory_xact_lock(7001)")
        con.execute(Path(__file__).with_name("schema.sql").read_text())


def _simples(v):
    if isinstance(v, dict):
        return {str(k): _simples(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_simples(x) for x in v]
    if isinstance(v, (Decimal, float)):
        return str(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, bytes):
        return f"<{len(v)} bytes>"
    return v


def _hash(anterior, em, usuario_id, acao, entidade, entidade_id, contrato_id, antes, depois):
    corpo = json.dumps([anterior, em.astimezone(timezone.utc).isoformat(), usuario_id, acao, entidade,
                        entidade_id, contrato_id, antes, depois], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(corpo.encode()).hexdigest()


def auditar(con, usuario_id, acao, entidade, entidade_id=None, contrato_id=None, antes=None, depois=None):
    con.execute("select pg_advisory_xact_lock(7002)")
    ult = con.execute("select hash from trilha order by id desc limit 1").fetchone()
    anterior = ult["hash"] if ult else "0" * 64
    em = datetime.now(timezone.utc)
    entidade_id = None if entidade_id is None else str(entidade_id)
    antes, depois = _simples(antes), _simples(depois)
    h = _hash(anterior, em, usuario_id, acao, entidade, entidade_id, contrato_id, antes, depois)
    con.execute(
        "insert into trilha (em,usuario_id,acao,entidade,entidade_id,contrato_id,antes,depois,hash_anterior,hash)"
        " values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (em, usuario_id, acao, entidade, entidade_id, contrato_id,
         None if antes is None else Jsonb(antes), None if depois is None else Jsonb(depois), anterior, h))


def verificar_trilha(con) -> dict:
    """Recalcula a cadeia inteira. Devolve o primeiro registro adulterado, se houver."""
    anterior, total = "0" * 64, 0
    for r in con.execute("select * from trilha order by id"):
        h = _hash(anterior, r["em"], r["usuario_id"], r["acao"], r["entidade"], r["entidade_id"],
                  r["contrato_id"], r["antes"], r["depois"])
        if r["hash_anterior"] != anterior or r["hash"] != h:
            return {"integra": False, "registro": r["id"], "total": total}
        anterior, total = h, total + 1
    return {"integra": True, "registro": None, "total": total}
