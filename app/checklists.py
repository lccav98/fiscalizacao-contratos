"""Checklist mensal da fiscalização: abre o do mês com os itens do tipo do contrato."""
import json
from datetime import date
from pathlib import Path

from .db import auditar

ITENS = json.loads(Path(__file__).with_name("dados").joinpath("checklists.json").read_text(encoding="utf-8"))


def abrir(con, contrato_id: int, competencia: date) -> int:
    """Cria o checklist do mês (dia 1) com os itens do tipo do contrato.

    Idempotente: chamar de novo para o mesmo mês devolve o checklist existente, sem duplicar itens.
    """
    comp = competencia.replace(day=1)
    c = con.execute("select tipo from contratos where id=%s", (contrato_id,)).fetchone()
    if c is None:
        raise LookupError("Contrato não encontrado")
    criado = con.execute(
        "insert into checklists (contrato_id,competencia) values (%s,%s)"
        " on conflict (contrato_id,competencia) do nothing returning id",
        (contrato_id, comp)).fetchone()
    if criado is None:
        return con.execute("select id from checklists where contrato_id=%s and competencia=%s",
                           (contrato_id, comp)).fetchone()["id"]
    kid = criado["id"]
    itens = ITENS[c["tipo"]]
    for ordem, item in enumerate(itens, 1):
        con.execute(
            "insert into checklist_itens (checklist_id,ordem,codigo,verificar,onde,fotografar,registrar)"
            " values (%s,%s,%s,%s,%s,%s,%s)",
            (kid, ordem, item["codigo"], item["verificar"], item["onde"], item["fotografar"], item["registrar"]))
    auditar(con, None, "checklist_aberto", "checklist", kid, contrato_id, depois={"competencia": comp, "itens": len(itens)})
    return kid
