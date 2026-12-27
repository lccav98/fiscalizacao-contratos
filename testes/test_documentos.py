import csv
import hashlib
import io
import json
import os
import re
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

BANCO = "postgresql://fiscal:fiscal@localhost/fiscal_docs"
os.environ["DATABASE_URL"] = BANCO

import psycopg  # noqa: E402
import pytest  # noqa: E402
from docx import Document  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

from app import config, documentos  # noqa: E402
from app.db import auditar  # noqa: E402

TIPOS = ("notificacao", "relatorio_mensal", "recebimento_provisorio", "recebimento_definitivo", "encaminhamento")
HOJE = config.hoje()
AGORA = config.agora()
COMP = HOJE.replace(day=1)


@pytest.fixture(scope="module")
def base():
    # conexão própria: nunca apaga o banco de outro módulo, mesmo que app.config já tenha sido importado
    with psycopg.connect(BANCO, row_factory=dict_row) as con:
        con.execute("drop schema public cascade")
        con.execute("create schema public")
        con.execute((Path(__file__).parent.parent / "app" / "schema.sql").read_text())
        con.commit()
        yield con


@pytest.fixture
def con(base):
    yield base
    base.rollback()


def ins(con, tabela, **d):
    cols = ",".join(d)
    marcas = ",".join(["%s"] * len(d))
    return con.execute(f"insert into {tabela} ({cols}) values ({marcas}) returning *", list(d.values())).fetchone()["id"]


def contrato(con, **extra):
    d = dict(numero="12", ano=2026, objeto="Limpeza e conservação", tipo="mao_de_obra",
             contratada_nome="Empresa Exemplo Ltda", contratada_cnpj="11222333000181", valor_global=120000,
             vigencia_inicio=HOJE - timedelta(days=300), vigencia_fim=HOJE + timedelta(days=45))
    return ins(con, "contratos", **{**d, **extra})


