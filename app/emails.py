"""Avisos da SECAAE por e-mail: leitura somente leitura (IMAP), interpretação e cruzamento com o cadastro.

Guarda só os sinais por contrato, não a mensagem. Nomes de pessoas são descartados. Nada aqui altera o
cadastro: o que diverge vira alerta (regras.secaae) e o que não casa com um contrato aparece em /secaae.
"""
import email
import hashlib
import imaplib
import re
import ssl
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email import policy
from email.utils import getaddresses, parsedate_to_datetime

from . import config
from .pncp import _numero_normalizado

GRAVIDADE = {"🔴": "alto", "🟠": "medio", "🟡": "baixo"}
SEM_ALERTA = ("ℹ", "✅")
ASSUNTOS = (("continuidade", "[SECAAE Continuidade]"), ("fornecedores", "[SECAAE Fornecedores]"),
            ("contratos", "[SECAAE Contratos]"), ("empenhos", "[SECAAE]"))
DIAS_BUSCA, DIAS_BUSCA_MAX, SILENCIO_MAX, TAMANHO_MAX = 8, 60, 8, 2_000_000
_MESES = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()

# A primeira expressão que casar define o tipo; a ordem importa.
TIPOS = (
    ("divergencia_fontes", r"diferente entre as fontes"),
    ("sancao", r"san[cç][aã]o|\bceis\b|\bcnep\b"),
    ("limite_prorrogacao", r"limite de prorroga|vig[eê]ncia acumulada"),
    ("vigencia", r"vig[eê]ncia (termina|terminou)"),
    ("garantia", r"garantia"),
    ("pncp", r"localizado no pncp"),
    ("gestor", r"gestor\b.*(diferente|diverge)"),
    ("cnpj", r"cnpj.*(diferente|diverge)"),
    ("razao_social", r"raz[aã]o social"),
    ("saldo", r"saldo de empenho"),
    ("sem_fatura", r"nenhuma fatura"),
    ("glosas", r"glosa|multa"),
    ("pagamentos", r"pagamentos dos [uú]ltimos"),
)
_CONTRATO = re.compile(r"^Contrato (\d+)/(\d{4}) — (.+)$")
_CNPJ = re.compile(r"\s*\(CNPJ ([\d./-]+)\)\s*$")
_PENDENCIA = re.compile(r"^• Contrato (\d+)/(\d{4}): (.+)$")
_EMPENHO = re.compile(r"^- (\d{4}NE\d+) · contrato (?:(\d+)/(\d{4})|NÃO IDENTIFICADO) · (.*) · saldo (R\$ [\d.,-]+) · (.+)$")
_DATA = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")
_RODAPE = ("Detalhes", "Fontes:", "As certidões", "Contratos acompanhados:", "Ainda não atendidas")


@dataclass
class Sinal:
    numero: str | None
    ano: int | None
    empresa: str
    cnpj: str
    tipo: str
    ref: str            # distingue sinais do mesmo tipo no mesmo contrato
    gravidade: str
    texto: str
    data: date | None


@dataclass
class Boletim:
    familia: str
    completo: bool      # lista tudo o que está pendente: o que sumiu dele deixou de valer
    sinais: list = field(default_factory=list)
    problemas: list = field(default_factory=list)


def _hash(s):
    return hashlib.sha256(s.encode()).hexdigest()[:12]


def _primeira_data(texto):
    m = _DATA.search(texto)
    try:
        return date(int(m[3]), int(m[2]), int(m[1])) if m else None
    except ValueError:
        return None


def _classificar(texto):
    return next((t for t, exp in TIPOS if re.search(exp, texto, re.I)), "outro")


def familia(assunto: str) -> str | None:
    """Família do boletim, ou None quando o assunto não trata de contratos."""
    a = " ".join((assunto or "").split())
    for nome, prefixo in ASSUNTOS:
        if a.startswith(prefixo):
            return nome if nome != "empenhos" or re.search(r"empenho\(s\) em risco", a) else None
    return None


def interpretar(assunto: str, corpo: str) -> Boletim:
    """Função pura: assunto e texto do e-mail viram sinais. O que não for entendido entra em `problemas`."""
    assunto = " ".join(assunto.split())
    fam = familia(assunto)
    if fam is None:
        raise ValueError("assunto fora do escopo de contratos")
    b = Boletim(fam, fam == "contratos" or (fam == "fornecedores" and "Resumo semanal" in assunto))
    linhas = [l.replace("\ufe0f", "").rstrip() for l in corpo.replace("\r\n", "\n").split("\n")]
    {"contratos": _pendencias, "empenhos": _empenhos}.get(fam, _blocos)(b, linhas, assunto)
    return b


def _nao_lida(b, linha):
    b.problemas.append(f"linha não reconhecida: {linha.strip()[:60]}")


