"""Motor de regras determinístico. Funções puras: recebem dados e data, devolvem achados.

Nenhuma regra consulta banco, rede ou modelo de IA, para que cada alerta possa ser
reproduzido e conferido.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

SECAO, GESTOR = "secao_contratos", "gestor"
TECNICO, ADMINISTRATIVO = "fiscal_tecnico", "fiscal_administrativo"
CENTAVO = Decimal("0.01")

NOMES_REGRAS = {
    "vigencia": "Vigência", "continuidade": "Continuidade", "garantia": "Garantia", "saldo": "Saldo de empenho",
    "certidao": "Certidões", "pncp": "PNCP", "ocorrencia_parada": "Ocorrência parada",
    "rotina": "Rotina mensal", "divergencia": "Divergência", "secaae": "Aviso da SECAAE",
}


@dataclass(frozen=True)
class Achado:
    regra: str
    chave: str          # identifica a situação; o mesmo problema mantém a mesma chave
    nivel: int          # cresce quando a situação piora
    severidade: str     # atencao | critico
    titulo: str
    evidencia: str
    fonte: str
    acao: str
    papeis: tuple       # o primeiro é o responsável; os demais recebem ciência


def br(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def reais(v) -> str:
    s = f"{Decimal(v):,.2f}"
    return "R$ " + s.replace(",", "_").replace(".", ",").replace("_", ".")


def numero(v) -> str:
    v = Decimal(v)
    s = f"{v:.4f}".rstrip("0").rstrip(".") if v != v.to_integral() else str(int(v))
    return s.replace(".", ",")


def _dias(n: int) -> str:
    return f"{n} dia" if abs(n) == 1 else f"{n} dias"


# ---------- dias úteis (art. 94) ----------

def _pascoa(ano: int) -> date:
    a, b, c = ano % 19, ano // 100, ano % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    mes, dia = divmod(h + m - 7 * n + 114, 31)
    return date(ano, mes, dia + 1)


def feriado_nacional(d: date) -> bool:
    fixos = {(1, 1), (4, 21), (5, 1), (9, 7), (10, 12), (11, 2), (11, 15), (11, 20), (12, 25)}
    return (d.month, d.day) in fixos or d == _pascoa(d.year) - timedelta(days=2)


def somar_dias_uteis(inicio: date, n: int) -> date:
    d = inicio
    while n:
        d += timedelta(days=1)
        if d.weekday() < 5 and not feriado_nacional(d):
            n -= 1
    return d


def limite_pncp(assinatura: date, contratacao_direta: bool) -> date:
    return somar_dias_uteis(assinatura, 10 if contratacao_direta else 20)


# ---------- regras ----------

def vigencia(c, hoje, p):
    dias = (c["vigencia_fim"] - hoje).days
    chave = f"vigencia:{c['vigencia_fim']}"
    if dias < 0:
        yield Achado("vigencia", chave, 5, "critico", "Vigência vencida",
                     f"A vigência terminou em {br(c['vigencia_fim'])}, há {_dias(-dias)}, e o contrato continua ativo "
                     "sem aditivo de prorrogação nem encerramento registrado.",
                     "Cadastro do contrato", "Registrar o aditivo de prorrogação já assinado ou encerrar o contrato. "
                     "Não autorizar execução sem cobertura contratual.", (GESTOR, TECNICO))
        return
    if c["decisao_vigencia"]:
        return
    for nivel, faixa in ((4, 30), (3, 60), (2, 90), (1, 120)):
        if dias <= faixa:
            yield Achado("vigencia", chave, nivel, "critico" if faixa <= 60 else "atencao",
                         f"Vigência termina em {_dias(dias)}",
                         f"Fim da vigência em {br(c['vigencia_fim'])} (faixa de {faixa} dias), sem decisão de "
                         "prorrogar ou encerrar.", "Cadastro do contrato",
                         "Registrar a decisão: prorrogar ou encerrar.", (GESTOR, TECNICO))
            return


def continuidade(c, hoje, p):
    dias = (c["vigencia_fim"] - hoje).days
    if (c["essencial"] and dias <= p["continuidade_dias"] and not c["nova_contratacao_andamento"]
            and c["decisao_vigencia"] != "prorrogar"):
        quando = f"termina em {_dias(dias)}" if dias >= 0 else f"está vencido há {_dias(-dias)}"
        yield Achado("continuidade", f"continuidade:{c['vigencia_fim']}", 2 if dias <= 60 else 1,
                     "critico" if dias <= 60 else "atencao", "Serviço essencial sem sucessor",
                     f"Serviço marcado como essencial {quando} e não há nova contratação em andamento registrada.",
                     "Cadastro do contrato", "Iniciar a nova contratação ou registrar a decisão de prorrogar.",
                     (GESTOR,))


def garantia(c, hoje, p):
    validades = [g["validade"] for g in c["garantias"]]
    acao = "Exigir da contratada a renovação ou o reforço da garantia e registrar a nova validade."
    if not validades:
        if c["garantia_exigida"]:
            yield Achado("garantia", "garantia:ausente", 1, "critico", "Garantia exigida e não registrada",
                         "O contrato exige garantia, mas nenhuma foi registrada.", "Cadastro do contrato",
                         "Localizar o comprovante da garantia e registrar tipo, valor e validade.", (ADMINISTRATIVO,))
        return
    v = max(validades)
    dias = (v - hoje).days
    if dias < 0:
        yield Achado("garantia", f"garantia:{v}", 2, "critico", "Garantia vencida",
                     f"A garantia mais recente venceu em {br(v)}, há {_dias(-dias)}.", "Registro de garantias",
                     acao, (ADMINISTRATIVO,))
    elif dias <= p["garantia_dias"]:
        yield Achado("garantia", f"garantia:{v}", 1, "atencao", f"Garantia vence em {_dias(dias)}",
                     f"Validade da garantia mais recente: {br(v)}.", "Registro de garantias", acao, (ADMINISTRATIVO,))


def autonomia_meses(c) -> Decimal | None:
    if not c["valor_mensal"] or c["saldo_empenho"] is None:
        return None
    return Decimal(c["saldo_empenho"]) / Decimal(c["valor_mensal"])


def saldo(c, hoje, p):
    if not c["valor_mensal"]:
        return
    a = autonomia_meses(c)
    if a is None:
        yield Achado("saldo", "saldo", 1, "atencao", "Saldo de empenho não informado",
                     "Há valor mensal, mas nenhum saldo de empenho registrado; não é possível calcular a autonomia.",
                     "Cadastro do contrato", "Consultar o saldo no SIAFI e registrar.", (GESTOR,))
        return
    if a >= p["saldo_atencao_meses"]:
        return
    critico = a < p["saldo_critico_meses"]
    data = f" em {br(c['saldo_data'])}" if c["saldo_data"] else ""
    yield Achado("saldo", "saldo", 3 if critico else 2, "critico" if critico else "atencao",
                 f"Saldo cobre {numero(a.quantize(Decimal('0.1'), ROUND_DOWN))} {'mês' if a < 2 else 'meses'}",
                 f"Saldo de {reais(c['saldo_empenho'])}{data} dividido por {reais(c['valor_mensal'])} ao mês. Limites: "
                 f"atenção abaixo de {p['saldo_atencao_meses']} meses, crítico abaixo de {p['saldo_critico_meses']}.",
                 "Saldo registrado e valor mensal do contrato", "Solicitar reforço de empenho.", (GESTOR,))


def certidoes(c, hoje, p):
    acao = "Emitir ou exigir da contratada a certidão atualizada e registrar a nova validade."
    for x in c["certidoes"]:
        chave, v = f"certidao:{x['tipo']}:{x['validade'] or 'sem'}", x["validade"]
        if v is None:
            yield Achado("certidao", chave, 1, "atencao", f"{x['tipo']}: sem validade registrada",
                         "A certidão é exigida, mas não tem data de validade no cadastro.", "Registro de certidões",
                         acao, (ADMINISTRATIVO,))
            continue
        dias = (v - hoje).days
        if dias < 0:
            yield Achado("certidao", chave, 3, "critico", f"{x['tipo']}: vencida",
                         f"Venceu em {br(v)}, há {_dias(-dias)}.", "Registro de certidões", acao, (ADMINISTRATIVO,))
        elif dias <= p["certidao_dias"]:
            yield Achado("certidao", chave, 2, "atencao", f"{x['tipo']}: vence em {_dias(dias)}",
                         f"Validade: {br(v)}.", "Registro de certidões", acao, (ADMINISTRATIVO,))


def pncp(c, hoje, p):
    if not c["data_assinatura"]:
        return
    lim = limite_pncp(c["data_assinatura"], c["contratacao_direta"])
    if c["pncp_situacao"] == "nao_verificado":
        yield Achado("pncp", "pncp", 1, "atencao", "Publicação no PNCP ainda não conferida",
                     f"Contrato assinado em {br(c['data_assinatura'])}; a conferência automática ainda não foi concluída.",
                     "Conferência PNCP", "Conferir a publicação no PNCP e registrar o número de controle.", (SECAO,))
    elif c["pncp_situacao"] == "nao_localizado":
        tarde = hoje > lim
        yield Achado("pncp", "pncp", 3 if tarde else 2, "critico" if tarde else "atencao",
                     "Contrato não localizado no PNCP",
                     f"Assinado em {br(c['data_assinatura'])} e não localizado. Prazo de divulgação "
                     f"({'10' if c['contratacao_direta'] else '20'} dias úteis, art. 94 da Lei 14.133/2021): {br(lim)}"
                     f"{', já esgotado' if tarde else ''}. Contagem considera só feriados nacionais.",
                     "Consulta pública ao PNCP", "Publicar no PNCP ou, se já publicado, registrar o número de controle. "
                     "A divulgação é condição de eficácia.", (SECAO,))


def ocorrencias_paradas(c, hoje, p):
    for o in c["ocorrencias"]:
        if o["status"] == "resolvida":
            continue
        parada = (hoje - o["ultima_movimentacao"]).days
        atrasada = bool(o["prazo_correcao"] and o["prazo_correcao"] < hoje)
        if parada > p["ocorrencia_parada_dias"] or atrasada:
            motivos = []
            if parada > p["ocorrencia_parada_dias"]:
                motivos.append(f"sem tratamento há {_dias(parada)}")
            if atrasada:
                motivos.append(f"prazo de correção vencido em {br(o['prazo_correcao'])}")
            yield Achado("ocorrencia_parada", f"ocorrencia:{o['id']}", 2 if atrasada else 1,
                         "critico" if atrasada or o["gravidade"] == "grave" else "atencao",
                         f"Ocorrência {o['protocolo']} parada", f"{o['tipo']}: {' e '.join(motivos)}.",
                         "Registro de ocorrências", "Cobrar a contratada e registrar o tratamento, ou encaminhar ao "
                         "gestor se ultrapassar a competência do fiscal (art. 117, § 2º).", (TECNICO, GESTOR))


def limite_rotina(competencia: date, dia: int) -> date:
    return ((competencia.replace(day=28) + timedelta(days=4)).replace(day=1)).replace(day=dia)


def rotina(c, hoje, p):
    for k in c["checklists"]:
        lim = limite_rotina(k["competencia"], p["rotina_dia_limite"])
        if k["concluido_em"] is None and hoje > lim:
            yield Achado("rotina", f"rotina:{k['competencia']}", 1, "atencao",
                         f"Checklist de {k['competencia']:%m/%Y} não concluído",
                         f"O prazo era {br(lim)}. Itens respondidos: {k['respondidos']} de {k['total']}.",
                         "Rotina mensal", "Concluir o checklist do mês.", (TECNICO,))


def divergencia(c, hoje, p):
    pares = []
    if c["pncp_situacao"] == "localizado":
        pares.append(("pncp", "PNCP", c["pncp_valor_global"], c["pncp_vigencia_fim"]))
    if c["compras_situacao"] == "localizado":
        pares.append(("compras", "Compras.gov.br", c["compras_valor_global"], c["compras_vigencia_fim"]))
    if c["planilha_importada_em"]:
        pares.append(("planilha", "planilha", c["planilha_valor_global"], c["planilha_vigencia_fim"]))
    for cod, nome, valor, fim in pares:
        dif = []
        if valor is not None and Decimal(valor) != Decimal(c["valor_global"]):
            dif.append(f"valor global: cadastro {reais(c['valor_global'])}, {nome} {reais(valor)}")
        if fim is not None and fim != c["vigencia_fim"]:
            dif.append(f"fim da vigência: cadastro {br(c['vigencia_fim'])}, {nome} {br(fim)}")
        if dif:
            yield Achado("divergencia", f"divergencia:{cod}:{valor}:{fim}:{c['valor_global']}:{c['vigencia_fim']}", 1,
                         "atencao", f"Cadastro diverge: {nome}", "; ".join(dif) + ".", f"Cadastro e {nome}",
                         "Conferir no instrumento assinado qual valor está certo e corrigir a fonte errada. "
                         "O sistema não corrige sozinho.", (GESTOR,))


# tipo do sinal: (título, o que fazer, papéis)
AVISOS_SECAAE = {
    "vigencia": ("SECAAE informa outro fim de vigência", "Conferir no instrumento assinado qual data está certa e "
                 "corrigir a fonte errada. O sistema não corrige sozinho.", (GESTOR,)),
    "limite_prorrogacao": ("Limite de prorrogação próximo ou atingido", "Conferir a vigência acumulada e iniciar a nova "
                           "contratação se não couber prorrogar.", (GESTOR,)),
    "garantia": ("SECAAE aponta problema na garantia", "Conferir a apólice e atualizar o registro da garantia.",
                 (ADMINISTRATIVO,)),
    "pncp": ("SECAAE não localizou o contrato no PNCP", "Conferir a publicação e registrar a data de assinatura e o "
             "número de controle.", (SECAO,)),
    "divergencia_fontes": ("Vigência diferente entre as fontes da SECAAE", "Conferir no instrumento assinado e corrigir "
                           "a fonte errada.", (SECAO,)),
    "gestor": ("Gestor diferente entre as fontes", "Conferir a portaria e corrigir a fonte errada.", (SECAO,)),
    "cnpj": ("CNPJ diferente entre as fontes", "Conferir no instrumento assinado e corrigir a fonte errada.", (SECAO,)),
    "razao_social": ("Razão social diferente entre as fontes", "Verificar se houve alteração contratual da empresa e se "
                     "é preciso apostilar.", (SECAO,)),
    "saldo": ("SECAAE aponta saldo de empenho insuficiente", "Consultar o saldo no SIAFI, atualizar o registro e pedir "
              "reforço se for o caso.", (GESTOR,)),
    "sem_fatura": ("Sem fatura registrada", "Verificar se há execução sem faturamento ou fatura não lançada.", (GESTOR,)),
    "glosas": ("Glosas ou multas registradas", "Avaliar a reincidência e registrar a providência.", (GESTOR, TECNICO)),
    "pagamentos": ("Pagamentos abaixo do previsto", "Verificar o motivo e avaliar se o valor contratado ainda é "
                   "necessário.", (GESTOR,)),
    "sancao": ("Contratada com sanção registrada", "Conferir a sanção na fonte oficial e avaliar os efeitos antes de "
               "prorrogar ou aditar.", (SECAO, GESTOR)),
    "alteracao": ("Alteração pendente na planilha", "Fazer a alteração na planilha ou recusar o pedido.", (SECAO,)),
    "empenho": ("Empenho em risco", "Conferir no SIAFI e decidir entre liquidar, reforçar ou anular.", (GESTOR,)),
    "outro": ("Aviso da SECAAE", "Conferir o aviso e registrar a providência.", (GESTOR,)),
}


def secaae(c, hoje, p):
    """Só o que as demais regras não cobrem. Sinal baixo aparece na ficha, sem alerta."""
    vistos = set()
    for s in c["sinais"]:       # do mais recente ao mais antigo
        tipo, item = s["tipo"], (s["tipo"], s["ref"])
        if item in vistos:
            continue
        vistos.add(item)
        if s["gravidade"] == "baixo" or (
                tipo == "vigencia" and s["data"] in (None, c["vigencia_fim"])
                or tipo == "garantia" and any(garantia(c, hoje, p))
                or tipo == "saldo" and any(saldo(c, hoje, p))
                or tipo == "pncp" and (c["pncp_situacao"] == "localizado" or any(pncp(c, hoje, p)))):
            continue
        titulo, acao, papeis = AVISOS_SECAAE[tipo]
        critico = s["gravidade"] == "alto" and tipo not in ("vigencia", "divergencia_fontes", "gestor", "razao_social")
        texto = s["texto"]
        if tipo == "vigencia":
            texto = f"Fim da vigência: cadastro {br(c['vigencia_fim'])}, SECAAE {br(s['data'])}."
        elif tipo == "empenho":
            titulo = f"Empenho {s['ref']} em risco"
        data = s["data"] if tipo in ("vigencia", "garantia", "alteracao") else None
        yield Achado("secaae", ":".join(["secaae", tipo, s["ref"]] + ([str(data)] if data else [])),
                     2 if critico else 1, "critico" if critico else "atencao", titulo, texto,
                     f"E-mail da SECAAE de {br(s['visto_em'])}", acao, papeis)


REGRAS = (vigencia, continuidade, garantia, saldo, certidoes, pncp, ocorrencias_paradas, rotina, divergencia, secaae)


def avaliar(contrato: dict, hoje: date, p: dict) -> list[Achado]:
    if contrato["status"] != "ativo":
        return []
    return [a for regra in REGRAS for a in regra(contrato, hoje, p)]


# ---------- IMR e glosa ----------

def calcular_imr(valor_mensal, teto_pct, indicadores: list[dict], fatos: list[dict]) -> dict:
    """Calcula o ajuste do mês e devolve a memória de cálculo.

    'percentual': desconto por desempenho, sujeito ao teto do indicador e ao teto do contrato.
    'valor_unitario': parcela não executada (ex.: dia de posto descoberto); não entra no teto de desempenho.
    """
    mensal = Decimal(valor_mensal or 0)
    linhas, desempenho, nao_executado = [], Decimal(0), Decimal(0)
    for i in indicadores:
        q = sum((Decimal(f["quantidade"]) for f in fatos if f["indicador_id"] == i["id"]), Decimal(0))
        if not q:
            continue
        exced = max(Decimal(0), q - Decimal(i["tolerancia"]))
        conta = f"{numero(q)} {i['unidade']}"
        if i["tolerancia"]:
            conta += f" − tolerância de {numero(i['tolerancia'])} = {numero(exced)}"
        if i["modo"] == "percentual":
            pct = exced * Decimal(i["fator"])
            conta += f"; × {numero(i['fator'])}% = {numero(pct)}%"
            if i["teto_pct"] is not None and pct > Decimal(i["teto_pct"]):
                pct = Decimal(i["teto_pct"])
                conta += f", limitado a {numero(pct)}%"
            valor = (mensal * pct / 100).quantize(CENTAVO, ROUND_HALF_UP)
            conta += f" de {reais(mensal)}"
            desempenho += valor
        else:
            valor = (exced * Decimal(i["fator"])).quantize(CENTAVO, ROUND_HALF_UP)
            conta += f"; × {reais(i['fator'])}"
            nao_executado += valor
        linhas.append({"codigo": i["codigo"], "descricao": i["descricao"], "clausula": i["clausula"],
                       "conta": conta, "valor": valor})
    obs = []
    if teto_pct is not None:
        teto = (mensal * Decimal(teto_pct) / 100).quantize(CENTAVO, ROUND_HALF_UP)
        if desempenho > teto:
            obs.append(f"Desconto por desempenho de {reais(desempenho)} limitado ao teto do contrato, "
                       f"{numero(teto_pct)}% = {reais(teto)}.")
            desempenho = teto
    total = desempenho + nao_executado
    if total > mensal:
        obs.append("Total limitado ao valor mensal.")
        total = mensal
    return {"linhas": linhas, "desempenho": desempenho, "nao_executado": nao_executado, "total": total,
            "valor_mensal": mensal, "liquido": mensal - total, "observacoes": obs}