def completo(con, tipo="mao_de_obra"):
    u = ins(con, "usuarios", nome="Maria da Silva", email="m@x.br", perfil="fiscal_tecnico", senha_hash="SEGREDO-HASH")
    g = ins(con, "usuarios", nome="João Gestor", email="g@x.br", perfil="gestor", senha_hash="SEGREDO-HASH")
    c = contrato(con, tipo=tipo, processo_sei="00001.000001/2026-01", valor_mensal=10000, saldo_empenho=15000,
                 saldo_data=HOJE, data_assinatura=HOJE - timedelta(days=310), garantia_exigida=True)
    for uid, papel, port in ((u, "fiscal_tecnico", "nº 10/2026"), (g, "gestor", "nº 11/2026")):
        ins(con, "designacoes", contrato_id=c, usuario_id=uid, papel=papel, portaria=port,
            inicio=HOJE - timedelta(days=200))
    ins(con, "garantias", contrato_id=c, tipo="Seguro-garantia", valor=6000, validade=HOJE + timedelta(days=10))
    ins(con, "certidoes", contrato_id=c, tipo="CND Federal", validade=HOJE - timedelta(days=1))
    ins(con, "certidoes", contrato_id=c, tipo="FGTS", validade=None)
    ins(con, "aditivos", contrato_id=c, tipo="prorrogacao", numero="1º", data=HOJE - timedelta(days=30),
        descricao="Prorroga a vigência", nova_vigencia_fim=HOJE + timedelta(days=45))
    o = ins(con, "ocorrencias", protocolo="0001/2026", contrato_id=c, tipo="Posto descoberto", local="Bloco A",
            descricao="Posto de limpeza sem servente | turno\nda manhã", gravidade="grave", ocorrida_em=AGORA,
            prazo_correcao=HOJE + timedelta(days=3), preposto_nome="Pedro", preposto_ciente_em=AGORA, criado_por=u)
    for nome in ("foto.jpg", "../../etc/passwd", "FOTO.jpg", ".."):
        ins(con, "ocorrencia_anexos", ocorrencia_id=o, nome=nome, mime="image/jpeg", sha256="x", conteudo=b"\xff\xd8abc")
    ins(con, "ocorrencia_tratamentos", ocorrencia_id=o, texto="Preposto cobrado por telefone",
        novo_status="em_tratamento", autor_id=u)
    k = ins(con, "checklists", contrato_id=c, competencia=COMP, concluido_em=AGORA, concluido_por=u)
    for n, resp, obs in ((1, "conforme", None), (2, "problema", "Faltou material")):
        ins(con, "checklist_itens", checklist_id=k, ordem=n, codigo=f"I{n}", verificar=f"Verificar item {n}",
            onde="x", fotografar="x", registrar="x", resposta=resp, observacao=obs)
    i = ins(con, "indicadores", contrato_id=c, codigo="IMR1", descricao="Posto descoberto", unidade="dia",
            modo="valor_unitario", fator=200, clausula="TR 8.1")
    ins(con, "imr_fatos", contrato_id=c, indicador_id=i, competencia=COMP, quantidade=2, descricao="Dois dias sem posto",
        criado_por=u)
    ins(con, "imr_fatos", contrato_id=c, indicador_id=i, competencia=COMP, quantidade=9, descricao="Lançado errado",
        anulado_em=AGORA, anulado_motivo="duplicado")
    al = ins(con, "alertas", contrato_id=c, chave="a", regra="saldo", nivel=3, severidade="critico",
             titulo="Saldo cobre 1,5 mês", evidencia="Saldo — R$ 15.000,00", fonte="f", acao="Reforçar empenho",
             responsavel_id=g, prazo=HOJE - timedelta(days=2))
    ins(con, "notificacoes", usuario_id=g, alerta_id=al, assunto="[Prazo vencido] Saldo", corpo="c")
    ins(con, "alertas", contrato_id=c, chave="b", regra="pncp", nivel=1, severidade="atencao", titulo="PNCP",
        evidencia="e", fonte="f", acao="a", prazo=HOJE, status="resolvido", resolvido_em=AGORA, resolvido_por=g,
        providencia="Publicado no portal")
    auditar(con, g, "alerta_resolvido", "alerta", 2, c, antes={"titulo": "PNCP"},
            depois={"providencia": "Publicado no portal"})
    return c, o


def gerar(con, c, tipo, o=None):
    return documentos.gerar_minuta(con, c, tipo, ocorrencia_id=o, competencia=COMP)


def salvar(con, c, tipo, o=None):
    titulo, texto = gerar(con, c, tipo, o)
    return ins(con, "minutas", contrato_id=c, tipo=tipo, titulo=titulo, texto=texto, ocorrencia_id=o)


def conferir_comum(texto):
    assert texto.startswith("**MINUTA — documento não assinado. Conferir, ajustar e assinar no SEI.**")
    assert "________" in texto and "None" not in texto
    assert set(re.findall(r"art\. (\d+)", texto)) <= {"94", "117", "140"}


@pytest.mark.parametrize("tipo", TIPOS)
def test_minuta_completa(con, tipo):
    c, o = completo(con)
    _, texto = gerar(con, c, tipo, o)
    conferir_comum(texto)
    nome = "João Gestor" if tipo == "recebimento_definitivo" else "Maria da Silva"
    assert texto.rstrip().splitlines()[-3] == nome
    assert "Portaria nº 1" in texto.rstrip().splitlines()[-1]
    esperado = {
        "notificacao": ["0001/2026", "foto.jpg", "Bloco A", "não aplica sanção", "Empresa Exemplo"],
        "relatorio_mensal": ["Faltou material", "**Problema**", "R$ 400,00", "TR 8.1", "Publicado no portal",
                             "Preposto cobrado", "nº 11/2026", "CND Federal", "[preencher: conclusão"],
        "recebimento_provisorio": ["art. 140, inciso I,", "[preencher: resultado]", "0001/2026"],
        "recebimento_definitivo": ["art. 140, inciso I,", "[preencher: verificação"],
        "encaminhamento": ["art. 117, § 2º", "Preposto cobrado", "Prazo vencido", "Saldo cobre",
                           "[preencher: decisão"],
    }[tipo]
    for trecho in esperado:
        assert trecho in texto, trecho
    assert "Lançado errado" not in texto
    if tipo.startswith("recebimento"):
        assert not re.search(r"\b(aceito|aceita|aceitação)\b", texto.lower())