def _conferir(b, nome, declarado, lido):
    if declarado is not None and int(declarado) != lido:
        b.problemas.append(f"{nome}: o e-mail declara {declarado} e foram lidos {lido}")


def _declarado(padrao, texto):
    m = re.search(padrao, texto)
    return m[1] if m else None


def _blocos(b, linhas, assunto):
    atual, contratos, graves = None, 0, set()
    conta = {"alto": 0, "medio": 0, "baixo": 0}
    for l in linhas:
        if m := _CONTRATO.match(l):
            contratos += 1
            nome, cnpj = m[3], ""
            if c := _CNPJ.search(nome):
                nome, cnpj = nome[:c.start()], re.sub(r"\D", "", c[1])
            atual = (m[1], int(m[2]), nome.strip(), cnpj)
            continue
        t = l.strip()
        if not t:
            continue
        if l.startswith("Contrato "):       # cabeçalho fora do formato: não atribuir o que segue ao contrato anterior
            atual = None
            _nao_lida(b, l)
        elif t[0] in GRAVIDADE and atual:
            g, t = GRAVIDADE[t[0]], t[1:].strip()
            t = re.sub(r"^[^\w\s]+\s*[^:\d]{3,40}: ", "", t)       # "📅 Vigência: ..."
            tipo = _classificar(t)
            conta[g] += 1
            if g == "alto":
                graves.add(contratos)
            if tipo == "gestor":
                t = "O gestor do contrato é diferente entre as fontes consultadas pela SECAAE."
            ref = _hash(t) if tipo == "sancao" else _hash(re.sub(r"\d", "", t)) if tipo == "outro" else ""
            b.sinais.append(Sinal(*atual, tipo, ref, g, t[:500], _primeira_data(t)))
        elif t[0] in GRAVIDADE or (l.startswith(" ") and t[0] not in SEM_ALERTA and not t.startswith(_RODAPE)):
            _nao_lida(b, l)
    if b.familia == "continuidade":
        _conferir(b, "contratos", _declarado(r"(\d+) contrato\(s\)", assunto), contratos)
        _conferir(b, "contratos graves", _declarado(r"(\d+) grave\(s\)", assunto), len(graves))
    elif b.completo:
        if m := re.search(r"Sinais: (\d+) alto\(s\), (\d+) médio\(s\), (\d+) baixo\(s\)", "\n".join(linhas)):
            for g, n in zip(conta, m.groups()):
                _conferir(b, f"sinais {g}", n, conta[g])
        else:
            b.problemas.append("resumo semanal sem a linha de totais")
    elif not b.sinais:
        b.problemas.append("nenhum sinal encontrado")


def _pendencias(b, linhas, assunto):
    n = 0
    for l in map(str.strip, linhas):
        if not l.startswith("•"):
            continue
        n += 1
        m = _PENDENCIA.match(l)
        # O fim da linha traz quem pediu e quando: o nome é descartado.
        pedido = re.sub(r" — [^—]*$", "", m[3]) if m else ""
        d = None
        if pedido.startswith("alterar a vigência atual para"):
            d = _primeira_data(pedido)
            texto, ref = pedido, "vigencia"
        elif pedido.startswith("marcar como ENCERRADO"):
            texto, ref = "marcar como ENCERRADO", "encerrar"
        elif pedido.startswith("registrar comentário"):
            texto, ref = "registrar um comentário (o texto está no e-mail)", _hash(pedido)
        else:
            b.problemas.append("pendência não reconhecida" + (f" no contrato {m[1]}/{m[2]}" if m else ""))
            continue
        s = Sinal(m[1], int(m[2]), "", "", "alteracao", ref, "medio", f"Alteração pendente na planilha: {texto}.", d)
        if s not in b.sinais:       # o próprio aviso repete linhas
            b.sinais.append(s)
    _conferir(b, "alterações", _declarado(r"(\d+) alteração", assunto), n)


def _empenhos(b, linhas, assunto):
    n = 0
    for l in map(str.strip, linhas):
        if not re.match(r"- \d{4}NE", l):
            continue
        n += 1
        if m := _EMPENHO.match(l):
            b.sinais.append(Sinal(m[2], int(m[3]) if m[3] else None, m[4].strip(), "", "empenho", m[1], "medio",
                                  f"Empenho {m[1]}, saldo {m[5]}: {m[6]}"[:500].rstrip(".") + ".", None))
        else:
            _nao_lida(b, l)
    _conferir(b, "empenhos", _declarado(r"(\d+) empenho", assunto), n)


# ---------- cruzamento com o cadastro ----------

_GENERICAS = {"LTDA", "EIRELI", "COMERCIO", "COMERCIAL", "SERVICOS", "SERVICO", "INDUSTRIA", "EMPRESA", "BRASIL"}


