# Interfaces internas (para quem desenvolve)

Python 3.13, FastAPI, psycopg 3 (linhas = dict), Jinja2, PostgreSQL. Sem build de front-end, sem CDN.
Identificadores e textos em português do Brasil. Banco: `app/schema.sql`. Leia o arquivo que você for usar, não todos.

- `db.transacao()` context manager → `con`; `db.auditar(...)`; `db.verificar_trilha(con)`.
- `config.hoje()`, `config.agora()` (America/Boa_Vista), `config.parametros(con)`, `config.PADROES`.
- `regras.br(date)`, `regras.reais(v)`, `regras.numero(v)`, `regras.NOMES_REGRAS`, `regras.autonomia_meses(c)`.
- `seguranca.permissoes(con, usuario, contrato_id=None) -> set`; `seguranca.exigir`; `Negado`; `autenticar`; `PERFIS`.
- `servicos.*`: TODAS as gravações. `ValueError` = mensagem para o usuário; `LookupError` = 404; `Negado` = 403.
- `motor.situacao(alertas_abertos) -> vermelho|amarelo|verde`; `motor.carregar(con, id)`.
- `documentos.py`
  - `gerar_minuta(con, contrato_id, tipo, ocorrencia_id=None, competencia=None) -> (titulo, texto)`
  - `minuta_docx(con, minuta_id) -> bytes`
  - `relatorio_semanal_pdf(con, hoje) -> bytes`
  - `linha_do_tempo(con, contrato_id) -> list[dict(em, categoria, titulo, detalhe, autor)]` mais recente primeiro
  - `pacote_zip(con, contrato_id) -> bytes`
  - Marcação do texto da minuta: `# `, `## `, `- `, `**negrito**`, tabelas `| a | b |` (com linha `|---|---|`), parágrafos.
- `checklists.abrir(con, contrato_id, competencia: date) -> int` cria (idempotente) o checklist do mês pelo tipo do contrato.
- `pncp.conferir(con, contrato_id) -> str` consulta a API pública, atualiza só os campos `pncp_*`.
- `compras.conferir(con, contrato_id) -> str` consulta o Compras.gov.br Dados Abertos, atualiza só `compras_*` e `orgao_codigo`.
- `emails.interpretar(assunto, corpo) -> Boletim` (pura); `emails.processar(con, mensagem_id, assunto, corpo, enviado_em) -> set[contrato_id]`;
  `emails.religar(con)`; `emails.coletar(transacao)` lê por IMAP. Grava só `emails_secaae` e `sinais_secaae`.
- `importacao.analisar(con, conteudo: bytes) -> dict(novos, alterados, iguais, erros)`; `importacao.aplicar(con, usuario, conteudo) -> dict(criados, conferidos, erros)`.
- `jobs.rodar(forcar=False)`.
