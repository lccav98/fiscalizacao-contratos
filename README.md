# Fiscalização de contratos — piloto

Sistema web para o fiscal e o gestor de contratos públicos: diz o que olhar, quando e o que registrar, alerta por regra
explícita, cobra e escala sozinho e entrega minutas prontas para revisão. Ateste, decisão e assinatura continuam do
agente designado, fora do sistema (SEI).

## Abrir a demonstração (dados fictícios)

Requer Docker.

```
cp .env.exemplo .env            # troque SENHA_BANCO e SEGREDO_SESSAO
docker compose up -d --build
docker compose exec web python -m app.seed
docker compose exec web python -m app.jobs agora
```

Abra http://localhost:8000. A tela de entrada lista os acessos de demonstração, um por perfil.

## Instalar para uso real

Dados reais só depois da autorização da chefia e da avaliação de segurança e LGPD (seções 6 e 10 da especificação).

1. No `.env`: `MODO_DEMONSTRACAO=0`, `COOKIE_SEGURO=1`, segredos próprios e, se houver, o SMTP do órgão.
2. Publique a porta 8000 atrás de um proxy com HTTPS. O compose só a expõe em `127.0.0.1`.
3. `docker compose exec web python -m app.criar_admin "Nome" email@orgao`; crie os demais usuários em Administração.
4. Entre como Seção de Contratos e importe a planilha (modelo na própria tela). Informe o CNPJ do órgão e a UASG: sem o CNPJ não há conferência no PNCP; sem a UASG, não há no Compras.gov.br e a do PNCP fica lenta.
5. Faça backup diário: `docker compose exec banco pg_dump -U fiscal -Fc fiscal > copia.dump`.

O servidor precisa alcançar `pncp.gov.br`, `dadosabertos.compras.gov.br` e, para os avisos da SECAAE, `imap.gmail.com` na porta 993.

### Avisos da SECAAE por e-mail

1. Na conta Google que recebe os avisos, ative a verificação em duas etapas e crie uma senha de app em
   https://myaccount.google.com/apppasswords. Contas institucionais podem ter esse recurso bloqueado pelo administrador.
2. No `.env`, preencha `SECAAE_IMAP_USUARIO`, `SECAAE_IMAP_SENHA` (a senha de app) e `SECAAE_REMETENTE` (endereço exato de quem envia).
3. `docker compose up -d` e `docker compose exec rotinas python -m app.jobs agora`. O resultado aparece em Painel, Avisos da SECAAE.

A senha de app dá acesso à conta de e-mail inteira; prefira uma caixa só para os avisos. O sistema abre a pasta em modo de leitura,
não marca mensagens como lidas e só abre o corpo de avisos de contratos.

## O que roda sozinho

O serviço `rotinas` executa todo dia, a partir das 5h de Boa Vista: abre os checklists do mês, confere o Compras.gov.br e o PNCP, recalcula as
regras, cobra e escala, redige o relatório mensal, gera o relatório semanal e envia os avisos. Job que falha é tentado de
novo a cada hora, os avisos da SECAAE são lidos de hora em hora e a falha de uma dessas fontes aparece no painel. Falha de consulta nunca vira "não localizado".

## Como os alertas se comportam

- Regras em `app/regras.py`, funções puras sobre dados e data. Limiares ajustáveis em Administração.
- Alerta fecha com providência registrada, ou quando um ato registrado (garantia nova, checklist concluído) elimina a causa.
- Se a causa some sem ato de ninguém, o alerta continua aberto à espera do registro.
- Se a causa persiste 15 dias após a providência, ou piora, o alerta reabre.
- Sem resposta no prazo (5 dias se crítico, 10 se atenção), repete e sobe ao gestor; cinco dias depois, à chefia.
- Aviso da SECAAE só gera alerta quando as outras regras não cobrem o mesmo ponto, e nunca altera o cadastro. Sinal de
  gravidade baixa aparece na ficha, sem alerta. Aviso que não se repete em 30 dias, ou que some do resumo seguinte, deixa de valer.
- A contagem do art. 94 considera só feriados nacionais.

## Limites conhecidos

- A leitura dos avisos da SECAAE depende do formato atual das mensagens. Linha não reconhecida ou total que não bate é
  apontado em Avisos da SECAAE. O servidor de e-mail precisa gravar o resultado do DMARC, como o Gmail faz.
- O Compras.gov.br fornece valor, vigência e números de empenho. Os valores de empenho dessa API não alimentam o saldo: em
  27/12/2026 vários vinham com "a liquidar" negativo. O saldo continua vindo da planilha ou do lançamento manual.
- Minutas por modelo fixo, sem IA. É o que garante que nenhum fato ou fundamento seja inventado.
- A trilha impede alteração e exclusão e encadeia registros por hash. Quem administra o servidor de banco ainda poderia
  reescrever a cadeia inteira; para afastar isso, guarde periodicamente o último hash fora do sistema.

## Desenvolvimento

`CONTRATO_INTERNO.md` descreve os módulos. Testes (PostgreSQL local; cada arquivo usa um banco próprio e o apaga):

```
pip install -r requirements.txt
createdb fiscal_teste; createdb fiscal_docs; createdb fiscal_integra; createdb fiscal_compras; createdb fiscal_emails    # dono: fiscal / senha: fiscal
for t in nucleo documentos integracoes compras emails; do python -m pytest testes/test_$t.py -q; done
```