def _palavras(nome):
    s = unicodedata.normalize("NFKD", nome or "").encode("ascii", "ignore").decode().upper()
    return {w for w in re.findall(r"[A-Z0-9]{4,}", s) if w not in _GENERICAS}


def localizar(contratos: list[dict], numero, ano, cnpj="", empresa="") -> tuple[int | None, str | None]:
    """Devolve (contrato_id, None) ou (None, motivo). Na dúvida não escolhe."""
    if not numero:
        return None, "o aviso não identifica o contrato"
    achados = [c for c in contratos if c["ano"] == ano and _numero_normalizado(c["numero"]) == _numero_normalizado(numero)]
    if not achados:
        return None, "contrato não cadastrado"
    if cnpj:
        achados = [c for c in achados if re.sub(r"\D", "", c["contratada_cnpj"]) == cnpj]
        if not achados:
            return None, "o CNPJ do aviso é diferente do cadastro"
    elif empresa:
        nomes = _palavras(empresa)
        achados = [c for c in achados if not nomes or not _palavras(c["contratada_nome"])
                   or nomes & _palavras(c["contratada_nome"])]
        if not achados:
            return None, "a empresa do aviso é diferente do cadastro"
    if len(achados) > 1:
        return None, "há mais de um contrato com esse número"
    return achados[0]["id"], None


def _contratos(con):
    return con.execute("select id,numero,ano,contratada_cnpj,contratada_nome from contratos").fetchall()


def religar(con) -> set[int]:
    """Tenta de novo os sinais sem contrato: o cadastro pode ter sido feito depois do aviso."""
    todos, ligados = _contratos(con), set()
    for s in con.execute("select * from sinais_secaae where contrato_id is null and ativo and numero is not null").fetchall():
        cid, motivo = localizar(todos, s["numero"], s["ano"], s["cnpj"], s["empresa"])
        con.execute("update sinais_secaae set contrato_id=%s,motivo=%s where id=%s", (cid, motivo, s["id"]))
        if cid:
            ligados.add(cid)
    return ligados


def ja_lido(con, mensagem_id):
    return con.execute("select 1 from emails_secaae where mensagem_id=%s", (mensagem_id,)).fetchone() is not None


def processar(con, mensagem_id: str, assunto: str, corpo: str, enviado_em: datetime) -> set[int]:
    """Grava os sinais de um aviso e devolve os contratos afetados. Reprocessar a mesma mensagem não tem efeito."""
    if ja_lido(con, mensagem_id):
        return set()
    b = interpretar(assunto, corpo)
    todos, afetados, chaves = _contratos(con), set(), []
    dia = enviado_em.astimezone(config.FUSO).date()
    for s in b.sinais:
        cid, motivo = localizar(todos, s.numero, s.ano, s.cnpj, s.empresa)
        chave = _hash("|".join(map(str, (b.familia, s.numero, s.ano, s.cnpj or s.empresa, s.tipo, s.ref))))
        chaves.append(chave)
        con.execute(
            "insert into sinais_secaae (chave,familia,contrato_id,motivo,numero,ano,empresa,cnpj,tipo,ref,gravidade,"
            "texto,data,visto_em) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict (chave) do update set"
            " contrato_id=excluded.contrato_id,motivo=excluded.motivo,gravidade=excluded.gravidade,texto=excluded.texto,"
            "data=excluded.data,visto_em=excluded.visto_em,ativo=true where sinais_secaae.visto_em<=excluded.visto_em",
            (chave, b.familia, cid, motivo, s.numero, s.ano, s.empresa, s.cnpj, s.tipo, s.ref, s.gravidade, s.texto,
             s.data, dia))
        if cid:
            afetados.add(cid)
    if b.completo and not b.problemas:      # leitura duvidosa não dá nada por encerrado
        afetados |= {r["contrato_id"] for r in con.execute(
            "update sinais_secaae set ativo=false where familia=%s and ativo and visto_em<=%s and not chave=any(%s)"
            " returning contrato_id", (b.familia, dia, chaves)) if r["contrato_id"]}
    _registrar(con, mensagem_id, assunto, enviado_em, len(b.sinais), "; ".join(b.problemas)[:1000] or None)
    return afetados


def _registrar(con, mensagem_id, assunto, enviado_em, n, problema):
    con.execute("insert into emails_secaae (mensagem_id,familia,assunto,enviado_em,sinais,problema)"
                " values (%s,%s,%s,%s,%s,%s) on conflict do nothing",
                (mensagem_id, familia(assunto), assunto[:300], enviado_em, n, problema))


# ---------- caixa de correio ----------

