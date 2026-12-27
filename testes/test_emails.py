"""Avisos da SECAAE. Mensagens fictícias no formato dos avisos; um servidor IMAP local responde ao imaplib de verdade."""
import os

os.environ["DATABASE_URL"] = os.environ.get("BANCO_TESTE_EMAILS", "postgresql://fiscal:fiscal@localhost/fiscal_emails")

import imaplib
import re
import socketserver
import threading
from datetime import date, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime

import pytest

from app import config, db, emails, jobs, motor

HOJE = date(2026, 12, 27)
DE, CNPJ = "avisos@exemplo.invalid", "11222333000181"

CONTINUIDADE = ("[SECAAE Continuidade] 2 contrato(s) em risco — 1 grave(s)", """Fulano, contratos que podem ter a continuidade comprometida (25/12/2026):

Contrato 42/2026 — ALFA FICTICIA (FILIAL) — SERVIÇOS LTDA
  🔴 📅 Vigência: Vigência termina em 13/02/2027 (51 dias). Serviço continuado: sem nova contratação.
  🔴 🚫 Sanção: Sanção no CEIS (Órgão Fictício), de 01/01/2026 a 01/01/2028, processo 1/2026.

Contrato 7/2025 — BRAVO FICTICIA LTDA
  🟠 📉 Saldo de empenho: saldo de empenho real de R$ 10,00 cobre 1 mês(es) da média de liquidação de R$ 9,00.
  ✅ Nenhum sinal de atenção.

Detalhes na aba Continuidade do assistente.
""")


def semanal(itens, altos, medios=0, baixos=0):
    return ("[SECAAE Fornecedores] Resumo semanal — 28/12/2026 — %d alerta(s) alto(s)" % altos,
            f"Resumo — 28/12/2026.\nContratos acompanhados: 9. Sinais: {altos} alto(s), {medios} médio(s), {baixos} baixo(s).\n\n"
            f"Contrato 42/2026 — ALFA FICTICIA LTDA (CNPJ 11.222.333/0001-81)\n" + "".join(f"  {i}\n" for i in itens)
            + "  ℹ️ Validade das certidões ainda não informada.\n\nFontes: PNCP.\n")


def quando(dias=0, hora=7):
    return datetime(2026, 12, 27, hora, 31, tzinfo=config.FUSO) - timedelta(days=dias)


@pytest.fixture
def con(monkeypatch):
    monkeypatch.setattr(config, "hoje", lambda: HOJE)
    monkeypatch.setattr(config, "agora", lambda: quando(hora=12))
    monkeypatch.setattr(config, "MODO_DEMONSTRACAO", False)
    with db.transacao() as c:
        c.execute("drop schema public cascade; create schema public")
    db.preparar()
    with db.transacao() as c:
        yield c


def contrato(con, numero="00042", ano=2026, cnpj=CNPJ, nome="Alfa Fictícia Serviços Ltda", fim=date(2027, 11, 30)):
    return con.execute(
        "insert into contratos (numero,ano,tipo,objeto,contratada_nome,contratada_cnpj,valor_global,vigencia_inicio,"
        "vigencia_fim) values (%s,%s,'continuado','Objeto fictício',%s,%s,1000,'2026-01-01',%s) returning id",
        (numero, ano, nome, cnpj, fim)).fetchone()["id"]


def alertas(con, cid):
    motor.recalcular(con, cid)
    return {a["chave"]: a for a in con.execute("select * from alertas where contrato_id=%s and regra='secaae'", (cid,))}


# ---------- interpretação ----------

def test_continuidade():
    b = emails.interpretar(*CONTINUIDADE)
    assert [(s.numero, s.ano, s.tipo, s.gravidade) for s in b.sinais] == [
        ("42", 2026, "vigencia", "alto"), ("42", 2026, "sancao", "alto"), ("7", 2025, "saldo", "medio")]
    assert b.sinais[0].data == date(2027, 2, 13) and b.sinais[0].empresa == "ALFA FICTICIA (FILIAL) — SERVIÇOS LTDA"
    assert b.sinais[1].texto.startswith("Sanção no CEIS") and not b.problemas and not b.completo


