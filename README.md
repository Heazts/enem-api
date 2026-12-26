# ENEM API

API REST aberta de **questões, provas e gabaritos do ENEM**, construída a partir dos documentos
oficiais publicados pelo INEP.

Projeto independente. **Sem afiliação** com o INEP, o MEC ou o Governo Federal.

O repositório traz o código, o catálogo dos links oficiais e os testes. **Não traz o banco de questões
nem os PDFs**: cada instalação baixa os cadernos do INEP e monta o próprio banco
(ver [Instalação e execução](#instalação-e-execução)). O uso da API está em [docs/API.md](docs/API.md).

---

## Princípio central: nenhum dado é inventado

Este é o requisito que orienta todo o resto do projeto.

| Regra | Como é garantida no código |
|---|---|
| Nenhuma questão, alternativa ou gabarito é fabricado | Tudo vem de PDFs oficiais baixados e verificados por hash |
| Informação indisponível é `null` | Nunca preenchida com um valor plausível |
| Gabaritos vêm apenas de documentos oficiais | `answer_keys.is_official`, ligado ao `source_document` e à página |
| Link oficial errado é corrigido só com prova | `data/metadata/errata.json`: arquivo no host do INEP, hash fixado, evidência registrada e exposta na API |
| Dado inferido nunca se mistura com dado oficial | Colunas próprias: `classification_method`, `confidence_score`, `difficulty_source` |
| TRI e dificuldade não são estimados e apresentados como oficiais | `irt_*` só é preenchido a partir de fonte verificável |
| Toda questão é rastreável até o PDF | `GET /api/v1/questions/{id}/source` |

---

## Estado atual (verificável)

Conferência do banco local em **22/12/2026**. Os números são contagens reais,
não uma promessa de cobertura total. Reproduza com `python -m importer stats`
e `python -m importer coverage`.

| Métrica | Valor |
|---|---|
| Questões registradas (todos os status) | **8.838** |
| Questões publicadas | **7.217** |
| Questões em revisão | **1.621** |
| Questões registradas em 2026 | 310 (302 publicadas, 8 em revisão) |
| Cadernos importados | 321 (320 com questões) |
| Imagens associadas | 2.327 |
| Documentos oficiais registrados | 609 (1,7 GB) |
| Anos com questões | 1998–2003 e 2005–2026 |
| Lacuna sem questões | 2004 |
| Tags de tema/habilidade vinculadas | **0** (precisam de curadoria) |

Cada questão conta uma vez, seja qual for o número de cores de caderno que a imprimem. As cópias que
existiam foram juntadas em 22/12/2026, e os ids antigos continuam respondendo
(ver [Juntar as cópias](docs/ENGENHARIA.md#juntar-as-cópias-de-uma-mesma-questão)). A cobertura de cada
edição está em `python -m importer coverage`; faltam, por exemplo, gabaritos que o INEP não publica.

O caderno ENEM 2024, 1º dia, Caderno 1 (Azul), tem 95 questões, 94 delas publicadas, e
serve de referência de importação ponta a ponta; isso não significa que os
demais cadernos estejam igualmente completos ou revisados.

> **Por que 95 questões e não 90?** O 1º dia tem 90 questões numeradas, mas o bloco de língua
> estrangeira (questões 01–05) é impresso **duas vezes**: uma versão em inglês e outra em
> espanhol. São 10 questões distintas ocupando 5 números, com **gabaritos diferentes**.
> Ver [Bloco de língua estrangeira](docs/ENGENHARIA.md#bloco-de-língua-estrangeira-um-detalhe-que-corrompe-dados).

---

## Instalação e execução

### Local

Precisa de Python 3.12 ou mais novo.

```bash
git clone https://github.com/Heazts/enem-api.git
cd enem-api

python -m venv .venv
source .venv/bin/activate         # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
alembic upgrade head

# Baixa a prova e o gabarito oficiais de um caderno e os importa
python -m importer import --year 2024 --booklet ENEM-2024-REGULAR-D1-CD1-AZUL

uvicorn app.main:app --reload
```

```bash
curl 'http://localhost:8000/api/v1/questions?year=2024&limit=2'
```

Documentação interativa: <http://localhost:8000/docs> · contrato: `/openapi.json`

### Explorador no navegador

<http://localhost:8000/explorer> — página servida pela própria API (mesma origem, então
não há CORS a configurar e as imagens das questões resolvem sozinhas). Serve para estudar
com as questões e para auditar visualmente o que foi importado. O visual segue o do caderno
de prova, no tema claro ou escuro do sistema (o botão no topo troca).

- **Questões** filtra por área, ano, aplicação, dia, idioma, prova, caderno, número e
  presença de figura, e busca no texto. Acima da lista fica a chamada equivalente à API. Os
  filtros de disciplina, tema, habilidade e dificuldade só aparecem quando a base tem essas
  classificações;
- o filete ao lado do número tem a cor do caderno, e a linha abaixo diz qual é o número da
  questão em cada caderno;
- **Fonte** mostra a procedência completa: PDF oficial, página, SHA-256 e em quais cadernos
  a questão aparece;
- **Incluir não publicadas**, em "Revisão dos dados", traz as questões em `needs_review`,
  que é onde se enxergam as falhas de extração;
- o gabarito **não** vem na listagem: só é buscado numa segunda requisição a
  `?include_answer=true`, quando você clica em "Responder" ou "Ver gabarito";
- **Simulado** sorteia até 90 questões, acompanha o que você marca num cartão-resposta e
  corrige com os gabaritos oficiais;
- **Requisições** registra cada chamada com status e tempo, e mostra o JSON cru.

O código está em [`web/index.html`](web/index.html) — um arquivo, sem build nem dependências.

### Docker

```bash
cp .env.example .env          # preencha API_KEY_PEPPER antes de continuar
docker compose up -d          # PostgreSQL e API (migrações automáticas)
docker compose exec api python -m importer import --year 2024
```

`API_KEY_PEPPER` precisa de um segredo aleatório de pelo menos 32 caracteres; sem ele, o
`docker compose` para com uma mensagem de erro. Para gerar um:

```bash
docker run --rm python:3.12-slim python -c "import secrets; print(secrets.token_urlsafe(48))"
```

As demais opções do `.env` também valem no contêiner, exceto `DATABASE_URL`, que aponta para o
PostgreSQL do próprio compose, e `API_HOST`/`API_PORT`: a API fica sempre em
<http://localhost:8000>. O banco não é publicado fora do Docker. Os PDFs, as figuras e o cache
ficam em volumes; o catálogo (`data/metadata`) vem da imagem, então, depois de atualizar o
repositório, use `docker compose up -d --build`.

---

## API

Base: `/api/v1` · Envelope estável:

```json
{ "data": [], "pagination": { }, "meta": { "api_version": "v1" } }
```

Erros:

```json
{ "error": { "code": "QUESTION_NOT_FOUND", "message": "Question not found", "details": null } }
```

### Endpoints

| Recurso | Endpoint |
|---|---|
| Saúde | `GET /health` · `GET /ready` |
| Questões | `GET /api/v1/questions` |
| Questão | `GET /api/v1/questions/{id}` |
| **Proveniência** | `GET /api/v1/questions/{id}/source` |
| Aleatórias | `GET /api/v1/questions/random` |
| Contagem | `GET /api/v1/questions/count` |
| Facetas | `GET /api/v1/questions/facets` |
| Responder questão | `POST /api/v1/questions/{id}/responses` |
| Relatar erro | `POST /api/v1/questions/{id}/reports` |
| Anos | `GET /api/v1/years` |
| Provas | `GET /api/v1/exams` · `/{id}` · `/{id}/questions` · `/{id}/booklets` |
| Áreas | `GET /api/v1/areas` · `/{slug}` · `/{slug}/questions` |
| Disciplinas | `GET /api/v1/disciplines` · `/{slug}/topics` · `/{slug}/questions` |
| Assuntos | `GET /api/v1/topics` · `/{slug}/questions` |
| Habilidades | `GET /api/v1/skills` · `/{code}` |
| Busca | `GET /api/v1/search?q=...` |
| Estatísticas | `GET /api/v1/stats` · `/stats/years` · `/stats/areas` |
| Dataset | `GET /api/v1/dataset` |
| Simulados | `POST /api/v1/simulations` |
| Exportação | `GET /api/v1/export/questions?format=jsonl` |
| Revisão (admin) | `GET /api/v1/admin/reviews` · `POST /api/v1/admin/reviews/{id}` |
| Moderação (admin) | `GET /api/v1/admin/reports` · `PATCH /api/v1/admin/reports/{id}` |

### Filtros de `/questions`

`year` · `years` · `year_from` · `year_to` · `area` · `discipline` · `topic` · `skill` · `language` ·
`application` · `exam` · `booklet` · `question_number` · `day` · `cancelled` · `has_image` ·
`has_source_text` · `difficulty` · `search` · `page` · `limit` ·
`sort` · `order` · `include_unpublished`

`topic` devolve as questões com a tag e também as que têm o termo no texto. `skill` só retorna questões que tenham vínculo de classificação cadastrado.

```bash
curl 'http://localhost:8000/api/v1/questions?years=2024&area=matematica&has_image=false&limit=10'
```

### Modo sem gabarito (padrão)

A resposta correta **nunca** aparece numa consulta pública — nem em campo oculto, metadados,
ordenação ou id. Só é retornada com `include_answer=true`:

```bash
curl 'http://localhost:8000/api/v1/questions/{id}?include_answer=true' -H 'X-API-Key: enem_live_...'
```

Com `API_KEY_ENABLED=true`, `include_answer=true` exige API key. Há teste dedicado
(`test_answer_never_leaks_in_public_payload`).

### Proveniência

```bash
curl http://localhost:8000/api/v1/questions/{id}/source
```

Retorna organização, URL oficial, nome do arquivo, **SHA-256 do PDF**, página de origem e data de
coleta, além da cadeia `question → occurrence → booklet → document → organization`. O campo
`text_recovery` vale `"glyph-names"` quando o texto foi lido pelos nomes dos glifos da fonte, e
`null` quando veio direto da camada de texto do PDF.

---

## O importador

```bash
python -m importer discover --year 2024         # descobre documentos nas páginas oficiais
python -m importer discover --all
python -m importer import --year 2024           # importa todos os cadernos do ano
python -m importer import --all                 # mais de 300 cadernos: ~1,8 GB e algumas horas
python -m importer import --all --skip-imported # continua uma importação interrompida
python -m importer import --year 2024 --booklet ENEM-2024-REGULAR-D1-CD1-AZUL
python -m importer validate-database            # checagens de integridade
python -m importer stats                        # números reais do banco
python -m importer audit                        # relatório pós-importação
python -m importer coverage                     # cadernos esperados, importados e lacunas, 1998–2026
python -m importer verify-sources --limit 25    # confere SHA-256 de PDFs locais (sem sair de data/raw)
python -m importer verify-questions             # percorre todas as questões publicadas pela serialização da API
python -m importer quarantine-published         # prévia de publicadas anuladas, sem área ou com texto ilegível
python -m importer quarantine-published --apply # move essas questões para revisão, com histórico
python -m importer prune-stale-booklets         # prévia de cadernos do banco que saíram do catálogo
python -m importer prune-stale-booklets --apply # remove-os (e o que só existia neles), com auditoria
python -m importer refresh-text                 # prévia de questões cujo texto o extrator hoje lê de outro jeito
python -m importer refresh-text --apply         # corrige o texto mantendo os ids, com auditoria
python -m importer merge-duplicates             # prévia das cópias de uma mesma questão
python -m importer merge-duplicates --apply     # junta as cópias; os ids antigos continuam respondendo
python -m importer prune-assets                 # prévia dos arquivos de imagem que nenhuma questão usa
python -m importer prune-assets --apply         # apaga esses arquivos
python -m importer taxonomy manifest.json --reviewed-by "Nome do curador"
python -m importer issue-key --name "curadoria local" --scopes admin
```

`taxonomy` aceita somente um manifesto versionado que cite documentos oficiais com hash e páginas.
Os vínculos questão-habilidade/assunto são gravados como revisão manual, com responsável e
evidência; a classificação da questão **não** é marcada como atribuição oficial do INEP. Veja
[a documentação da API](docs/API.md) para a fila administrativa e os requisitos de publicação.
`issue-key` exige um `API_KEY_PEPPER` de pelo menos 32 caracteres, grava somente o hash e exibe
a chave completa uma única vez. Não compartilhe nem registre a saída do terminal.
Antes de aplicar a quarentena, crie um backup com `python -m scripts.backup_database`.
O relatório de `verify-questions` cobre estrutura, serialização, gabarito, procedência e arquivos
locais; ele não substitui a conferência visual e textual contra os PDFs oficiais.

### Backup local

Antes de atualizar o schema ou trocar os dados, crie um snapshot SQLite consistente (inclui o WAL):

```bash
python -m scripts.backup_database
python -m scripts.backup_database --output data/backups/pre-migration.db
```

O comando não sobrescreve backups existentes e valida a cópia com `PRAGMA integrity_check`.
O destino padrão é `data/backups/`; mantenha essa pasta protegida e fora de publicação.

### Idempotência

Rodar a mesma importação duas vezes **não duplica registros**. A identidade de uma questão é o
`content_hash` (SHA-256 do conteúdo normalizado), e cada caderno tem uma `stable_key`.

```
1ª execução: extracted=95 created=95 updated=0  assets=15
2ª execução: extracted=95 created=0  updated=95 assets=0
```

Melhorar o extrator **muda** o `content_hash`, então a reimportação insere a versão nova. A antiga
perde sua ocorrência naquele caderno e, quando nenhum outro a imprime, dá lugar à nova, que herda o
histórico e continua atendendo pelo id antigo. O que uma pessoa aprovou, corrigiu ou rejeitou na
revisão não é desfeito. Sem isso, cada melhoria de extração
deixaria a versão anterior visível na API ao lado da corrigida.

### Pipeline

```
descobrir → baixar → SHA-256 → registrar documento → extrair páginas
→ extrair blocos e imagens → detectar questões → identificar alternativas
→ importar gabarito → associar resposta por idioma → validar → deduplicar → salvar
```

O OCR **não** é aplicado indiscriminadamente: o parser primeiro usa a camada textual do PDF e
reporta em `pages_needing_ocr` apenas as páginas que realmente não têm texto.

---

## Arquitetura

```
                    ┌────────────────────────────────────┐
   INEP (gov.br) ──▶│ discovery  → catálogo por ano      │
                    │ downloader → TLS verificado + hash │
                    └───────────────┬────────────────────┘
                                    ▼
    ┌───────────────────────────────────────────────────────────┐
    │ pipeline de ingestão                                      │
    │  parser PDF (layout, colunas, coordenadas, imagens)       │
    │  extractor de questões (idioma, enunciado, alternativas)  │
    │  parser de gabarito (por idioma)                          │
    │  validator → dedup → persistência idempotente             │
    └───────────────┬───────────────────────────────────────────┘
                    ▼
        PostgreSQL / SQLite          S3 / R2 / MinIO / disco
        (28 tabelas, proveniência)   (imagens das questões)
                    │
                    ▼
        FastAPI /api/v1  ─── OpenAPI em /docs
```

### Camadas

| Diretório | Responsabilidade |
|---|---|
| `app/api/v1` | Rotas versionadas, dependências, paginação, autenticação |
| `app/models` | Schema relacional com proveniência obrigatória |
| `app/schemas` | Contratos Pydantic (público × com gabarito) |
| `app/services` | Filtros, ordenação, amostragem, serialização |
| `app/security` | Emissão e verificação de API keys (apenas hash) |
| `app/core` | Storage plugável (local / S3-compatível) |
| `importer/parsers` | PDF e gabarito |
| `importer/extractors` | Detecção de questões, alternativas e idioma |
| `importer/validators` | Regras de publicação e `data_quality_score` |
| `importer/deduplication` | Detecção conservadora de duplicatas e junção das cópias de uma questão |
| `scripts` | Descoberta dos links no portal do INEP, backup e tabela de glifos |
| `data/metadata` | Catálogo dos cadernos por ano e errata dos links |
| `web` | Explorador servido em `/explorer` |
| `migrations` | Alembic |
| `tests` | Testes unitários, de API, cobertura, performance e integração com PDFs reais |

---

## Modelo de dados

28 tabelas. As centrais:

```
sources ──< source_documents ──┐
                               │ (url, sha256, páginas, licença)
exams ──< exam_booklets ──< question_occurrences >── questions
                                 (número, página, bbox)      │
                                                             ├──< question_alternatives
                                                             ├──< answer_keys (por idioma)
                                                             ├──< question_assets (imagens)
                                                             ├──< question_topics
                                                             ├──< question_skills
                                                             ├──< question_versions
                                                             ├──< question_aliases (ids antigos)
                                                             └──< question_solutions
areas ──< disciplines ──< topics          competencies ──< skills
import_jobs ──< import_errors             users ──< api_keys      audit_logs
```

**`questions` × `question_occurrences`** é a distinção que sustenta o resto: a questão lógica
existe uma vez; sua posição em cada caderno (número, página, coordenadas) é uma ocorrência. O
mesmo item aparece como nº 83 no caderno azul e nº 91 no amarelo sem ser duplicado.

---

## Segurança

- **API keys apenas como hash.** SHA-256 com *pepper* de configuração; o texto puro é exibido uma
  única vez.
- **Rate limiting** ligado por padrão, por chave ou IP (em IPv6, por rede /64), com limite por chave para
  planos distintos. Chaves erradas têm um limite próprio por IP.
- **Corpo de até 1 MB**, contado enquanto chega: um envio maior recebe 413 sem ocupar a memória.
- **Endpoints administrativos exigem escopo `admin`** (`require_admin`).
- **Validação de entrada** via Pydantic em todos os parâmetros; erros padronizados.
- **SQL injection**: consultas exclusivamente por SQLAlchemy parametrizado.
- **Navegador**: o explorador sai com uma `Content-Security-Policy` que só executa os scripts escritos no
  próprio arquivo, então texto vindo dos dados não vira código. Nenhuma página abre dentro de outro site.
- **TLS sempre verificado** na ingestão, com limite de tamanho de download e timeout. O certificado
  intermediário que o servidor do INEP deixa de enviar só é aceito se uma raiz conhecida o assinou.
- **Catálogo**: a ingestão só baixa de `https://download.inep.gov.br` e só grava dentro da pasta de
  downloads. Um arquivo de `data/metadata` alterado para apontar a outro lugar é recusado.
- **CORS configurável**; o contêiner roda como usuário não-root, que só escreve em `data/`.
- **Dependências**: o mínimo de cada uma em `requirements.txt` é uma versão sem falha conhecida (a exceção,
  o Pillow, está anotada lá), e o CI roda `pip-audit`.

---

## Testes

```bash
pip install -r requirements-dev.txt
pytest -q          # 419 testes
ruff check app importer migrations scripts tests
alembic upgrade head && alembic check
```

Os testes que leem PDFs oficiais são pulados enquanto esses cadernos não tiverem sido importados.

Cobrem: filtros, paginação, envelope, vazamento de gabarito, gabaritos por idioma, proveniência,
erros estruturados, aleatoriedade reprodutível, simulados, validação, deduplicação, hash de API
keys, revogação, e — contra os **PDFs oficiais reais** — a extração completa de um caderno e a
separação inglês/espanhol do gabarito.

Cada defeito encontrado em dados reais virou teste de regressão, entre eles: texto de fonte sem
mapa de caracteres é barrado, mesmo que falte um símbolo só; imagem CMYK vira PNG e é marcada
como derivada; o hash do asset não muda quando a imagem é re-renderizada; número de página não
sequestra a numeração das provas antigas; caderno moderno nunca usa o marcador antigo; etiqueta
duplicada mantém o texto e não a vazia; prosa que abre com "A " volta para o enunciado; questão
anulada nunca devolve gabarito; reimportar remove a linha superada sem apagar a questão
compartilhada com outra cor; texto recuperado pelo nome do glifo só substitui o que o PDF não
decodificou; a fonte e o comando da questão voltam junto com a falsa alternativa A; alternativas
sem letra (2010) recebem a letra pela ordem só quando são exatamente cinco; gabaritos de cores
diferentes que discordam bloqueiam a questão em qualquer ordem de importação; o anel verde-azulado
do 2º dia de 2010 é lido por idioma; e a limpeza de cadernos obsoletos nunca apaga questão com
histórico.

Dados sintéticos de teste são marcados como `FAKE TEST DATA` e vivem apenas em fixtures.
As *seeds* do banco contêm somente taxonomia (áreas), nunca questões fictícias.

---

## Licenciamento e direitos autorais

Os documentos são publicados pelo INEP, mas **obras de terceiros citadas nas questões** (charges,
tirinhas, fotografias, textos literários) permanecem sob os direitos de seus autores. O schema
trata isso por documento e por asset:

`redistributable` · `display_allowed` · `download_allowed` · `source_only` · `license_note`

O padrão é conservador: `redistributable=False`, `download_allowed=False`. Créditos presentes nas
provas são preservados no texto extraído. O código é MIT (`LICENSE`); a licença **não** se estende
ao conteúdo das provas.

O importador lê os PDFs com o PyMuPDF, que tem licença própria (AGPL-3.0 ou comercial). Quem distribuir um
pacote ou uma imagem Docker que o inclua precisa cumprir a licença dele também. O servidor da API não o usa.

---

## Limitações conhecidas

Registradas com honestidade — são trabalho pendente, não recursos ocultos. Reproduza a situação
por ano com `python -m importer coverage`.

| Área | Situação |
|---|---|
| **Fontes sem mapa de caracteres** | O texto é recuperado pelos [nomes dos glifos](docs/ENGENHARIA.md#fontes-sem-mapa-de-caracteres-recuperar-pelo-nome-do-glifo-com-travas). O que não se recupera — sobretudo fórmulas em fontes de símbolo sem referência no acervo — é **detectado e barrado**, nunca publicado |
| **Figuras desenhadas em vetor** | O importador guarda as imagens embutidas no PDF. Gráficos, mapas e esquemas feitos de linhas e letras não são imagens e ficam de fora; numa figura mista sobra a imagem, sem os rótulos. Cerca de 540 questões publicadas citam figura, gráfico, mapa ou tabela e não têm imagem (`visual_review_candidates` em `verify-questions`); numa parte delas a tabela está no próprio texto |
| **Leituras diferentes da mesma questão** | Cópias com texto idêntico são juntadas. Quando os cadernos dão textos um pouco diferentes para a mesma questão, ela continua registrada mais de uma vez (cerca de 850 registros) |
| **OCR** | Páginas sem camada textual são **detectadas** (`pages_needing_ocr`), mas nenhum motor está acoplado. Com a recuperação por nome de glifo, o que sobra para OCR são fórmulas em fontes de símbolo e páginas sem texto |
| **Gabaritos ausentes na fonte** | O INEP não publica gabarito para 1998–2008, nem para a reaplicação de 2010, e falta para parte de 2011. A prova regular de 2010 tem gabarito no caderno marcado. Sem gabarito, a questão fica extraída, rastreável e acessível, mas **não publicada** — publicar exigiria inventar a resposta |
| **Gabaritos que discordam** | Quando os gabaritos de duas cores dão letras diferentes para a mesma questão, ela fica em revisão (`ANSWER_CONFLICT`) até alguém decidir qual está certo; a fila administrativa lista o motivo |
| **Área antes de 2009** | As edições de 1998 a 2008 não eram divididas nas quatro áreas. Nelas `area` é `null` por ser o fato, e isso não bloqueia a publicação |
| **ENEM 2004** | O PDF não imprime o primeiro marcador isolado, e a regra estrita de numeração exige sequência consecutiva. Sai com zero questões em vez de sair com numeração errada |
| **ENEM 2000** | 43 das 63 questões extraídas; os marcadores restantes não aparecem isolados na camada de texto |
| **Disciplinas, assuntos, habilidades** | Tabelas, relacionamentos e endpoints existem; no banco conferido, a taxonomia e os vínculos com questões continuam vazios. O filtro de tema também busca texto do enunciado, apoio e alternativas; o filtro de habilidade só encontra classificações vinculadas |
| **Dificuldade oficial e TRI** | A fonte não fornece esses dados para esta base; parâmetros IRT e dificuldade oficial continuam vazios. A interface pode exibir dificuldade observada após 20 respostas pseudônimas nesta plataforma, claramente separada dos dados oficiais |
| **Estatística de acertos por questão** | Conta respostas pseudônimas distintas por navegador nesta plataforma. Não representa participantes do ENEM nem microdados oficiais; não há estatística oficial por item incorporada |
| **Busca semântica / pgvector** | Não implementada. A busca atual é textual (`LIKE`); FTS do PostgreSQL e embeddings são o próximo passo |
| **Interface administrativa** | A fila e a moderação exigem API key com escopo `admin` e estão disponíveis na API/OpenAPI; uma tela visual lado a lado com o PDF ainda não existe |
| **Processamento assíncrono** | A importação roda pela CLI. Não há fila (Celery/Dramatiq) nem workers |
| **`statement_html` / `markdown` / `latex`** | Colunas existem e são retornadas; hoje apenas `statement_plain_text` é preenchido |
| **`support_text`** | O texto-base compartilhado por duas ou mais questões é identificado e removido da alternativa anterior, mas ainda não é associado às questões que ele serve |

### Privacidade e retenção

As respostas de estudo guardam o SHA-256 do identificador aleatório do navegador, não o UUID
original. Isso continua sendo dado pseudônimo e não equivale a anonimato. O projeto não define um
prazo universal de retenção: operadores devem divulgar a finalidade, restringir acesso ao banco e
definir uma rotina de retenção antes da implantação pública. O export e a fila administrativa são
separados; ações administrativas sempre exigem escopo `admin`, enquanto o acesso a gabaritos pode
ser protegido pela configuração `API_KEY_ENABLED`.

---

## Próximos passos sugeridos

1. **Recortar a figura da página renderizada**, em vez de guardar só as imagens embutidas. Traz os
   gráficos e mapas em vetor e devolve os rótulos das figuras mistas. É o defeito que mais atinge quem
   responde às questões.
2. **Comando que compara cada figura guardada com a página de onde ela saiu**, para que um erro de
   extração apareça antes de ir ao ar.
3. **Juntar as leituras diferentes da mesma questão**, com uma comparação que tolere pequenas diferenças
   de texto e só junte o que o gabarito e a posição confirmam.
4. **Alternativas iguais entre si.** 49 questões publicadas têm duas ou mais alternativas com o mesmo
   texto, porque gráficos e frações viraram texto corrido. Quem responde não consegue distingui-las.
5. **Rodapé de 1998–2008** ("PROVA 1 — AMARELA — PÁGINA 5") no texto de 51 questões, todas em
   revisão.
6. **Busca que ignore acentos e use índice** (FTS5 no SQLite, `tsvector` no PostgreSQL). Depois, busca
   semântica com pgvector.
7. **Acoplar OCR** às fórmulas em fontes de símbolo e às páginas sem camada de texto. O resultado
   tem de entrar marcado como transcrição automática, com confiança própria, nunca como leitura
   direta do PDF.
8. Popular a taxonomia de disciplinas/assuntos e classificar questões — sempre com
   `classification_method` e `confidence_score`, nunca como dado oficial.
9. Associar o texto-base compartilhado (`support_text`) às questões que ele serve.
10. Painel de revisão com PDF e questão estruturada lado a lado.

---

## Decisões de engenharia

Os PDFs do INEP têm fontes sem mapa de caracteres, figuras guardadas em negativo, gabaritos com o link
trocado e três formatos de prova. Como o importador lida com cada caso, e o que foi medido, está em
[docs/ENGENHARIA.md](docs/ENGENHARIA.md).

---

## Fontes

- INEP — Provas e Gabaritos:
  <https://www.gov.br/inep/pt-br/areas-de-atuacao/avaliacao-e-exames-educacionais/enem/provas-e-gabaritos>

Cada documento importado guarda sua URL, a página de origem, o SHA-256 e a data de coleta.