@pytest.mark.parametrize("tipo", TIPOS)
def test_minuta_sem_dados(con, tipo):
    c = contrato(con, tipo="fornecimento")
    o = None
    if tipo == "notificacao":
        o = ins(con, "ocorrencias", protocolo="0009/2026", contrato_id=c, tipo="Atraso", local="Almoxarifado",
                descricao="Entrega não realizada", gravidade="leve", ocorrida_em=AGORA)
    _, texto = gerar(con, c, tipo, o)
    conferir_comum(texto)
    assert "[preencher: número do processo SEI]" in texto
    assert "[preencher: nome de quem assina]" in texto
    assert "R$ 0,00" not in texto
    if tipo == "notificacao":
        assert "[preencher: data limite para a correção]" in texto and "Não há arquivo anexado" in texto
    if tipo.startswith("recebimento"):
        assert "art. 140, inciso II," in texto
    assert Document(io.BytesIO(documentos.minuta_docx(con, salvar(con, c, tipo, o)))).paragraphs


def test_erros(con):
    c = contrato(con)
    with pytest.raises(ValueError, match="ocorrência"):
        documentos.gerar_minuta(con, c, "notificacao")
    with pytest.raises(ValueError, match="competência"):
        documentos.gerar_minuta(con, c, "relatorio_mensal")
    with pytest.raises(ValueError):
        documentos.gerar_minuta(con, c, "multa")
    with pytest.raises(LookupError):
        documentos.gerar_minuta(con, c, "notificacao", ocorrencia_id=999999)
    with pytest.raises(LookupError):
        documentos.minuta_docx(con, 999999)


def test_docx(con):
    c, o = completo(con)
    d = Document(io.BytesIO(documentos.minuta_docx(con, salvar(con, c, "relatorio_mensal"))))
    s = d.sections[0]
    assert (round(s.page_width.mm), round(s.left_margin.mm)) == (210, 25)
    assert d.styles["Normal"].font.name == "Calibri"
    estilos = {p.style.name for p in d.paragraphs}
    assert {"Heading 1", "Heading 2", "List Bullet"} <= estilos
    assert d.tables and d.tables[0].style.name == "Table Grid"
    assert not any("**" in p.text for p in d.paragraphs)
    assert s.header.paragraphs[0].text == "MINUTA"
    assert "Contrato 12/2026" in s.footer.paragraphs[0].text and "PAGE" in s.footer._element.xml


def test_docx_texto_editado_irregular(con):
    c = contrato(con)
    m = ins(con, "minutas", contrato_id=c, tipo="encaminhamento", titulo="t",
            texto="solto ** sem par\n| a | b |\n|---|---|\n| 1 |\n| 1 | 2 | 3 |\ncontrole\x01")
    assert Document(io.BytesIO(documentos.minuta_docx(con, m))).paragraphs[0].text == "solto ** sem par"


def test_linha_do_tempo(con):
    c, o = completo(con)
    salvar(con, c, "notificacao", o)
    ev = documentos.linha_do_tempo(con, c)
    assert all(e["em"].tzinfo == config.FUSO for e in ev)
    assert [e["em"] for e in ev] == sorted((e["em"] for e in ev), reverse=True)
    assert {"Contrato", "Aditivo", "Designação", "Garantia", "Certidão", "Ocorrência", "Tratamento", "Checklist",
            "IMR", "Alerta", "Minuta"} <= {e["categoria"] for e in ev}
    assert any("anulado" in e["titulo"] for e in ev) and any("resolvido" in e["titulo"] for e in ev)
    assert set(ev[0]) == {"em", "categoria", "titulo", "detalhe", "autor"}


