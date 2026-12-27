-- Esquema do piloto. Idempotente: pode ser executado a cada partida.
create table if not exists usuarios (
  id serial primary key,
  nome text not null,
  email text not null unique,
  perfil text not null check (perfil in ('gestor','fiscal_tecnico','fiscal_administrativo','fiscal_setorial',
                                         'secao_contratos','chefia','consulta','admin')),
  senha_hash text not null,
  ativo boolean not null default true,
  falhas_login int not null default 0,
  bloqueado_ate timestamptz
);

create table if not exists contratos (
  id serial primary key,
  numero text not null,
  ano int not null,
  objeto text not null,
  tipo text not null check (tipo in ('mao_de_obra','continuado','fornecimento','escopo')),
  contratada_nome text not null,
  contratada_cnpj text not null,
  orgao_cnpj text,
  processo_sei text,
  valor_global numeric(16,2) not null check (valor_global >= 0),
  valor_mensal numeric(16,2) check (valor_mensal >= 0),
  data_assinatura date,
  vigencia_inicio date not null,
  vigencia_fim date not null,
  contratacao_direta boolean not null default false,
  essencial boolean not null default false,
  nova_contratacao_andamento boolean not null default false,
  garantia_exigida boolean not null default false,
  decisao_vigencia text check (decisao_vigencia in ('prorrogar','encerrar')),
  decisao_justificativa text,
  decisao_em date,
  saldo_empenho numeric(16,2),
  saldo_data date,
  imr_teto_pct numeric(6,3),
  pncp_situacao text not null default 'nao_verificado'
    check (pncp_situacao in ('nao_verificado','localizado','nao_localizado')),
  pncp_controle text,
  pncp_valor_global numeric(16,2),
  pncp_vigencia_fim date,
  pncp_verificado_em timestamptz,
  planilha_valor_global numeric(16,2),
  planilha_vigencia_fim date,
  planilha_importada_em timestamptz,
  status text not null default 'ativo' check (status in ('ativo','encerrado')),
  criado_em timestamptz not null default now(),
  unique (numero, ano, contratada_cnpj),
  check (vigencia_fim >= vigencia_inicio)
);

-- código da unidade compradora (UASG): restringe a consulta ao PNCP à unidade do contrato
alter table contratos add column if not exists unidade_codigo text;
alter table contratos
  add column if not exists orgao_codigo text,
  add column if not exists compras_situacao text not null default 'nao_verificado'
    check (compras_situacao in ('nao_verificado','localizado','nao_localizado')),
  add column if not exists compras_controle_pncp text,
  add column if not exists compras_valor_global numeric(16,2),
  add column if not exists compras_vigencia_fim date,
  add column if not exists compras_empenhos jsonb not null default '[]',
  add column if not exists compras_verificado_em timestamptz;

create table if not exists designacoes (
  id serial primary key,
  contrato_id int not null references contratos,
  usuario_id int not null references usuarios,
  papel text not null check (papel in ('gestor','fiscal_tecnico','fiscal_administrativo','fiscal_setorial')),
  portaria text not null,
  inicio date not null,
  fim date
);
create index if not exists designacoes_contrato on designacoes (contrato_id);
create unique index if not exists designacao_vigente on designacoes (contrato_id, usuario_id, papel) where fim is null;

create table if not exists garantias (
  id serial primary key,
  contrato_id int not null references contratos,
  tipo text not null,
  valor numeric(16,2) not null,
  validade date not null,
  referencia text,
  criado_em timestamptz not null default now()
);

create table if not exists certidoes (
  id serial primary key,
  contrato_id int not null references contratos,
  tipo text not null,
  validade date,
  referencia text,
  atualizado_em timestamptz not null default now(),
  unique (contrato_id, tipo)
);

create table if not exists aditivos (
  id serial primary key,
  contrato_id int not null references contratos,
  tipo text not null check (tipo in ('prorrogacao','valor','reajuste','repactuacao','outro')),
  numero text not null,
  data date not null,
  descricao text not null,
  nova_vigencia_fim date,
  novo_valor_global numeric(16,2),
  novo_valor_mensal numeric(16,2),
  criado_em timestamptz not null default now()
);

create table if not exists documentos (
  id serial primary key,
  contrato_id int not null references contratos,
  tipo text not null,
  titulo text not null,
  referencia text not null,
  criado_em timestamptz not null default now()
);

create table if not exists ocorrencias (
  id serial primary key,
  protocolo text not null unique,
  contrato_id int not null references contratos,
  tipo text not null,
  local text not null,
  descricao text not null,
  gravidade text not null check (gravidade in ('leve','media','grave')),
  ocorrida_em timestamptz not null,
  prazo_correcao date,
  preposto_nome text,
  preposto_ciente_em timestamptz,
  status text not null default 'aberta' check (status in ('aberta','em_tratamento','resolvida')),
  criado_por int references usuarios,
  criado_em timestamptz not null default now(),
  ultima_movimentacao timestamptz not null default now()
);

create table if not exists ocorrencia_anexos (
  id serial primary key,
  ocorrencia_id int not null references ocorrencias,
  nome text not null,
  mime text not null,
  sha256 text not null,
  conteudo bytea not null,
  criado_em timestamptz not null default now()
);

create table if not exists ocorrencia_tratamentos (
  id serial primary key,
  ocorrencia_id int not null references ocorrencias,
  texto text not null,
  novo_status text not null,
  autor_id int references usuarios,
  criado_em timestamptz not null default now()
);