@pytest.mark.parametrize("texto,tipo", [
    ("Contrato assinado em 12/12/2025 não foi localizado no PNCP.", "pncp"),
    ("Vigência terminou em 01/12/2026 (há 26 dias).", "vigencia"),
    ("Vigência acumulada de 58 meses; limite de 60 meses.", "limite_prorrogacao"),
    ("Vigência diferente entre as fontes: Contratos.gov.br 01/01/2027; Gestão dos Contratos 02/01/2027.", "divergencia_fontes"),
    ("Garantia contratual vencida em 01/10/2026, com o contrato vigente até 01/01/2027.", "garantia"),
    ("CNPJ divergente entre as fontes.", "cnpj"), ("Razão social divergente.", "razao_social"),
    ("Sem saldo de empenho (pode estar encerrado).", "saldo"), ("Nenhuma fatura registrada desde 01/06/2026.", "sem_fatura"),
    ("Glosas ou multas em 3 faturas.", "glosas"), ("Pagamentos dos últimos 12 meses 40% abaixo do contratado.", "pagamentos"),
    ("Situação nunca vista.", "outro")])
def test_tipos(texto, tipo):
    assert emails.interpretar(*semanal(["🟠 " + texto], 0, 1)).sinais[0].tipo == tipo


def test_nomes_de_pessoas_sao_descartados():
    corpo = ("Ainda não atendidas:\n• Contrato 42/2026: alterar a vigência atual para 28/10/2027 — Beltrano Souza, 29/11/2026\n"
             "• Contrato 3/2021: marcar como ENCERRADO — Beltrano Souza, 27/11/2026\n"
             "• Contrato 3/2021: marcar como ENCERRADO — Beltrano Souza, 27/11/2026\n"
             '• Contrato 3/2021: registrar comentário: "falar com Beltrano — urgente" — Beltrano Souza, 27/11/2026\n')
    b = emails.interpretar("[SECAAE Contratos] 4 alteração(ões) pendente(s) na planilha", corpo)
    g = emails.interpretar(*semanal(["🟡 Gestor diferente: Beltrano; Sicrano."], 0, 0, 1))
    assert len(b.sinais) == 3 and not b.problemas and not g.problemas
    assert not re.search("Beltrano|Sicrano", repr(b) + repr(g))


def test_empenhos():
    corpo = ("- 2026NE000123 · contrato 42/2026 · ALFA FICTICIA LTDA · saldo R$ 1.234,56 · RPNP bloqueado; sem liquidação há mais de 90 dias\n"
             "- 2026NE000124 · contrato NÃO IDENTIFICADO · BRAVO LTDA · saldo R$ 1,00 · RPNP bloqueado\n")
    b = emails.interpretar("[SECAAE] 2 empenho(s) em risco sob sua responsabilidade", corpo)
    assert [(s.numero, s.ref) for s in b.sinais] == [("42", "2026NE000123"), (None, "2026NE000124")] and not b.problemas


def test_leitura_incompleta_e_denunciada():
    assunto, corpo = CONTINUIDADE
    assert emails.interpretar(assunto.replace("2 contrato", "3 contrato"), corpo).problemas
    b = emails.interpretar(assunto, corpo.replace("Contrato 7/2025 — BRAVO", "Contrato 7-2025 BRAVO"))
    assert b.problemas and not any(s.tipo == "saldo" for s in b.sinais)     # não atribui ao contrato anterior


def test_assuntos():
    for fora in ("💰 Crédito recebido", "[SECAAE] Prazo do SIAFI", "Alerta de segurança", "Re: [SECAAE Contratos] 1"):
        assert emails.familia(fora) is None
    assert emails.familia(CONTINUIDADE[0]) == "continuidade"


# ---------- cruzamento e alertas ----------

def test_localizar_nao_adivinha():
    a = dict(id=1, numero="00042", ano=2026, contratada_cnpj=CNPJ, contratada_nome="Alfa Fictícia Ltda")
    b = dict(a, id=2, contratada_cnpj="99888777000100", contratada_nome="Zulu Ltda")
    assert emails.localizar([a], "42", 2026) == (1, None)
    assert emails.localizar([a, b], "42", 2026)[0] is None
    assert emails.localizar([a, b], "42", 2026, CNPJ) == (1, None)
    assert emails.localizar([a, b], "42", 2026, empresa="ZULU LTDA") == (2, None)
    assert emails.localizar([a], "42", 2026, "99888777000100")[0] is None
    assert emails.localizar([a], "42", 2026, empresa="ZULU LTDA")[0] is None
    assert emails.localizar([a], "42", 2025)[0] is None and emails.localizar([a], None, None)[0] is None