def test_zip(con):
    c, o = completo(con)
    salvar(con, c, "notificacao", o)
    z = zipfile.ZipFile(io.BytesIO(documentos.pacote_zip(con, c)))
    nomes = z.namelist()
    assert {"linha-do-tempo.pdf", "trilha.csv", "contrato.json", "LEIA-ME.txt"} <= set(nomes)
    anexos = [n for n in nomes if n.startswith("anexos/0001-2026/")]
    assert len({n.lower() for n in anexos}) == 4
    assert not any(".." in n.split("/") or n.startswith("/") or n.count("/") > 2 for n in nomes)
    assert len([n for n in nomes if n.startswith("minutas/") and n.endswith(".docx")]) == 1
    dados = json.loads(z.read("contrato.json"))
    assert dados["contrato"]["id"] == c and "SEGREDO-HASH" not in z.read("contrato.json").decode()
    assert "conteudo" not in dados["ocorrencia_anexos"][0]
    bruto = z.read("trilha.csv")
    assert bruto.startswith(b"\xef\xbb\xbf")
    assert list(csv.reader(io.StringIO(bruto.decode("utf-8-sig")), delimiter=";"))[1][3] == "alerta_resolvido"
    leia = z.read("LEIA-ME.txt").decode("utf-8-sig")
    for n in nomes:
        if n != "LEIA-ME.txt":
            assert f"{hashlib.sha256(z.read(n)).hexdigest()}  {n}" in leia


def carteira(con, n=45):
    c, o = completo(con)
    for i in range(n):
        x = contrato(con, numero=str(100 + i), valor_mensal=1000, saldo_empenho=500,
                     contratada_nome="Cooperativa Interestadual de Serviços Especializados e Manutenção Predial " * 2,
                     objeto=("Contratação de serviços continuados — “manutenção” × conservação " * 12),
                     vigencia_fim=HOJE + timedelta(days=i * 4 - 8))
        sev = ("critico", "atencao")[i % 2]
        ins(con, "alertas", contrato_id=x, chave="k", regra="vigencia", nivel=1, severidade=sev,
            titulo="Vigência termina em breve", evidencia="Evidência detalhada do fato observado. " * 8, fonte="f",
            acao="Registrar a decisão: prorrogar ou encerrar.", prazo=HOJE - timedelta(days=i % 5))
    contrato(con, numero="999", contratada_nome="X" * 160, objeto="Y" * 3000)
    return c


def texto_pdf(pdf: bytes, tmp_path) -> str:
    import subprocess
    (tmp_path / "r.pdf").write_bytes(pdf)
    return subprocess.run(["pdftotext", "-layout", str(tmp_path / "r.pdf"), "-"], capture_output=True, text=True,
                          check=True).stdout


def test_pdf_muitos_contratos(con, tmp_path):
    carteira(con)
    pdf = documentos.relatorio_semanal_pdf(con, HOJE)
    assert pdf.startswith(b"%PDF")
    t = texto_pdf(pdf, tmp_path)
    total = int(re.search(r"página 1 de (\d+)", t).group(1))
    assert total > 3 and f"página {total} de {total}" in t
    assert "não há execução registrada da conferência do PNCP" in t
    assert t.count("Evidência") > 3 and "Publicado no portal" in t


def test_pdf_situacao_do_job_e_carteira_vazia(con, tmp_path):
    assert "Não há contratos ativos" in texto_pdf(documentos.relatorio_semanal_pdf(con, HOJE), tmp_path)
    ins(con, "execucoes", job="conferir_pncp", dia=HOJE, ok=False, detalhe="tempo esgotado")
    assert "falhou" in texto_pdf(documentos.relatorio_semanal_pdf(con, HOJE), tmp_path)


def test_pdf_sem_dejavu(con, monkeypatch, tmp_path):
    monkeypatch.setattr(documentos, "_PASTA_FONTES", Path("/nao/existe"))
    carteira(con, 3)
    assert documentos.relatorio_semanal_pdf(con, HOJE).startswith(b"%PDF")


