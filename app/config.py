"""Configuração por variável de ambiente e parâmetros de regra ajustáveis no banco."""
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

BANCO = os.environ.get("DATABASE_URL", "postgresql://fiscal:fiscal@localhost/fiscal")
SEGREDO = os.environ.get("SEGREDO_SESSAO", "")
COOKIE_SEGURO = os.environ.get("COOKIE_SEGURO", "1") == "1"
MODO_DEMONSTRACAO = os.environ.get("MODO_DEMONSTRACAO", "0") == "1"
FUSO = ZoneInfo(os.environ.get("FUSO", "America/Boa_Vista"))
SMTP = {k: os.environ.get(f"SMTP_{k.upper()}", "") for k in ("host", "porta", "usuario", "senha", "remetente")}
SECAAE = {"host": os.environ.get("SECAAE_IMAP_HOST") or "imap.gmail.com", "pasta": os.environ.get("SECAAE_IMAP_PASTA", ""),
          "usuario": os.environ.get("SECAAE_IMAP_USUARIO", ""), "senha": os.environ.get("SECAAE_IMAP_SENHA", ""),
          "remetente": os.environ.get("SECAAE_REMETENTE", "").strip()}

# Prazos e limiares do motor de regras (seção 5.2 da especificação).
PADROES = {
    "continuidade_dias": 120,
    "garantia_dias": 30,
    "saldo_atencao_meses": 3,
    "saldo_critico_meses": 2,
    "certidao_dias": 15,
    "ocorrencia_parada_dias": 7,
    "rotina_dia_limite": 5,        # dia do mês seguinte à competência
    "prazo_critico_dias": 5,       # prazo de resposta a alerta crítico
    "prazo_atencao_dias": 10,
    "escalona_chefia_dias": 5,     # depois do prazo, até subir à chefia
    "reverificacao_dias": 15,      # condição persiste após a providência: reabre
    "secaae_validade_dias": 30,    # aviso da SECAAE que não se repete deixa de valer
    "relatorio_dia_semana": 0,     # 0 = segunda-feira
}


def agora() -> datetime:
    return datetime.now(FUSO)


def hoje() -> date:
    return agora().date()


def parametros(con) -> dict:
    p = dict(PADROES)
    for linha in con.execute("select chave, valor from parametros"):
        if linha["chave"] in p:
            p[linha["chave"]] = int(linha["valor"])
    return p