def test_alertas_e_cadastro_intocado(con):
    cid = contrato(con)
    antes = con.execute("select * from contratos where id=%s", (cid,)).fetchone()
    assert emails.processar(con, "<1>", *CONTINUIDADE, quando()) == {cid}
    assert emails.processar(con, "<1>", *CONTINUIDADE, quando()) == set()
    a = alertas(con, cid)
    assert sorted((x["severidade"], x["titulo"]) for x in a.values()) == [
        ("atencao", "SECAAE informa outro fim de vigência"), ("critico", "Contratada com sanção registrada")]
    assert con.execute("select * from contratos where id=%s", (cid,)).fetchone() == antes
    assert con.execute("select motivo from sinais_secaae where contrato_id is null").fetchone()["motivo"] == "contrato não cadastrado"
    novo = contrato(con, "7", 2025, "99888777000100", "Bravo Fictícia Ltda")
    assert emails.religar(con) == {novo} and "secaae:saldo:" in alertas(con, novo)


def test_nao_repete_o_que_as_regras_ja_cobrem(con):
    cid = contrato(con, fim=date(2027, 2, 13))
    con.execute("update contratos set garantia_exigida=true,pncp_situacao='localizado',valor_mensal=100,saldo_empenho=50 where id=%s", (cid,))
    emails.processar(con, "<1>", *semanal(["🔴 Vigência termina em 13/02/2027 (48 dias).", "🔴 Garantia contratual vencida em 01/10/2026.",
                                           "🔴 Contrato não localizado no PNCP.", "🔴 Sem saldo de empenho.", "🟡 Razão social divergente."], 4, 0, 1), quando())
    assert not alertas(con, cid)


def test_resumo_novo_encerra_sinal_sem_fechar_alerta(con):
    cid = contrato(con)
    fatura, glosa = "🟠 Nenhuma fatura registrada desde 01/06/2026.", "🟠 Glosas ou multas em 3 faturas."
    emails.processar(con, "<1>", *semanal([fatura, glosa], 0, 2), quando(7))
    assert len(alertas(con, cid)) == 2
    emails.processar(con, "<ruim>", *semanal([fatura], 0, 5), quando(1))      # totais não batem: nada é encerrado
    assert all(x["condicao_cessou_em"] is None for x in alertas(con, cid).values())
    assert emails.processar(con, "<2>", *semanal([fatura], 0, 1), quando()) == {cid}
    a = alertas(con, cid)
    assert a["secaae:glosas:"]["condicao_cessou_em"] and a["secaae:glosas:"]["status"] == "aberto"
    assert a["secaae:sem_fatura:"]["condicao_cessou_em"] is None
    emails.processar(con, "<velho>", *semanal([glosa], 0, 1), quando(14))      # atrasado: não ressuscita nem apaga
    assert alertas(con, cid)["secaae:sem_fatura:"]["condicao_cessou_em"] is None


def test_aviso_antigo_deixa_de_valer(con, monkeypatch):
    cid = contrato(con)
    emails.processar(con, "<1>", *CONTINUIDADE, quando())
    assert alertas(con, cid)
    monkeypatch.setattr(config, "hoje", lambda: HOJE + timedelta(days=31))
    assert all(x["condicao_cessou_em"] for x in alertas(con, cid).values())


# ---------- caixa de correio ----------

def mensagem(assunto, corpo, em, mid, de=DE, dmarc="pass"):
    m = EmailMessage()
    m["Authentication-Results"] = f"mx.exemplo.invalid; dkim=pass header.i=@exemplo.invalid; dmarc={dmarc} (p=NONE) header.from=exemplo.invalid"
    m["From"], m["To"], m["Subject"], m["Date"], m["Message-ID"] = de, "eu@exemplo.invalid", assunto, format_datetime(em), mid
    m.set_content(corpo)
    return m.as_bytes(policy=policy.SMTP)


