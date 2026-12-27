"""Carteira de demonstração 100% fictícia. `python -m app.seed` preenche um banco vazio.

Nomes, portarias, e-mails (@exemplo.invalid) e CNPJs são inventados. Os CNPJs têm dígito verificador
válido, mas não correspondem a empresas reais. Tudo passa pelos serviços, exceto a consulta ao PNCP,
que aqui é simulada por colunas gravadas direto (datas passadas são aceitas no seed).
"""
import sys
from datetime import date, timedelta
from decimal import Decimal

from psycopg.types.json import Jsonb

from . import checklists, config, db, emails, motor, seguranca, servicos
from .db import auditar

SENHA_DEMO = "demonstracao2026"
ACESSOS = [
    ("Administrador Fictício", "admin@exemplo.invalid", "admin"),
    ("Gestor Fictício", "gestor@exemplo.invalid", "gestor"),
    ("Fiscal Técnico Alfa", "tecnico.alfa@exemplo.invalid", "fiscal_tecnico"),
    ("Fiscal Técnico Bravo", "tecnico.bravo@exemplo.invalid", "fiscal_tecnico"),
    ("Fiscal Administrativo Fictício", "administrativo@exemplo.invalid", "fiscal_administrativo"),
    ("Fiscal Setorial Fictício", "setorial@exemplo.invalid", "fiscal_setorial"),
    ("Seção de Contratos Fictícia", "contratos@exemplo.invalid", "secao_contratos"),
    ("Chefia Fictícia", "chefia@exemplo.invalid", "chefia"),
    ("Consulta Fictícia", "consulta@exemplo.invalid", "consulta"),
]
BASE_ORGAO = "990000000001"

IND_POSTO = ("IMR-01", "Posto descoberto sem substituto", "dia", "valor_unitario", Decimal("150"), Decimal("0"), None,
             "Item 6.4 do termo de referência (fictício)")
IND_SALARIO = ("IMR-02", "Salário pago com atraso", "ocorrência", "percentual", Decimal("2"), Decimal("0"), Decimal("5"),
               "Item 7.2 do contrato (fictício)")
IND_EPI = ("IMR-03", "Uniforme ou EPI faltante", "trabalhador", "percentual", Decimal("0.5"), Decimal("2"), Decimal("3"),
           "Item 7.4 do contrato (fictício)")