create table if not exists checklists (
  id serial primary key,
  contrato_id int not null references contratos,
  competencia date not null,               -- primeiro dia do mes
  iniciado_em timestamptz,
  concluido_em timestamptz,
  concluido_por int references usuarios,
  unique (contrato_id, competencia)
);

create table if not exists checklist_itens (
  id serial primary key,
  checklist_id int not null references checklists,
  ordem int not null,
  codigo text not null,
  verificar text not null,
  onde text not null,
  fotografar text not null,
  registrar text not null,
  resposta text check (resposta in ('conforme','problema','nao_se_aplica')),
  observacao text,
  respondido_por int references usuarios,
  respondido_em timestamptz,
  unique (checklist_id, codigo)
);

create table if not exists indicadores (
  id serial primary key,
  contrato_id int not null references contratos,
  codigo text not null,
  descricao text not null,
  unidade text not null,
  modo text not null check (modo in ('percentual','valor_unitario')),
  fator numeric(14,4) not null check (fator >= 0),
  tolerancia numeric(12,2) not null default 0,
  teto_pct numeric(6,3),
  clausula text not null,
  unique (contrato_id, codigo)
);

create table if not exists imr_fatos (
  id serial primary key,
  contrato_id int not null references contratos,
  indicador_id int not null references indicadores,
  competencia date not null,
  quantidade numeric(12,2) not null check (quantidade > 0),
  descricao text not null,
  ocorrencia_id int references ocorrencias,
  criado_por int references usuarios,
  criado_em timestamptz not null default now(),
  anulado_em timestamptz,
  anulado_motivo text
);

create table if not exists alertas (
  id serial primary key,
  contrato_id int not null references contratos,
  chave text not null,
  regra text not null,
  nivel int not null,                      -- gravidade crescente dentro da mesma regra
  severidade text not null check (severidade in ('atencao','critico')),
  titulo text not null,
  evidencia text not null,
  fonte text not null,
  acao text not null,
  responsavel_id int references usuarios,
  prazo date not null,
  status text not null default 'aberto' check (status in ('aberto','resolvido')),
  escalonamento int not null default 0,    -- 0 responsavel, 1 gestor, 2 chefia
  ciclo int not null default 1,
  aberto_em timestamptz not null default now(),
  ultimo_aviso date,
  condicao_cessou_em date,
  resolvido_em timestamptz,
  resolvido_por int references usuarios,
  providencia text,
  reverificar_em date,
  unique (contrato_id, chave)
);
create index if not exists alertas_status on alertas (status, contrato_id);

create table if not exists alerta_destinatarios (
  alerta_id int not null references alertas,
  usuario_id int not null references usuarios,
  primary key (alerta_id, usuario_id)
);

create table if not exists notificacoes (
  id serial primary key,
  usuario_id int not null references usuarios,
  alerta_id int references alertas,
  assunto text not null,
  corpo text not null,
  criado_em timestamptz not null default now(),
  enviado_em timestamptz,
  erro text
);

create table if not exists minutas (
  id serial primary key,
  contrato_id int not null references contratos,
  tipo text not null check (tipo in ('notificacao','relatorio_mensal','recebimento_provisorio',
                                     'recebimento_definitivo','encaminhamento')),
  titulo text not null,
  texto text not null,
  ocorrencia_id int references ocorrencias,
  competencia date,
  criado_por int references usuarios,
  criado_em timestamptz not null default now(),
  atualizado_em timestamptz not null default now()
);

create table if not exists relatorios (
  id serial primary key,
  tipo text not null,
  referencia date not null,
  pdf bytea not null,
  criado_em timestamptz not null default now(),
  unique (tipo, referencia)
);

create table if not exists emails_secaae (       -- o que já foi lido; o conteúdo da mensagem não é guardado
  mensagem_id text primary key,
  familia text,
  assunto text not null,
  enviado_em timestamptz not null,
  lido_em timestamptz not null default now(),
  sinais int not null default 0,
  problema text
);

create table if not exists sinais_secaae (
  id serial primary key,
  chave text not null unique,
  familia text not null,
  contrato_id int references contratos,      -- nulo: não casou com o cadastro (ver motivo)
  motivo text,
  numero text,
  ano int,
  empresa text not null default '',
  cnpj text not null default '',
  tipo text not null,
  ref text not null default '',
  gravidade text not null check (gravidade in ('alto','medio','baixo')),
  texto text not null,
  data date,
  visto_em date not null,
  ativo boolean not null default true
);
create index if not exists sinais_secaae_contrato on sinais_secaae (contrato_id) where ativo;

create table if not exists parametros (chave text primary key, valor text not null);

create table if not exists execucoes (
  id serial primary key,
  job text not null,
  dia date not null,
  inicio timestamptz not null default now(),
  fim timestamptz,
  ok boolean,
  detalhe text
);

create table if not exists trilha (
  id bigserial primary key,
  em timestamptz not null,
  usuario_id int references usuarios,      -- nulo = sistema
  acao text not null,
  entidade text not null,
  entidade_id text,
  contrato_id int references contratos,
  antes jsonb,
  depois jsonb,
  hash_anterior text not null,
  hash text not null
);
create index if not exists trilha_contrato on trilha (contrato_id, id);

create or replace function trilha_imutavel() returns trigger language plpgsql as $$
begin raise exception 'A trilha de auditoria e imutavel'; end $$;
drop trigger if exists trilha_sem_alteracao on trilha;
create trigger trilha_sem_alteracao before update or delete on trilha
  for each row execute function trilha_imutavel();
drop trigger if exists trilha_sem_truncate on trilha;
create trigger trilha_sem_truncate before truncate on trilha
  for each statement execute function trilha_imutavel();