@pytest.fixture
def caixa(monkeypatch):
    """Servidor IMAP mínimo; registra os comandos recebidos."""
    est = {"msgs": [], "cmds": [], "senha": "abcdefgh"}

    class Servidor(socketserver.StreamRequestHandler):
        def handle(self):
            env = lambda s: self.wfile.write(s if isinstance(s, bytes) else s.encode() + b"\r\n")
            env("* OK pronto")
            for linha in self.rfile:
                tag, cmd = linha.decode().strip().split(" ", 1)
                est["cmds"].append(cmd)
                u = cmd.upper()
                if u.startswith("CAPABILITY"):
                    env("* CAPABILITY IMAP4REV1")
                elif u.startswith("LOGIN") and est["senha"] not in cmd:
                    env(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials")
                    continue
                elif u.startswith("LIST"):
                    env('* LIST (\\HasNoChildren) "/" "INBOX"')
                    env('* LIST (\\All \\HasNoChildren) "/" "[Gmail]/Todos os e-mails"')
                elif u.startswith("EXAMINE"):
                    env(f"* {len(est['msgs'])} EXISTS")
                elif u.startswith("UID SEARCH"):
                    env("* SEARCH " + " ".join(str(i + 1) for i in range(len(est["msgs"]))))
                elif u.startswith("UID FETCH"):
                    i = int(cmd.split()[2])
                    b = est["msgs"][i - 1]
                    if "[HEADER]" in u:
                        b = b.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
                    env(f"* {i} FETCH (UID {i} BODY[]<0> {{{len(b)}}}")
                    env(b + b")\r\n")
                elif u.startswith("LOGOUT"):
                    env("* BYE")
                    env(f"{tag} OK")
                    return
                env(f"{tag} OK feito")

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Servidor)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda host, ssl_context, timeout: imaplib.IMAP4("127.0.0.1", srv.server_address[1], timeout))
    monkeypatch.setattr(config, "SECAAE", {"host": "x", "pasta": "", "usuario": "eu@exemplo.invalid", "senha": "abcd efgh", "remetente": DE})
    yield est
    srv.shutdown()
    srv.server_close()


def test_coleta(con, caixa):
    cid = contrato(con)
    con.commit()
    caixa["msgs"] = [
        mensagem(*semanal(["🟠 Glosas ou multas em 1 faturas."], 0, 1), quando(), "<b@x>"),
        mensagem("Assunto particular", "texto particular", quando(), "<p@x>"),
        mensagem(*CONTINUIDADE, quando(2), "<a@x>"),
        mensagem(*CONTINUIDADE, quando(), "<falso@x>", dmarc="fail"),
        mensagem(*CONTINUIDADE, quando(), "<outro@x>", de=f'"{DE}" <golpe@exemplo.invalid>')]
    assert jobs.ler_emails() == "4 avisos novos; 1 contratos afetados"
    lidos = {r["mensagem_id"]: r for r in con.execute("select * from emails_secaae")}
    assert set(lidos) == {"<a@x>", "<b@x>", "<falso@x>", "<outro@x>"}
    assert "não confirmado" in lidos["<falso@x>"]["problema"] and lidos["<outro@x>"]["sinais"] == 0
    assert con.execute("select count(*) as n from alertas where contrato_id=%s and regra='secaae'", (cid,)).fetchone()["n"] == 3
    cmds = caixa["cmds"]
    assert any(c.startswith('EXAMINE "[Gmail]/Todos os e-mails"') for c in cmds)
    assert "UID SEARCH SINCE 19-Dec-2026 FROM" in " ".join(cmds)
    assert not any(re.match("SELECT|UID STORE|STORE|EXPUNGE|UID COPY|UID MOVE", c) for c in cmds)
    assert all("BODY.PEEK" in c for c in cmds if "FETCH" in c)
    assert not any(c.startswith("UID FETCH 2 (BODY.PEEK[]") for c in cmds)      # corpo particular nunca é aberto
    con.commit()
    assert jobs.ler_emails().startswith("0 avisos novos")


def test_falhas_nao_viram_ausencia_de_alerta(con, caixa, monkeypatch):
    con.commit()
    with pytest.raises(RuntimeError, match="nenhum aviso"):
        jobs.ler_emails()
    caixa["senha"] = "outra"
    with pytest.raises(RuntimeError, match="senha de app"):
        jobs.ler_emails()
    monkeypatch.setitem(config.SECAAE, "senha", "")
    with pytest.raises(RuntimeError, match="incompleta"):
        jobs.ler_emails()
    monkeypatch.setattr(config, "SECAAE", dict.fromkeys(config.SECAAE, ""))
    assert jobs.ler_emails() == "e-mail da SECAAE não configurado"
