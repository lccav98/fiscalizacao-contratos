"""Sincroniza achados das regras com os alertas, cobra e escala. Nada fecha sozinho."""
from datetime import timedelta

from . import config
from .db import auditar
from .regras import NOMES_REGRAS, avaliar

# Quem responde quando o papel não está designado no contrato.
SUBSTITUTOS = {
    "fiscal_tecnico": ("fiscal_tecnico", "fiscal_setorial", "gestor"),
    "fiscal_administrativo": ("fiscal_administrativo", "fiscal_tecnico", "gestor"),
    "gestor": ("gestor",),
}


def carregar(con, contrato_id: int, travar=False) -> dict:
    c = con.execute("select * from contratos where id=%s" + (" for update" if travar else ""),
                    (contrato_id,)).fetchone()
    if not c:
        raise LookupError("Contrato não encontrado")
    c["garantias"] = con.execute("select * from garantias where contrato_id=%s", (contrato_id,)).fetchall()
    c["certidoes"] = con.execute("select * from certidoes where contrato_id=%s order by tipo", (contrato_id,)).fetchall()
    c["ocorrencias"] = con.execute(
        "select id,protocolo,tipo,gravidade,status,prazo_correcao,"
        " (ultima_movimentacao at time zone %s)::date as ultima_movimentacao"
        " from ocorrencias where contrato_id=%s", (str(config.FUSO), contrato_id)).fetchall()
    c["checklists"] = con.execute(
        "select k.id,k.competencia,k.concluido_em,count(i.id) as total,count(i.resposta) as respondidos"
        " from checklists k left join checklist_itens i on i.checklist_id=k.id"
        " where k.contrato_id=%s group by k.id", (contrato_id,)).fetchall()
    c["sinais"] = con.execute("select * from sinais_secaae where contrato_id=%s and ativo and visto_em>=%s"
                              " order by visto_em desc,id", (contrato_id, config.hoje() - timedelta(
                                  days=config.parametros(con)["secaae_validade_dias"]))).fetchall()
    return c


def usuarios_do_papel(con, contrato_id, papel) -> list[int]:
    for tentativa in SUBSTITUTOS.get(papel, ()):
        ids = [r["usuario_id"] for r in con.execute(
            "select d.usuario_id from designacoes d join usuarios u on u.id=d.usuario_id and u.ativo"
            " where d.contrato_id=%s and d.papel=%s and d.inicio<=%s and (d.fim is null or d.fim>=%s) order by d.id",
            (contrato_id, tentativa, config.hoje(), config.hoje()))]
        if ids:
            return ids
    perfis = [papel] if papel in ("secao_contratos", "chefia") else []
    for perfil in perfis + ["secao_contratos", "chefia"]:
        ids = [r["id"] for r in con.execute("select id from usuarios where perfil=%s and ativo order by id", (perfil,))]
        if ids:
            return ids
    return []


def _avisar(con, alerta, ids, motivo):
    c = con.execute("select numero,ano from contratos where id=%s", (alerta["contrato_id"],)).fetchone()
    assunto = f"[{motivo}] Contrato {c['numero']}/{c['ano']}: {alerta['titulo']}"
    corpo = (f"{alerta['evidencia']}\n\nO que fazer: {alerta['acao']}\nResponder até "
             f"{alerta['prazo']:%d/%m/%Y}.\nFonte do dado: {alerta['fonte']}.")
    for uid in ids:
        con.execute("insert into alerta_destinatarios values (%s,%s) on conflict do nothing", (alerta["id"], uid))
        con.execute("insert into notificacoes (usuario_id,alerta_id,assunto,corpo) values (%s,%s,%s,%s)",
                    (uid, alerta["id"], assunto, corpo))


