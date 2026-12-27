"""Rotinas autônomas. `python -m app.jobs` fica no ar e roda todo dia; `python -m app.jobs agora` roda uma vez."""
import logging
import smtplib
import sys
import time
from datetime import timedelta
from email.message import EmailMessage

from . import checklists, compras, config, documentos, emails, motor, pncp, servicos
from .db import preparar, transacao

log = logging.getLogger("jobs")
logging.getLogger("fontTools").setLevel(logging.WARNING)
HORA = 5


def _ativos():
    with transacao() as con:
        return [r["id"] for r in con.execute("select id from contratos where status='ativo' order by id")]


def abrir_rotinas():
    with transacao() as con:
        for cid in _ativos():
            checklists.abrir(con, cid, config.hoje().replace(day=1))
    return "checklists do mês abertos"


def _conferir(fonte):
    if config.MODO_DEMONSTRACAO:        # contratos fictícios não devem ser consultados nas fontes reais
        return "demonstração: conferência simulada"
    ids, falhas, incompletos = _ativos(), [], 0
    for cid in ids:
        try:
            with transacao() as con:
                fonte.conferir(con, cid)
        except ValueError:      # falta dado no cadastro (UASG, CNPJ do órgão, assinatura): segue "não conferido"
            incompletos += 1
        except Exception as e:  # um contrato com erro não impede os demais; a falha fica registrada
            falhas.append(f"{cid}: {type(e).__name__}")
    if falhas:
        raise RuntimeError(f"{len(falhas)} de {len(ids)} contratos sem conferência ({falhas[0]})")
    return f"{len(ids) - incompletos} contratos conferidos" + (
        f"; {incompletos} sem os dados necessários no cadastro" if incompletos else "")


def conferir_compras():
    return _conferir(compras)


def conferir_pncp():
    return _conferir(pncp)


def ler_emails():
    """Avisos da SECAAE. Chegam durante o dia, por isso este job roda a cada hora."""
    if config.MODO_DEMONSTRACAO:
        return "demonstração: leitura simulada"
    if not emails.configurado():
        return "e-mail da SECAAE não configurado"
    n, afetados = emails.coletar(transacao)
    with transacao() as con:
        afetados |= emails.religar(con)
        ultimo = con.execute("select max(enviado_em) as em from emails_secaae where sinais>0").fetchone()["em"]
    for cid in sorted(afetados):
        with transacao() as con:
            motor.recalcular(con, cid)
    if ultimo is None or (config.agora() - ultimo).days > emails.SILENCIO_MAX:
        raise RuntimeError("nenhum aviso da SECAAE nos últimos dias; confira o remetente e a caixa de correio")
    return f"{n} avisos novos; {len(afetados)} contratos afetados"


def recalcular():
    ids = _ativos()
    for cid in ids:
        with transacao() as con:
            motor.recalcular(con, cid)
    with transacao() as con:
        motor.cobrar(con)
    return f"{len(ids)} contratos avaliados"


def relatorios_mensais():
    """No início do mês, redige a minuta do relatório mensal da competência anterior."""
    comp, n = (config.hoje().replace(day=1) - timedelta(days=1)).replace(day=1), 0
    for cid in _ativos():
        with transacao() as con:
            if con.execute("select 1 from minutas where contrato_id=%s and tipo='relatorio_mensal' and competencia=%s",
                           (cid, comp)).fetchone():
                continue
            k = con.execute("select concluido_em from checklists where contrato_id=%s and competencia=%s", (cid, comp)).fetchone()
            if k and k["concluido_em"]:     # sem rotina concluída não há o que relatar; o alerta de rotina cobra
                titulo, texto = documentos.gerar_minuta(con, cid, "relatorio_mensal", competencia=comp)
                servicos.criar_minuta(con, None, cid, "relatorio_mensal", titulo, texto, competencia=comp)
                n += 1
    return f"{n} minutas redigidas"