def cnpj_com_dv(base12: str) -> str:
    """Acrescenta os dois dígitos verificadores (mesmo cálculo de servicos.cnpj_valido)."""
    def digito(digs, pesos):
        r = sum(int(a) * b for a, b in zip(digs, pesos)) % 11
        return 0 if r < 2 else 11 - r
    d1 = digito(base12, [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    d2 = digito(base12 + str(d1), [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    return f"{base12}{d1}{d2}"


def _mes(d: date, meses: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + meses, 12)
    return date(y, m + 1, 1)


def _contratos(hoje: date) -> list[dict]:
    """Doze contratos (três por tipo). Cada um liga uma ou mais regras, exceto CLEAN (sem alerta)."""
    d = lambda n: hoje + timedelta(days=n)
    return [
        dict(numero="001", tipo="mao_de_obra", objeto="Apoio de recepção e portaria do abrigo temporário",
             contratada="Empresa Fictícia Alfa Serviços Ltda", base="880000000001", valor_mensal=120000,
             valor_global=1440000, assinatura=d(-400), inicio=d(-380), fim=d(20), essencial=True,
             saldo=180000, saldo_data=d(-2), imr_teto=10, garantia=("Seguro-garantia", 144000, d(10)),
             certidoes=[("FGTS", d(-5)), ("INSS", d(200)), ("CNDT", d(200))], tecnico="alfa",
             indicadores=[IND_POSTO, IND_SALARIO, IND_EPI],
             fatos=[("IMR-01", 2, "Dois dias com posto de recepção sem substituto."),
                    ("IMR-02", 1, "Salários de um mês pagos com atraso."),
                    ("IMR-03", 4, "Quatro trabalhadores sem crachá na troca de turno.")],
             checklists={-1: "parcial", 0: "parcial"},
             ocorrencias=[
                 dict(tipo="Posto de portaria descoberto", local="Portaria principal",
                      descricao="Posto de portaria sem vigilante durante dois turnos, sem substituto avisado à fiscalização.",
                      gravidade="grave", dias=12, prazo=-3, preposto="Preposto Fictício Um",
                      tratamento=("Contratada foi notificada por e-mail e informou que vai providenciar substituto. "
                                  "Aguardando comprovação.", "em_tratamento"), parada=9),
                 dict(tipo="Uniforme incompleto", local="Recepção",
                      descricao="Dois recepcionistas sem crachá e sem uniforme na troca de turno.",
                      gravidade="leve", dias=20, prazo=None,
                      tratamento=("Contratada comprovou a entrega dos uniformes na sala da recepção.", "resolvida"))]),
        dict(numero="002", tipo="mao_de_obra", objeto="Limpeza e higienização de banheiros e áreas comuns",
             contratada="Empresa Fictícia Bravo Limpeza Ltda", base="880000000002", valor_mensal=90000,
             valor_global=1080000, assinatura=d(-200), inicio=d(-190), fim=d(50), saldo=225000, saldo_data=d(-1),
             imr_teto=8, garantia=("Seguro-garantia", 108000, d(-20)),
             certidoes=[("FGTS", d(100)), ("CNDT", None)], tecnico="bravo", planilha_valor=Decimal("1134000"),
             indicadores=[IND_POSTO, IND_SALARIO], checklists={-2: "aberto", -1: "concluido", 0: "parcial"}),
        dict(numero="003", tipo="mao_de_obra", objeto="Apoio operacional de cozinha e distribuição de refeições",
             contratada="Empresa Fictícia Charlie Ltda", base="880000000003", valor_mensal=60000, valor_global=720000,
             assinatura=d(-100), inicio=d(-90), fim=d(300), saldo=360000, saldo_data=d(-3), imr_teto=10,
             certidoes=[("FGTS", d(150)), ("INSS", d(150)), ("CNDT", d(150))], tecnico="bravo",
             indicadores=[IND_POSTO, IND_EPI],
             fatos=[("IMR-01", 1, "Um posto de cozinha sem cobertura num feriado.")],
             checklists={-1: "concluido", 0: "parcial"},
             problema="Dois auxiliares sem uniforme no turno da manhã."),
        dict(numero="004", tipo="continuado", objeto="Transporte de equipes e apoio logístico entre abrigos",
             contratada="Empresa Fictícia Delta Transportes Ltda", base="880000000004", valor_mensal=75000,
             valor_global=900000, assinatura=d(-300), inicio=d(-290), fim=d(85), saldo=300000, saldo_data=d(-4),
             certidoes=[("FGTS", d(150)), ("INSS", d(150))], tecnico="alfa", setorial=True,
             checklists={-1: "concluido", 0: "aberto"}),
        dict(numero="005", tipo="continuado", objeto="Manutenção preventiva de geradores e grupos motor-bomba",
             contratada="Empresa Fictícia Echo Manutenção Ltda", base="880000000005", valor_mensal=40000,
             valor_global=480000, assinatura=d(-250), inicio=d(-240), fim=d(110), essencial=True, saldo=200000,
             saldo_data=d(-6), certidoes=[("INSS", d(7)), ("FGTS", d(150))], tecnico="bravo",
             checklists={-1: "concluido", 0: "aberto"}),
        dict(numero="006", tipo="continuado", objeto="Coleta e destinação de resíduos sólidos dos abrigos",
             contratada="Empresa Fictícia Foxtrot Ambiental Ltda", base="880000000006", valor_mensal=55000,
             valor_global=660000, assinatura=d(-420), inicio=d(-410), fim=d(-15), saldo=400000, saldo_data=d(-5),
             certidoes=[("FGTS", d(120))], pncp_nao=True, tecnico="alfa",
             checklists={-1: "aberto", 0: "aberto"},
             ocorrencias=[dict(tipo="Coleta atrasada", local="Abrigo 2",
                               descricao="Coleta de resíduos feita com três dias de atraso na semana passada.",
                               gravidade="media", dias=14, prazo=5, parada=10)]),
        dict(numero="007", tipo="fornecimento", objeto="Fornecimento de água potável em galões e caminhões-pipa",
             contratada="Empresa Fictícia Golf Água Ltda", base="880000000007", valor_mensal=95000,
             valor_global=1140000, assinatura=d(-150), inicio=d(-140), fim=d(300), essencial=True, saldo=950000,
             saldo_data=d(-1), tecnico="bravo", checklists={-1: "concluido", 0: "parcial"}),
        dict(numero="008", tipo="fornecimento",
             objeto="Fornecimento de gêneros alimentícios não perecíveis para os abrigos",
             contratada="Empresa Fictícia Hotel Alimentos Ltda", base="880000000008", valor_mensal=80000,
             valor_global=960000, assinatura=d(-180), inicio=d(-170), fim=d(200), saldo=200000, saldo_data=d(-3),
             garantia=("Seguro-garantia", 96000, d(15)), tecnico="alfa", checklists={-1: "aberto", 0: "aberto"}),
        dict(numero="009", tipo="fornecimento",
             objeto="Fornecimento de combustível (diesel S10 e gasolina) para veículos da operação",
             contratada="Empresa Fictícia India Combustíveis Ltda", base="880000000009", valor_mensal=70000,
             valor_global=840000, assinatura=d(-90), inicio=d(-80), fim=d(250), saldo=500000, saldo_data=d(-2),
             tecnico="bravo", checklists={-1: "concluido", 0: "parcial"}),
        dict(numero="010", tipo="escopo", objeto="Reforma da cozinha do abrigo, com instalações elétricas e hidráulicas",
             contratada="Empresa Fictícia Juliet Construções Ltda", base="880000000010", valor_global=480000,
             assinatura=d(-120), inicio=d(-110), fim=d(400), fim_final=d(40), pncp_valor=Decimal("432000"),
             tecnico="bravo",
             decisao=("prorrogar", "Prorrogação de sessenta dias para concluir as instalações elétricas, conforme cronograma revisado."),
             checklists={-1: "parcial", 0: "aberto"},
             ocorrencias=[dict(tipo="Atraso na etapa elétrica", local="Ala leste",
                               descricao="Instalação elétrica da cozinha parada por falta de material; contratada prometeu nova entrega.",
                               gravidade="media", dias=6, prazo=10,
                               tratamento=("Gestor cobrou o cronograma por escrito e a contratada respondeu com nova data.",
                                           "em_tratamento"))]),
        dict(numero="011", tipo="escopo", objeto="Construção de banheiros químicos e sanitários de apoio",
             contratada="Empresa Fictícia Kilo Obras Ltda", base="880000000011", valor_global=600000,
             assinatura=d(-100), inicio=d(-90), fim=d(400), tecnico="alfa",
             checklists={-1: "concluido", 0: "parcial"}),
        dict(numero="012", tipo="escopo", objeto="Instalação de sistema de abastecimento de água e reservatórios",
             contratada="Empresa Fictícia Lima Hidráulica Ltda", base="880000000012", valor_global=350000,
             assinatura=d(-200), inicio=d(-190), fim=d(250), tecnico="bravo",
             checklists={-1: "concluido", 0: "aberto"},
             ocorrencias=[dict(tipo="Vazamento em reservatório", local="Reservatório 1",
                               descricao="Vazamento de água em conexão do reservatório, corrigido no mesmo dia.",
                               gravidade="leve", dias=25, prazo=None,
                               tratamento=("Conexão trocada e teste de estanqueidade feito pela contratada.", "resolvida"))]),
    ]


def _usuario(con, email):
    return con.execute("select * from usuarios where email=%s", (email,)).fetchone()


def _criar_usuarios(con):
    """O administrador é o primeiro acesso (gravado direto, pois ainda não há quem o crie); os demais pelo serviço."""
    nome, email, perfil = ACESSOS[0]
    adm_id = con.execute("insert into usuarios (nome,email,perfil,senha_hash) values (%s,%s,%s,%s) returning id",
                         (nome, email, perfil, seguranca.hash_senha(SENHA_DEMO))).fetchone()["id"]
    auditar(con, None, "usuario_salvo", "usuario", adm_id, depois={"perfil": perfil, "demonstracao": True})
    admin = con.execute("select * from usuarios where id=%s", (adm_id,)).fetchone()
    for nome, email, perfil in ACESSOS[1:]:
        servicos.salvar_usuario(con, admin, nome, email, perfil, senha=SENHA_DEMO)


def _checklist(con, tecnico, cid, comp, estado, problema=None):
    kid = checklists.abrir(con, cid, comp)
    if estado == "aberto":
        return
    itens = con.execute("select id from checklist_itens where checklist_id=%s order by ordem", (kid,)).fetchall()
    if estado == "parcial":
        for it in itens[:3]:
            servicos.responder_item(con, tecnico, it["id"], "conforme")
        return
    for n, it in enumerate(itens):
        if problema and n == 1:
            servicos.responder_item(con, tecnico, it["id"], "problema", observacao=problema)
        else:
            servicos.responder_item(con, tecnico, it["id"], "conforme")
    servicos.concluir_checklist(con, tecnico, kid)


def _semear_contrato(con, ctx, s, i):
    hoje, secao = ctx["hoje"], ctx["secao"]
    d = lambda n: hoje + timedelta(days=n)
    fim_final = s.get("fim_final", s["fim"])
    t = ctx["tecnicos"][s["tecnico"]]

    # Cadastro: sem data de assinatura e sem garantia exigida, para não gerar alertas transitórios.
    cid = servicos.salvar_contrato(con, secao, dict(
        numero=s["numero"], ano=hoje.year, objeto=s["objeto"], tipo=s["tipo"], contratada_nome=s["contratada"],
        contratada_cnpj=cnpj_com_dv(s["base"]), orgao_cnpj=ctx["orgao"], processo_sei=f"SEI-FICTICIO-{s['numero']}/{hoje.year}",
        valor_global=s["valor_global"], valor_mensal=s.get("valor_mensal"), vigencia_inicio=s["inicio"],
        vigencia_fim=s["fim"], essencial=s.get("essencial", False), saldo_empenho=s.get("saldo"),
        saldo_data=s.get("saldo_data"), imr_teto_pct=s.get("imr_teto")))

    inicio = d(-365)
    portaria = f"{i:03d}/{hoje.year} (fictícia)"
    servicos.designar(con, secao, cid, ctx["gestor"]["id"], "gestor", portaria, inicio)
    if s.get("decisao"):
        # Decidida antes de gravar o fim final da vigência: assim a regra nunca vê o contrato sem decisão.
        decisao, justificativa = s["decisao"]
        servicos.decidir_vigencia(con, ctx["gestor"], cid, decisao, justificativa)

    # Campos que a consulta ao PNCP e a importação preencheriam (aqui simulados). O fim da vigência de
    # um contrato prorrogado é gravado já com o valor final, para não criar alertas transitórios.
    localizado = not s.get("pncp_nao")
    planilha = s.get("planilha_valor")
    con.execute(
        "update contratos set data_assinatura=%s, garantia_exigida=%s, vigencia_fim=%s, pncp_situacao=%s,"
        " pncp_controle=%s, pncp_valor_global=%s, pncp_vigencia_fim=%s, pncp_verificado_em=now(),"
        " planilha_valor_global=%s, planilha_vigencia_fim=%s, planilha_importada_em=%s where id=%s",
        (s["assinatura"], s.get("garantia") is not None, fim_final,
         "localizado" if localizado else "nao_localizado",
         f"{ctx['orgao']}-1-{i:06d}/{hoje.year}" if localizado else None,
         s.get("pncp_valor", s["valor_global"]) if localizado else None,
         fim_final if localizado else None,
         planilha, s["fim"] if planilha else None, ctx["agora"] if planilha else None, cid))

    if localizado:
        con.execute("update contratos set unidade_codigo='999001',compras_situacao='localizado',compras_valor_global=%s,"
                    "compras_vigencia_fim=%s,compras_verificado_em=now(),compras_empenhos=%s where id=%s",
                    (s["valor_global"], fim_final,
                     Jsonb([{"numero": f"{hoje.year}NE{i:06d}", "emissao": str(s["assinatura"])}]), cid))

    if s.get("garantia"):
        tipo, valor, validade = s["garantia"]
        servicos.salvar_garantia(con, secao, cid, tipo, valor, validade, "Apólice fictícia")
    for tipo, validade in s.get("certidoes", []):
        servicos.salvar_certidao(con, secao, cid, tipo, validade, "Consulta fictícia")

    servicos.designar(con, secao, cid, t["id"], "fiscal_tecnico", portaria, inicio)
    servicos.designar(con, secao, cid, ctx["administrativo"]["id"], "fiscal_administrativo", portaria, inicio)
    if s.get("setorial"):
        servicos.designar(con, secao, cid, ctx["setorial"]["id"], "fiscal_setorial", portaria, inicio)

    for codigo, desc, unidade, modo, fator, tol, teto, clausula in s.get("indicadores", []):
        servicos.salvar_indicador(con, secao, cid, codigo, desc, unidade, modo, fator, clausula,
                                  tolerancia=tol, teto_pct=teto)
    for codigo, qtd, desc in s.get("fatos", []):
        iid = con.execute("select id from indicadores where contrato_id=%s and codigo=%s", (cid, codigo)).fetchone()["id"]
        servicos.lancar_fato(con, t, cid, iid, _mes(hoje, -1), Decimal(qtd), desc)

    for meses in (-2, -1, 0):
        estado = s.get("checklists", {}).get(meses)
        if estado:
            _checklist(con, t, cid, _mes(hoje, meses), estado, s.get("problema") if meses == -1 else None)

    for o in s.get("ocorrencias", []):
        oid = servicos.registrar_ocorrencia(
            con, t, cid, o["tipo"], o["local"], o["descricao"], o["gravidade"],
            ctx["agora"] - timedelta(days=o["dias"]),
            d(o["prazo"]) if o.get("prazo") is not None else None, o.get("preposto"))
        if o.get("tratamento"):
            texto, status = o["tratamento"]
            servicos.tratar_ocorrencia(con, t, oid, texto, status)
        if o.get("parada"):
            con.execute("update ocorrencias set ultima_movimentacao=now() - make_interval(days => %s) where id=%s",
                        (o["parada"], oid))

    return cid


def _avisos_secaae(hoje: date) -> list[tuple[str, str]]:
    """Dois avisos fictícios no formato dos e-mails da SECAAE."""
    a, dia = hoje.year, f"{hoje:%d/%m/%Y}"
    return [
        ("[SECAAE Continuidade] 2 contrato(s) em risco — 1 grave(s)",
         f"Contratos que podem ter a continuidade comprometida ({dia}):\n\n"
         f"Contrato 5/{a} — EMPRESA FICTÍCIA ECHO MANUTENÇÃO LTDA\n"
         "  🔴 🚫 Sanção: Sanção no CEIS: impedimento de licitar (órgão fictício, processo 0000/0000).\n\n"
         f"Contrato 77/{a} — EMPRESA FICTÍCIA ZULU LTDA\n"
         "  🟠 📉 Saldo de empenho: Sem saldo de empenho (pode estar encerrado).\n\nDetalhes na aba Continuidade.\n"),
        ("[SECAAE Contratos] 1 alteração(ões) pendente(s) na planilha",
         f"Ainda não atendidas:\n\n• Contrato 7/{a}: marcar como ENCERRADO — Pessoa Fictícia, {dia}\n"),
    ]


def semear() -> str:
    """Gera a carteira de demonstração. Recusa rodar fora do modo de demonstração ou em banco com contratos."""
    if not config.MODO_DEMONSTRACAO:
        raise RuntimeError("Modo de demonstração desligado. Defina MODO_DEMONSTRACAO=1 para gerar dados fictícios.")
    db.preparar()
    with db.transacao() as con:
        if con.execute("select count(*) as n from contratos").fetchone()["n"]:
            raise RuntimeError("Já há contratos no banco. A demonstração só é gerada em banco vazio.")
        _criar_usuarios(con)
        hoje = config.hoje()
        ctx = {
            "hoje": hoje, "agora": config.agora(), "orgao": cnpj_com_dv(BASE_ORGAO),
            "secao": _usuario(con, "contratos@exemplo.invalid"),
            "gestor": _usuario(con, "gestor@exemplo.invalid"),
            "administrativo": _usuario(con, "administrativo@exemplo.invalid"),
            "setorial": _usuario(con, "setorial@exemplo.invalid"),
            "tecnicos": {"alfa": _usuario(con, "tecnico.alfa@exemplo.invalid"),
                         "bravo": _usuario(con, "tecnico.bravo@exemplo.invalid")},
        }
        ids = []
        for i, s in enumerate(_contratos(hoje), 1):
            ids.append(_semear_contrato(con, ctx, s, i))
        for i, (assunto, corpo) in enumerate(_avisos_secaae(hoje)):
            emails.processar(con, f"<demonstracao-{i}@exemplo.invalid>", assunto, corpo, ctx["agora"] - timedelta(hours=2 - i))
        for cid in ids:
            motor.recalcular(con, cid)
        motor.cobrar(con)
    return (f"{len(ids)} contratos fictícios e {len(ACESSOS)} acessos criados. "
            f"Senha de demonstração: {SENHA_DEMO} (e-mails @exemplo.invalid).")


if __name__ == "__main__":
    try:
        print(semear())
    except RuntimeError as e:
        print(e, file=sys.stderr)
        sys.exit(1)