def recalcular(con, contrato_id: int, hoje=None, ato: tuple[int, str] | None = None):
    """Avalia as regras de um contrato e atualiza seus alertas.

    ato = (usuario_id, descrição): quando um ato registrado por alguém faz a condição cessar, o próprio
    registro vale como providência e o alerta é encerrado em nome de quem agiu. Sem ato (passagem do tempo,
    dado do PNCP), o alerta fica aberto à espera do registro do que foi feito.
    """
    hoje, p = hoje or config.hoje(), config.parametros(con)
    c = carregar(con, contrato_id, travar=True)
    achados = {a.chave: a for a in avaliar(c, hoje, p)}
    atuais = {a["chave"]: a for a in con.execute("select * from alertas where contrato_id=%s", (contrato_id,))}

    for chave, a in achados.items():
        prazo = hoje + timedelta(days=p["prazo_critico_dias"] if a.severidade == "critico" else p["prazo_atencao_dias"])
        ids = list(dict.fromkeys(u for papel in a.papeis for u in usuarios_do_papel(con, contrato_id, papel)))
        resp = ids[0] if ids else None
        velho = atuais.get(chave)
        dados = (a.regra, a.nivel, a.severidade, a.titulo, a.evidencia, a.fonte, a.acao, resp)
        if velho is None:
            novo = con.execute(
                "insert into alertas (regra,nivel,severidade,titulo,evidencia,fonte,acao,responsavel_id,"
                "contrato_id,chave,prazo,ultimo_aviso) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning *",
                (*dados, contrato_id, chave, prazo, hoje)).fetchone()
            _avisar(con, novo, ids, "Novo alerta")
            auditar(con, None, "alerta_aberto", "alerta", novo["id"], contrato_id,
                    depois={"regra": a.regra, "titulo": a.titulo, "evidencia": a.evidencia})
            continue
        piorou = a.nivel > velho["nivel"]
        reabrir = velho["status"] == "resolvido" and (
            piorou or velho["condicao_cessou_em"] is not None
            or (velho["reverificar_em"] is not None and hoje >= velho["reverificar_em"]))
        if velho["status"] == "resolvido" and not reabrir:
            continue
        if reabrir or piorou:
            novo = con.execute(
                "update alertas set regra=%s,nivel=%s,severidade=%s,titulo=%s,evidencia=%s,fonte=%s,acao=%s,"
                "responsavel_id=%s,prazo=%s,status='aberto',escalonamento=0,ultimo_aviso=%s,condicao_cessou_em=null,"
                "resolvido_em=null,resolvido_por=null,providencia=null,reverificar_em=null,ciclo=ciclo+%s,"
                "aberto_em=case when %s then now() else aberto_em end where id=%s returning *",
                (*dados, prazo, hoje, 1 if reabrir else 0, reabrir, velho["id"])).fetchone()
            _avisar(con, novo, ids, "Alerta reaberto" if reabrir else "Alerta agravado")
            auditar(con, None, "alerta_reaberto" if reabrir else "alerta_agravado", "alerta", velho["id"], contrato_id,
                    antes={"titulo": velho["titulo"], "providencia": velho["providencia"]},
                    depois={"titulo": a.titulo, "evidencia": a.evidencia})
        else:
            con.execute("update alertas set regra=%s,nivel=%s,severidade=%s,titulo=%s,evidencia=%s,fonte=%s,acao=%s,"
                        "responsavel_id=%s,condicao_cessou_em=null where id=%s", (*dados, velho["id"]))
            ja = {r["usuario_id"] for r in con.execute(
                "select usuario_id from alerta_destinatarios where alerta_id=%s", (velho["id"],))}
            novos = [uid for uid in ids if uid not in ja]      # ex.: gestor recém-designado
            if novos:
                _avisar(con, {**velho, "titulo": a.titulo, "evidencia": a.evidencia, "acao": a.acao}, novos, "Alerta sob sua responsabilidade")

    for chave, velho in atuais.items():
        if chave not in achados and velho["condicao_cessou_em"] is None:
            con.execute("update alertas set condicao_cessou_em=%s where id=%s", (hoje, velho["id"]))
            if velho["status"] == "aberto" and ato:
                con.execute("update alertas set status='resolvido',resolvido_em=now(),resolvido_por=%s,providencia=%s"
                            " where id=%s", (*ato, velho["id"]))
                auditar(con, ato[0], "alerta_resolvido", "alerta", velho["id"], contrato_id,
                        antes={"titulo": velho["titulo"], "evidencia": velho["evidencia"]},
                        depois={"providencia": ato[1], "origem": "ato que fez a condição cessar"})
            elif velho["status"] == "aberto":
                auditar(con, None, "condicao_cessou", "alerta", velho["id"], contrato_id,
                        depois={"titulo": velho["titulo"]})


def cobrar(con, hoje=None):
    """Prazo vencido sem providência: repete ao responsável e sobe ao gestor; depois, à chefia."""
    hoje, p = hoje or config.hoje(), config.parametros(con)
    for a in con.execute("select a.* from alertas a join contratos c on c.id=a.contrato_id and c.status='ativo'"
                         " where a.status='aberto' and a.condicao_cessou_em is null and a.prazo<%s"
                         " order by a.id for update of a", (hoje,)).fetchall():
        atraso = (hoje - a["prazo"]).days
        nivel = 2 if atraso > p["escalona_chefia_dias"] else 1
        if nivel <= a["escalonamento"] and (hoje - a["ultimo_aviso"]).days < p["escalona_chefia_dias"]:
            continue
        nivel = max(nivel, a["escalonamento"])
        ids = [a["responsavel_id"]] if a["responsavel_id"] else []
        ids += usuarios_do_papel(con, a["contrato_id"], "gestor")
        if nivel == 2:
            ids += usuarios_do_papel(con, a["contrato_id"], "chefia")
        _avisar(con, a, list(dict.fromkeys(ids)), "Escalado à chefia" if nivel == 2 else "Prazo vencido")
        con.execute("update alertas set escalonamento=%s,ultimo_aviso=%s where id=%s", (nivel, hoje, a["id"]))
        if nivel > a["escalonamento"]:
            auditar(con, None, "alerta_escalado", "alerta", a["id"], a["contrato_id"],
                    depois={"nivel": "chefia" if nivel == 2 else "gestor", "dias_de_atraso": atraso})


def situacao(alertas_abertos: list[dict]) -> str:
    """Cor do contrato no painel. Condição cessada não pinta o contrato."""
    ativos = [a for a in alertas_abertos if a["condicao_cessou_em"] is None]
    if any(a["severidade"] == "critico" for a in ativos):
        return "vermelho"
    return "amarelo" if ativos else "verde"


__all__ = ["carregar", "recalcular", "cobrar", "situacao", "usuarios_do_papel", "NOMES_REGRAS"]