def relatorio_semanal(forcar=False):
    hoje = config.hoje()
    if not _ativos():
        return "sem contratos ativos; nada a relatar"
    with transacao() as con:
        alvo = hoje - timedelta(days=(hoje.weekday() - config.parametros(con)["relatorio_dia_semana"]) % 7)
        ref = hoje if forcar else alvo
        if not forcar and nome not in TODA_HORA and con.execute("select 1 from relatorios where tipo='semanal' and referencia=%s", (ref,)).fetchone():
            return "já gerado"
        pdf = documentos.relatorio_semanal_pdf(con, hoje)
        con.execute("insert into relatorios (tipo,referencia,pdf) values ('semanal',%s,%s)"
                    " on conflict (tipo,referencia) do update set pdf=excluded.pdf,criado_em=now()", (ref, pdf))
    if config.SMTP["host"]:
        with transacao() as con:
            para = [r["email"] for r in con.execute("select email from usuarios where ativo and perfil in ('chefia','gestor','secao_contratos')")]
        _enviar(para, f"Relatório semanal da carteira de contratos — {ref:%d/%m/%Y}", "Segue o relatório semanal da carteira.",
                (f"relatorio-semanal-{ref}.pdf", pdf))
    return "gerado"


def _enviar(para, assunto, corpo, anexo=None):
    m = EmailMessage()
    m["From"], m["Subject"] = config.SMTP["remetente"], assunto.replace("\n", " ")
    m["Bcc" if len(para) > 1 else "To"] = ", ".join(para)
    m.set_content(corpo)
    if anexo:
        m.add_attachment(anexo[1], maintype="application", subtype="pdf", filename=anexo[0])
    with smtplib.SMTP(config.SMTP["host"], int(config.SMTP["porta"] or 587), timeout=30) as s:
        s.starttls()
        if config.SMTP["usuario"]:
            s.login(config.SMTP["usuario"], config.SMTP["senha"])
        s.send_message(m)


def enviar_avisos():
    """Um e-mail por pessoa, com todos os avisos pendentes. Sem SMTP, os avisos ficam na tela do usuário."""
    if not config.SMTP["host"]:
        return "SMTP não configurado; avisos disponíveis na tela"
    with transacao() as con:
        pend = con.execute("select n.*,u.email from notificacoes n join usuarios u on u.id=n.usuario_id and u.ativo"
                           " where n.enviado_em is null order by n.usuario_id,n.id").fetchall()
    por = {}
    for n in pend:
        por.setdefault(n["email"], []).append(n)
    for email, ns in por.items():
        erro = None
        try:
            _enviar([email], f"Fiscalização de contratos: {len(ns)} aviso(s)", "\n\n----\n\n".join(f"{n['assunto']}\n\n{n['corpo']}" for n in ns))
        except Exception as e:
            erro = f"{type(e).__name__}: {e}"[:300]
        with transacao() as con:
            con.execute("update notificacoes set enviado_em=case when %s::text is null then now() end, erro=%s where id=any(%s)",
                        (erro, erro, [n["id"] for n in ns]))
    return f"{len(por)} destinatários"


JOBS = (("abrir_rotinas", abrir_rotinas), ("conferir_compras", conferir_compras),
        ("conferir_pncp", conferir_pncp), ("ler_emails", ler_emails), ("recalcular", recalcular),
        ("relatorios_mensais", relatorios_mensais), ("relatorio_semanal", relatorio_semanal), ("enviar_avisos", enviar_avisos))
TODA_HORA = {"ler_emails"}


def rodar(forcar=False):
    """Executa os jobs do dia que ainda não terminaram bem. Uma falha não derruba os seguintes."""
    dia = config.hoje()
    for nome, f in JOBS:
        with transacao() as con:
            if not forcar and con.execute("select 1 from execucoes where job=%s and dia=%s and ok", (nome, dia)).fetchone():
                continue
            eid = con.execute("insert into execucoes (job,dia) values (%s,%s) returning id", (nome, dia)).fetchone()["id"]
        try:
            ok, detalhe = True, f()
        except Exception as e:
            log.exception("job %s falhou", nome)
            ok, detalhe = False, f"{type(e).__name__}: {e}"[:500]
        with transacao() as con:
            con.execute("update execucoes set fim=now(),ok=%s,detalhe=%s where id=%s", (ok, detalhe, eid))
        log.info("%s: %s", nome, detalhe)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    preparar()
    if "agora" in sys.argv:
        rodar(forcar=True)
    else:
        while True:
            if config.agora().hour >= HORA:
                rodar()
            time.sleep(3600)