def configurado() -> bool:
    c = [config.SECAAE[k] for k in ("usuario", "senha", "remetente")]
    if any(c) and not all(c):
        raise RuntimeError("configuração incompleta: informe SECAAE_IMAP_USUARIO, SECAAE_IMAP_SENHA e SECAAE_REMETENTE")
    return all(c)


def autentico(msg, remetente: str) -> bool:
    """Remetente exato e confirmado pelo provedor (DMARC). Só vale o primeiro cabeçalho, posto por quem recebeu."""
    de = [e.lower() for _, e in getaddresses([str(v) for v in msg.get_all("From", [])])]
    if de != [remetente.lower()]:
        return False
    resultado = " ".join(str((msg.get_all("Authentication-Results") or [""])[0]).lower().split())
    resultado = re.sub(r"\([^)]*\)", "", resultado)
    dominio = remetente.lower().rpartition("@")[2]
    return any(re.search(r"\bdmarc=pass\b", p) and re.search(rf"\bheader\.from={re.escape(dominio)}(?=\s|$)", p)
               for p in resultado.split(";"))


def _pasta(imap):
    """'Todos os e-mails' do Gmail muda de nome com o idioma; acha pelo atributo. Fora do Gmail, a entrada."""
    if config.SECAAE["pasta"]:
        return config.SECAAE["pasta"]
    for l in imap.list()[1] or []:
        if isinstance(l, bytes) and (m := re.match(rb'\(([^)]*)\) (?:"[^"]*"|NIL) "?(.+?)"?$', l)) and b"\\All" in m[1]:
            return m[2].decode("ascii")
    return "INBOX"


def _ok(resposta, etapa):
    if resposta[0] != "OK":
        raise RuntimeError(f"a caixa de correio recusou: {etapa}")
    return resposta[1]


def _parte(imap, uid, parte):
    dados = _ok(imap.uid("FETCH", uid, f"(BODY.PEEK[{parte}]<0.{TAMANHO_MAX}>)"), "leitura da mensagem")
    bruto = next((d[1] for d in dados if isinstance(d, tuple)), None)
    if bruto is None:
        raise RuntimeError("a mensagem veio vazia")
    return email.message_from_bytes(bruto, policy=policy.default)


def coletar(transacao) -> tuple[int, set[int]]:
    """Lê os avisos novos, do mais antigo ao mais recente. Devolve (quantidade, contratos afetados).

    Abre a pasta em modo de leitura e não marca as mensagens como lidas. Só o corpo dos avisos de contratos é aberto.
    """
    cfg = config.SECAAE
    with transacao() as con:
        ultimo = con.execute("select max(enviado_em) as em from emails_secaae").fetchone()["em"]
    hoje = config.hoje()
    desde = hoje - timedelta(days=DIAS_BUSCA)
    if ultimo:
        desde = max(min(desde, ultimo.astimezone(config.FUSO).date() - timedelta(days=1)), hoje - timedelta(days=DIAS_BUSCA_MAX))
    n, afetados = 0, set()
    with imaplib.IMAP4_SSL(cfg["host"], ssl_context=ssl.create_default_context(), timeout=60) as imap:
        try:
            imap.login(cfg["usuario"], cfg["senha"].replace(" ", ""))
        except imaplib.IMAP4.error:
            raise RuntimeError("a caixa de correio recusou o usuário ou a senha de app") from None
        pasta = _pasta(imap).replace("\\", "\\\\").replace('"', '\\"')
        _ok(imap.select(f'"{pasta}"', readonly=True), "abrir a pasta")
        uids = _ok(imap.uid("SEARCH", "SINCE", f"{desde.day:02d}-{_MESES[desde.month - 1]}-{desde.year}",
                            "FROM", f'"{cfg["remetente"]}"'), "busca")
        novas = []
        for uid in (uids[0] or b"").decode().split():
            cab = _parte(imap, uid, "HEADER")
            assunto = " ".join(str(cab["Subject"] or "").split())
            if familia(assunto) is None:
                continue
            quando = parsedate_to_datetime(str(cab["Date"]))
            if quando.tzinfo is None:
                quando = quando.replace(tzinfo=config.FUSO)
            novas.append((quando, uid, str(cab["Message-ID"] or f"uid:{uid}").strip(), assunto))
        for quando, uid, mid, assunto in sorted(novas):
            with transacao() as con:
                if ja_lido(con, mid):
                    continue
                msg = _parte(imap, uid, "")
                corpo = msg.get_body(preferencelist=("plain",))
                if not autentico(msg, cfg["remetente"]):
                    _registrar(con, mid, assunto, quando, 0, "remetente não confirmado; mensagem ignorada")
                elif corpo is None:
                    _registrar(con, mid, assunto, quando, 0, "mensagem sem texto simples; não foi lida")
                else:
                    afetados |= processar(con, mid, assunto, corpo.get_content(), quando)
                n += 1
    return n, afetados
