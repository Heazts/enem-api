# ENEM API

API REST aberta de **questões, provas e gabaritos do ENEM**, construída a partir dos documentos
oficiais publicados pelo INEP.

Projeto independente. **Sem afiliação** com o INEP, o MEC ou o Governo Federal.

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

Conferência do banco local em **21/12/2026**. Os números são contagens reais,
não uma promessa de cobertura total. Reproduza com `python -m importer stats`
e `python -m importer coverage`.

| Métrica | Valor |
|---|---|
| Questões registradas (todos os status) | **9.972** |
| Questões publicadas | **8.184** |
| Questões em revisão | **1.788** |
| Questões registradas em 2026 | 316 (307 publicadas, 9 em revisão) |
| Cadernos importados | 321 |
| Imagens associadas | 2.873 |
| Documentos oficiais registrados | 611 |
| Anos com questões | 1998–2003 e 2005–2026 |
| Lacuna sem questões | 2004 |
| Tags de tema/habilidade vinculadas | **0** (precisam de curadoria) |

Das questões registradas, 1.109 são cópias: têm o mesmo texto de outra questão da mesma edição, uma
por cor de caderno (ver [Corrigir o texto sem trocar o id](#corrigir-o-texto-sem-trocar-o-id)).

O caderno ENEM 2024, 1º dia, Caderno 1 (Azul), tem 95 questões publicadas e
serve de referência de importação ponta a ponta; isso não significa que os
demais cadernos estejam igualmente completos ou revisados.

> **Por que 95 questões e não 90?** O 1º dia tem 90 questões numeradas, mas o bloco de língua
> estrangeira (questões 01–05) é impresso **duas vezes**: uma versão em inglês e outra em
> espanhol. São 10 questões distintas ocupando 5 números, com **gabaritos diferentes**.
> Ver [Bloco de língua estrangeira](#bloco-de-língua-estrangeira-um-detalhe-que-corrompe-dados).

---

## Por que Python + FastAPI

A decisão foi tomada pelo peso do pipeline de dados, não pela camada HTTP.
Ambas as stacks servem bem uma API REST; a diferença está na ingestão:

- **Extração de PDF com coordenadas e imagens.** PyMuPDF entrega texto com *bounding boxes*,
  imagens embutidas e detecção de camada de texto numa única biblioteca madura. É o núcleo do
  projeto — sem isso não há dados.
- **OCR quando necessário.** O ecossistema (Tesseract, PaddleOCR, docTR) é nativo em Python.
- **NLP e classificação.** Deduplicação por similaridade, embeddings e futura classificação por
  IA vivem no mesmo processo dos dados, sem serviço intermediário.
- **SQLAlchemy 2 + Alembic** cobrem bem um schema normalizado grande e migrações versionadas.

FastAPI dá tipagem Pydantic v2, OpenAPI automático e desempenho adequado. Node/Fastify seria
competitivo na API, mas exigiria um segundo runtime só para o pipeline.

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
        (27 tabelas, proveniência)   (imagens das questões)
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
| `importer/deduplication` | Detecção conservadora de duplicatas |
| `migrations` | Alembic |
| `tests` | Testes unitários, de API, cobertura, performance e integração com PDFs reais |

---

## Instalação e execução

### Local

```bash
git clone <repo>
cd enem-api

python -m venv .venv
source .venv/bin/activate         # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
alembic upgrade head

# Baixa os PDFs oficiais e importa um caderno real
python -m importer import --year 2024 --booklet ENEM-2024-REGULAR-D1-CD1-AZUL

uvicorn app.main:app --reload
```

```bash
curl 'http://localhost:8000/api/v1/questions?year=2024&limit=2'
```

Documentação interativa: <http://localhost:8000/docs> · contrato: `/openapi.json`

### Explorador no navegador

<http://localhost:8000/explorer> — página servida pela própria API (mesma origem, então
não há CORS a configurar e as imagens das questões resolvem sozinhas). Serve para
auditar visualmente o que foi importado:

- filtra por ano, área, idioma, dia, número, presença de imagem e busca no enunciado;
- mostra o enunciado, as figuras, as alternativas (inclusive as que são desenhos) e a
  procedência completa — PDF oficial, página, SHA-256 e em quais cadernos a questão aparece;
- `incluir não publicadas` traz as questões em `needs_review`, que é onde se enxergam
  as falhas de extração;
- o gabarito **não** vem na listagem: só é buscado numa segunda requisição a
  `?include_answer=true`, quando você clica em "ver gabarito";
- a aba **Requisições** registra cada chamada com status e tempo, e mostra o JSON cru.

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

## O importador

```bash
python -m importer discover --year 2024         # descobre documentos nas páginas oficiais
python -m importer discover --all
python -m importer import --year 2024           # importa todos os cadernos do ano
python -m importer import --all
python -m importer import --year 2024 --booklet ENEM-2024-REGULAR-D1-CD1-AZUL
python -m importer validate-database            # checagens de integridade
python -m importer stats                        # números reais do banco
python -m importer audit                        # relatório pós-importação
python -m importer coverage                     # cadernos esperados, importados e lacunas, 1998–2026
python -m importer verify-sources --limit 25    # confere SHA-256 de PDFs locais (sem sair de data/raw)
python -m importer verify-questions             # percorre todas as questões publicadas pela serialização da API
python -m importer quarantine-published         # prévia de publicadas anuladas ou sem área
python -m importer quarantine-published --apply # move essas questões para revisão, com histórico
python -m importer prune-stale-booklets         # prévia de cadernos do banco que saíram do catálogo
python -m importer prune-stale-booklets --apply # remove-os (e o que só existia neles), com auditoria
python -m importer refresh-text                 # prévia de questões cujo texto o extrator hoje lê de outro jeito
python -m importer refresh-text --apply         # corrige o texto mantendo os ids, com auditoria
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
perde sua ocorrência naquele caderno e é removida quando nada mais a referencia — uma questão
compartilhada com outra cor apenas perde essa ocorrência. Sem isso, cada melhoria de extração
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

## Decisões de engenharia que valem registro

### Fontes sem mapa de caracteres: recuperar pelo nome do glifo, com travas

Vários cadernos embutem subsets **Type0 / Identity-H** sem `ToUnicode` e sem tabela `cmap`
própria. Em Identity-H o código do caractere **é** o índice do glifo, então sem tabela para
mapear de volta o extrator devolve índices como se fossem letras:

```
(Use √3 ൌ1,7݁1,7ඥ1,3 )     ← malaiala, siríaco, e  (o espaço na maioria dos subsets)
```

As duas engines falham do mesmo jeito — PyMuPDF emite os codepoints falsos, o poppler emite
`U+FFFD`. Mas o programa da fonte embutida **ainda nomeia os glifos**, e
[`importer/glyph_recovery.py`](importer/glyph_recovery.py) lê o texto de volta por esses nomes:

| Nome do glifo | Como vira caractere |
|---|---|
| Nome padrão (`ccedilla`, `atilde`, `uni00E9`) | Pela Adobe Glyph List |
| Nome numerado (`g68`, `glyph68`, `cid68`) | O número é o índice do glifo na fonte **completa** de onde o subset saiu; a tabela [`importer/data/glyph_reference.json`](importer/data/glyph_reference.json) diz qual caractere ocupa esse índice |
| Fonte CID-keyed | O CID é o índice original |

A tabela de referência não é digitada à mão. O comando `python -m scripts.build_glyph_reference` a
extrai das fontes completas (≥ 900 glifos) que os próprios PDFs oficiais do acervo embutem **com**
`cmap`. Ele registra arquivo e SHA-256 de cada fonte usada, só aceita um índice quando todas as
cópias concordam, e confere que todo glifo numerado com desenho idêntico ao de um glifo de nome
padrão dá o mesmo caractere (`--check`).

As travas:

- **Só o que o PDF não conseguiu decodificar é substituído**, localizado pela origem do glifo na
  página. Blocos sem problema saem byte a byte iguais, e o hash das questões montadas com eles não
  muda.
- **Cada fonte passa por um teste de plausibilidade** (proporção de vogais e de espaços). Uma fonte
  que decodifica em sopa de consoantes é rejeitada, e o texto dela continua barrado.
- **A detecção antiga continua depois da recuperação.** O que ainda for lixo, ou texto com as
  letras deslocadas (`UHSUHVHQWD` = "representa", a ordem de glifos do Mac lida como ASCII), é
  bloqueado por [`importer/text_quality.py`](importer/text_quality.py) com
  `UNDECODABLE_STATEMENT` / `UNDECODABLE_ALTERNATIVE`.
- **A origem fica registrada.** A questão montada com texto recuperado recebe
  `text_recovery = "glyph-names"`, exposto na API junto da proveniência.

Medido sobre as 386 provas do acervo, as questões com texto indecifrável caíram de **4.253 para
158**. Os cadernos de 2021, que tinham ~65% de lixo e nenhum irmão limpo, agora são lidos por
inteiro. O que sobra são, sobretudo, fórmulas em fontes de símbolo (SymbolMT, MT-Extra) sem fonte
completa de referência no acervo, e isso continua barrado.

### Imagem que o PDF manda interpretar não pode ser servida crua

Servir o stream embutido verbatim está errado sempre que o PDF pede interpretação. Quatro casos
ocorrem no acervo, e todos aparecem como defeito visível:

| caso | efeito de servir cru |
|---|---|
| JPEG 2000 | não renderiza fora do Safari |
| CMYK | cores trocadas |
| `/Decode [1 0]` | imagem **invertida**, em negativo |
| SMask | fundo preto no lugar de transparente |

Os quatro são resolvidos renderizando via `Pixmap`. Uma armadilha medida no caminho: **contar
componentes de cor não basta** — `Separation(DeviceCMYK,Black)` reporta `n == 1` e mesmo assim o
MuPDF recusa escrever PNG. O colorspace precisa ser identificado pelo nome.

O `hash` do asset continua sendo o do stream original, e a coluna `render_note` registra **por
que** a imagem foi derivada, para que imagem derivada nunca se passe por bytes originais.

### Três formatos de prova, não um

O layout mudou duas vezes, e um extrator só serve para os três:

| | 1998–2005 | 2006–2008 | 2009+ | Digital 2020–2021 |
|---|---|---|---|---|
| Marcador | número solto (`3`) | `QUESTÃO 3` | `QUESTÃO 3` | `Questão 3 - Linguagens…` |
| Alternativas | `(A) texto` | `A→texto` | `A→texto` | `A→texto` |
| Área | — | cabeçalho em caixa alta | cabeçalho em caixa alta | na linha do marcador |

Os cadernos regulares de 2010 são uma variação do formato 2009+: a letra da alternativa é um
desenho, não texto (ver [Alternativas sem letra](#alternativas-sem-letra-2010)). Os de 2026 usam
espaçamento largo entre letras, e a camada de texto lê `Q U ES T Ã O 05`; marcadores, cabeçalhos de
idioma e de área aceitam essa forma.

O marcador por número solto é perigoso: o número de página também é um número pequeno sozinho.
Ele só entra em ação quando o caderno **não imprime nenhum `QUESTÃO` em lugar nenhum**, e só
aceita valor estritamente consecutivo. Duas relaxações foram testadas e medidas — tolerar uma
lacuna de dois, e permitir semente livre no início — e **as duas destruíram seis das oito edições
antigas**, porque o número de página sequestra a sequência assim que existe folga. Ficou a regra
estrita: 2004 sai com zero questões em vez de 21 mal numeradas.

### Etiqueta de alternativa desenhada duas vezes

Os cadernos de 2022 e 2023 desenham cada etiqueta duas vezes na camada de texto:

```
A→
A→ revolta com a falta de sorte.
```

Ficar com a primeira ocorrência de cada letra guardava a **vazia**, e o pareamento de figuras
então preenchia as cinco com imagem — 679 questões de texto viraram questões cujas alternativas
eram todas diagramas. A regra aplicada é a mesma que o extrator já usava para prosa que abre linha
com "A ": **o bloco real de alternativas é o mais próximo do fim da questão**. O que perde a
disputa volta para o enunciado, em vez de ser descartado.

### Linha do enunciado lida como alternativa A: a fonte e o comando sumiam

"A figura mostra…" abre a alternativa A até o bloco real aparecer. Nesse meio-tempo, a linha de
crédito ("Disponível em: …") parecia rodapé impresso depois da última alternativa, e ela e tudo o
que vinha depois eram descartados — quase sempre o **comando da questão** ("Qual tipo de lâmpada
melhor atende…?"). Quando o bloco real chegava, a falsa alternativa voltava para o enunciado, mas
as linhas descartadas não voltavam.

Agora as linhas descartadas viajam com a alternativa que estava aberta e voltam com ela, exatamente
como impressas (`(A)` numa tabela continua `(A)`; letras que rotulam uma figura continuam lá). Só
são de fato descartadas quando a alternativa é real. Na comparação com o banco anterior, **cerca de
2.800 ocorrências publicadas** recuperaram a fonte e o comando.

### Alternativas sem letra (2010)

Os cadernos regulares de 2010 desenham a letra dentro de um marcador gráfico; a camada de texto
guarda só a tabulação que vinha depois dela:

```
→ dos impactos sociais da modernização da agricultura.
→ da recomposição dos salários do trabalhador rural.
```

Num caderno que **não imprime nenhuma letra** em lugar nenhum, cada linha que começa com tabulação
abre a próxima alternativa, de A a E — a mesma ordem pela qual o gabarito marcado do mesmo ano é
lido. Nesse modo "A maioria das pessoas…" é sempre prosa. Uma questão com mais de cinco dessas
linhas vai para revisão (`AMBIGUOUS_PARSE`), e uma com menos fica com menos de cinco alternativas;
nenhuma das duas recebe letras chutadas.

### Gabarito de 2010: o caderno marcado

Para 2010 o INEP não publica tabela de gabarito: publica o caderno com um anel em volta da
alternativa correta — verde no 1º dia, verde-azulado no 2º. O leitor só aceita uma questão com
exatamente cinco marcadores e um anel centrado em um deles; separa o bloco de língua estrangeira
(impresso duas vezes) pelo cabeçalho "(opção inglês/espanhol)"; e **rejeita o documento inteiro**
se menos de 85% das questões tiverem uma marca inequívoca.

### Gabaritos de cores diferentes que discordam

A mesma questão aparece em todas as cores, com números diferentes, e cada cor tem o seu gabarito.
A letra que o gabarito de cada caderno dá é guardada na própria ocorrência
(`question_occurrences.official_letter`). Se as ocorrências discordam, a questão fica em revisão
com `ANSWER_CONFLICT` — **qualquer que seja a ordem de importação**. Antes, o primeiro gabarito
importado vencia e o conflito ia só para o log; reimportar a primeira cor sozinha chegava a
republicar a questão.

Os motivos de bloqueio de cada questão ficam gravados em `questions.review_reasons` e aparecem na
fila administrativa (`GET /api/v1/admin/reviews`), sem precisar rodar o validador de novo.

Em 20/12/2026 havia 359 questões com `ANSWER_CONFLICT`; todas foram resolvidas na origem, sem
decidir letra nenhuma à mão. As causas, nesta ordem de peso:

- **Gabarito de 2009 é uma tabela de quatro cores.** Um único PDF por dia traz as colunas
  `Gab_Azul Gab_Amarelo Gab_Branco Gab_Rosa`. Lido como fluxo de tokens, ele dava a letra da
  primeira cor a todos os cadernos. O parser agora lê a coluna da cor do caderno
  (`AnswerKeyParser.parse(path, colour=...)`); sem cor, ou com uma cor que a tabela não tem, não lê
  nada.
- **A página do INEP linka o gabarito de outro caderno** em seis casos (ver
  [Errata do catálogo](#errata-do-catálogo)).
- **Uma questão de espanhol lida fora de ordem.** Em 2013, a Q95 fica no alto da coluna direita,
  depois do cabeçalho "Questões de 96 a 135" na leitura; ela era marcada `pt-BR` e recebia a letra
  do **inglês**. O extractor mantém o idioma do bloco para o número que cai na faixa dele e fora da
  faixa do cabeçalho seguinte, e uma questão `pt-BR` só herda uma letra pelo número quando as
  versões de inglês e espanhol coincidem.

### Errata do catálogo

O catálogo é gerado da página anual do INEP, e a página às vezes publica, sob um caderno, o link do
gabarito de outro: o de 2011 sob 2012, o do 1º dia sob o 2º, o do caderno 10 sob o 11. O importador
fazia exatamente o que a fonte dizia. A correção fica em `data/metadata/errata.json`, que a
redescoberta não sobrescreve, e cada entrada:

- só vale **enquanto a página ainda publica exatamente o link errado** registrado; se o INEP mudar
  o link, a entrada é ignorada e o log avisa que ela está obsoleta;
- aponta para um arquivo em `download.inep.gov.br` (outro host é recusado ao carregar);
- fixa o SHA-256: um arquivo diferente no mesmo endereço é recusado na importação;
- registra a evidência de que o arquivo é do caderno — nas seis entradas atuais, as letras
  concordam com os gabaritos oficiais das outras cores em 100% das comparações (de 85 a 279 por
  caderno, zero divergências).

O documento importado guarda essa errata em `source_documents.erratum`, e a resposta com gabarito
informa `answer_source_erratum` (link publicado, link usado e motivo).

### Cadernos que saíram do catálogo

Quando o catálogo muda (uma versão antiga nomeava a segunda aplicação de 2016 de outro jeito), os
cadernos importados com o nome velho ficavam no banco, e suas questões continuavam servidas com uma
proveniência que não corresponde a nenhum documento catalogado. `prune-stale-booklets` lista esses
cadernos; com `--apply` remove as ocorrências deles e as questões que **só** existiam neles, e
grava uma entrada de auditoria por caderno. Questão com histórico (versões de revisão, reportes,
respostas, classificação curada) nunca é apagada automaticamente; um ano sem catálogo legível nunca
é tratado como obsoleto.

### Caderno renomeado é movido, não apagado

A 2ª aplicação de 2016 (dezembro, para quem teve o local de prova ocupado) é escrita "2ª aplicação"
na página do INEP, e a descoberta só reconhecia "segunda aplicação" por extenso. Os oito cadernos
caíam na seção anterior, `regular`, com chaves derivadas do nome do arquivo
(`ENEM-2016-REGULAR-D1-CD1-AZUL-_CN_2016_REG`), que mudavam de uma versão do catálogo para outra.
Agora eles são `segunda_aplicacao`. A marca só separa uma aplicação da regular: dentro de outra seção
(o caderno superampliado de 2019 marcado "2ª Aplicação" na Reaplicação/PPL), vale a seção.

O mesmo erro escondia mais duas aplicações, e a causa era a mesma: um cabeçalho de seção que
nenhum padrão reconhecia era ignorado em silêncio, e os cadernos dele herdavam a seção anterior.

- **2014, "Terceira aplicação"** (cadernos 3 e 6): ia para a Reaplicação/PPL.
- **2025, "Aplicação BELÉM, ANANINDEUA E MARITUBA"** (dez cadernos, provas em outras datas por
  causa da COP30): ia para a aplicação regular. Os cabeçalhos dos cadernos dessa seção terminam em
  "– Aplicação Regular", que é um modelo de texto da página; marcas genéricas assim ("Aplicação
  Regular", "2ª aplicação") só separam um caderno da aplicação regular, e dentro de outra seção vale
  a seção.

As duas agora têm padrão próprio (`terceira_aplicacao`, `belem_ananindeua_e_marituba`). E um
cabeçalho de seção (h2/h3/h4) que menciona "aplicação" e não casa com nada deixa de ser ignorado:
vira uma aplicação própria, com identificador derivado do texto, e a descoberta avisa no stderr.
Para verificar a mudança, a descoberta antiga e a nova rodaram sobre as mesmas 29 páginas: só 2014
e 2025 mudaram.

Reimportar com o nome novo e podar o velho trocaria o id dessas questões (185 em 2016, 185 em 2014, 198 em 2025). Por isso
`rekey-booklets` casa o caderno do banco com o do catálogo pelo **PDF da prova**, move o caderno para
a chave e a aplicação catalogadas (criando o exame, se preciso) e muda `application` das questões
**mantendo os ids**, com uma entrada de auditoria por caderno. Não aplica nada se a mudança fundiria
ou dividiria questões: uma questão também impressa num caderno que fica para trás, ou uma questão com
o mesmo conteúdo já existente na aplicação de destino. `prune-stale-booklets` deixa de apagar cadernos
renomeados e os lista em `renamed_booklets_skipped`.

```bash
python -m importer rekey-booklets           # relatório
python -m importer rekey-booklets --apply   # move, mantendo os ids
```

### Reimportar tem de remover o que ficou para trás

A identidade da questão é o hash do conteúdo, então melhorar o extrator **muda o hash** e a
importação insere uma linha nova em vez de atualizar a antiga. Sem limpeza as duas sobrevivem: uma
das rodadas deixou quatro questões no mesmo número de caderno, duas corretas e duas fantasmas.

Ao final de cada caderno, o que aquele caderno não produz mais perde a ocorrência, e a questão só
é apagada quando nada mais a referencia — a mesma questão em outra cor apenas perde essa
ocorrência.

### Cadernos de acessibilidade não são questões novas

Um caderno `ledor` ou `ampliada` é a mesma prova rediagramada. O layout muda o texto extraído o
bastante para o hash não bater, então cada questão entrava **duas vezes**: 2.221 de 10.608
registros eram duplicatas, e nos anos recentes estavam publicadas. Eles só são importados quando
nada mais cobre aquele dia — verificado que as mesmas 64 combinações (ano, aplicação, dia)
continuam cobertas, com 368 → 264 cadernos.

### Bloco de língua estrangeira: um detalhe que corrompe dados

No 1º dia, as questões 01–05 aparecem duas vezes no caderno — inglês e espanhol — e o gabarito
oficial as publica em **duas colunas**:

```
INGLÊS ESPANHOL
1  C  C
2  A  D     ← diferentes
3  A  D
4  A  D
5  E  A
```

Um parser que lê `(\d+)\s+([A-E])` captura apenas a primeira letra e grava o gabarito de inglês
como se fosse universal — **errado em 4 das 5 questões**. Aqui o extractor detecta os cabeçalhos
`Questões de 01 a 05 (opção inglês|espanhol)` e produz questões distintas; `answer_keys` é
chaveado por `(question_id, language)`; e o parser de gabarito lê a tabela como fluxo de tokens,
derivando a estrutura de uma ou duas colunas **dos dados**, em vez de assumi-la.

### Marcador de questão que engana

Três PDFs trazem um "QUESTÃO N" que não pode ser lido ao pé da letra:

- **PPL 2010, caderno 7:** "Questão 91" é "Questão 9" mais um "1" solto na mesma linha. O 9 ficava fora
  da faixa 91–95, encerrava o bloco de espanhol, e as questões 92–95 viravam português. Os dígitos só
  são juntados quando a faixa impressa no cabeçalho confirma: o número lido está fora dela e o número
  completo está dentro.
- **2022, caderno Amarelo:** há um "QUESTÃO 06" invisível sob a tirinha da questão 05 de inglês. Ela
  era cortada em duas, e a segunda metade foi publicada como questão 6, com a letra da questão 6 (D em
  vez de B). Entre os cabeçalhos de inglês e de espanhol só cabem números da faixa do bloco, então um
  marcador fora dela é ignorado enquanto a questão aberta não tem as cinco alternativas.
- **PPL 2016, caderno 10:** o arquivo contém o caderno inteiro duas vezes, e a capa da segunda cópia
  entrava na alternativa E da questão 90. Uma página de instruções sem marcador de questão encerra a
  questão aberta.

### Identidade da questão não inclui o número

Cada cor de caderno renumera as mesmas questões. Verificado nos cadernos reais de 2024: a questão
do "Amazonês" é a **nº 6 no Azul** e a **nº 9 no Amarelo**, com alternativas byte a byte iguais.
Se o número entrasse no `content_hash`, cada cor viraria uma questão nova e a separação
`question` / `question_occurrence` perderia o sentido.

Ao importar os dois cadernos, o resultado correto é **95 questões e 190 ocorrências** — e não 188
questões, que foi o que a primeira versão produziu antes da correção.

### Conteúdo residual que muda o hash

Créditos bibliográficos, cabeçalhos de área e a seção de redação são impressos entre as questões e,
na ordem de leitura, caem logo após a alternativa E. Colados nela, faziam a mesma questão gerar
hashes diferentes em cada caderno. O extractor reconhece esses padrões e os exclui — mas apenas
**depois** das alternativas, porque `Disponível em:` também ocorre legitimamente dentro do enunciado.

A seção de redação exige cuidado extra: no 1º dia ela fica **no meio** do caderno (página 19),
entre Linguagens e Ciências Humanas. Tratá-la como fim do caderno descarta todas as imagens de
Ciências Humanas; ela é um intervalo a excluir, não um limite final.

### Cabeçalho, rodapé e contracapa não são texto da questão

O ano no alto da página ("... grau de liberdade. 2010") terminava na alternativa E, porque na ordem de
leitura ele vem logo depois da coluna anterior. Quando a questão atravessa a página, ele caía no meio
da frase: "Embora exista em 2013 algum percentual na gordura do peixe". A conferência dos 320 cadernos
mostrou mais do que o ano:

| O que entrava no texto | Onde |
|---|---|
| Ano da edição, no cabeçalho, na contracapa e na folha de rascunho da redação | 2010, 2013–2017 |
| Código de barras com um número ao lado (`2015 *AZUL75SAB17*`) | 2010 PPL, 2014 PPL, 2015, 2020 |
| "Rascunho", o título do espaço em branco sob a questão | 2006–2010 |
| "2ª aplicação", o número do caderno ou o da página, na linha do rodapé | 2019–2021 |
| Números do caderno e do dia, na contracapa | 2020–2026 |

O que decide é a **posição na página**, nunca o valor. Um ano só é descartado se o caderno imprime um
ano naquele mesmo ponto em pelo menos 25% das páginas; o resto, se divide a linha com o código de
barras ou com o rodapé, ou se está numa página que só tem números. "No período de 2001 a 2006" e o
"2014" no eixo de um gráfico continuam onde estavam. Na comparação do extrator antigo com o novo, em
29 mil leituras, só saiu mobília e nenhuma palavra entrou.

Pelo mesmo motivo, o logotipo da folha de rascunho e o da contracapa deixaram de ser figura da última
questão (três casos, todos de 2009).

### Corrigir o texto sem trocar o id

Uma melhoria no extrator muda o texto, o texto muda o `content_hash`, e reimportar cria uma questão
nova e apaga a antiga, com o id que clientes, respostas, relatos e versões de revisão citam. Para esse
caso existe `refresh-text`: ele relê os PDFs, encontra cada questão pelo **lugar em que está impressa**
(caderno, número e idioma, que não dependem do texto) e corrige o texto na mesma linha do banco. A
questão é revalidada, e uma entrada de auditoria guarda o texto antigo e o novo.

```bash
python -m importer refresh-text                # relatório, sem gravar nada
python -m importer refresh-text --year 2013    # só uma edição
python -m importer refresh-text --apply        # corrige, uma transação por edição
```

Rode depois de melhorar o parser e **antes** de reimportar. Ele não toca, e lista em `left_alone`, a
questão que não foi encontrada onde está impressa, a que os cadernos leem de formas diferentes, a que
teve o texto corrigido fora do importador e a que mudou de conjunto de alternativas. Em
`figures_to_pair` ficam as alternativas cujo único texto era mobília: elas são figuras, e só a
importação do caderno as associa às imagens.

Em 21/12/2026 foram corrigidas assim **1.582 questões**, e os 9.972 ids continuaram os mesmos.

O código de barras traz a cor do caderno. Enquanto ele esteve no texto, cada cor tinha a sua cópia da
mesma questão; com o texto limpo, 784 grupos (1.893 questões) ficaram idênticos. O relatório conta
essas cópias em `identical`, mas não as funde, porque fundir abre mão dos ids das cópias.

### Alternativas em figura

Em Matemática e Ciências da Natureza, muitas alternativas são diagramas: a letra é impressa
sozinha ao lado da figura. O extractor reconhece o rótulo isolado, pareia cada letra com a imagem
à sua direita e grava o vínculo em `question_alternatives.asset_id`, exposto como `image_url`.

Duas armadilhas encontradas: o filtro de mobília descartava blocos com menos de 3 caracteres — ou
seja, os próprios rótulos; e as figuras formam uma grade de duas sub-colunas, cuja ordem de leitura
resulta em `D, A, B, E, C`. A ordem autoritativa é a letra impressa, não a posição.

### Formatos que mudam ao longo dos anos

Os cadernos de 2009 usam outra diagramação: o marcador é `Questão` com o número em **linha
separada**, e as alternativas são separadas por **espaço** (`A a poluição da água...`) em vez de
tabulação. O padrão com espaço também casa com prosa comum, então só é aceito quando a letra é a
próxima esperada na sequência A→E. Com isso, 2009 passou de 45 questões (3 publicáveis) para 90
completas, sem alterar o resultado de 2024.

### TLS: corrigir, não desabilitar

`download.inep.gov.br` apresenta certificado válido para `*.inep.gov.br` (emissor
*RNP ICPEdu GR46 OV TLS CA 2025*), mas envia **apenas o certificado folha**, omitindo o
intermediário. Qualquer cliente falha com `unable to get local issuer certificate`.

A saída fácil seria `verify=False`. Em vez disso, o cliente lê a extensão AIA do próprio
certificado, busca o intermediário publicado e monta a cadeia — **mantendo a verificação TLS
ligada**. O host também derruba conexões de forma intermitente, então há retry com backoff.

### Ordem de leitura em duas colunas

O caderno é diagramado em duas colunas com marca d'água, código de barras e rodapé corrido.
Ler blocos na ordem padrão intercala as colunas e corrompe todo enunciado afetado. O parser
atribui coluna pela linha média da página e ordena por `(página, coluna, y)`.

### Alternativas que quebram entre blocos

Uma alternativa frequentemente atravessa a fronteira de dois blocos do PDF, então tratar bloco como
unidade trunca o texto. O extractor trabalha sobre um **fluxo de linhas**: uma alternativa começa em
`<LETRA><TAB>` (ou `<LETRA><espaço>`, nos anos antigos) e segue até a próxima letra ou questão.

### Uma questão ruim não derruba o caderno

Cada questão é persistida dentro de um savepoint. Uma grade de fórmulas impossível de interpretar,
ou uma violação de constraint, marca aquela questão para revisão e o restante do caderno é
importado normalmente — indispensável numa importação de centenas de cadernos.

### Serialização em lote

Serializar uma página de questões buscava área, disciplinas, assuntos e documento-fonte uma vez por
questão: ~5 consultas por item, 256 para uma página de 50. As buscas passaram a ser feitas uma vez
por página, e a contagem ficou constante (11 consultas) independente do tamanho da página. Há teste
de regressão que falha se a contagem voltar a crescer com o número de itens.

### Amostragem aleatória sem `ORDER BY RANDOM()`

`ORDER BY RANDOM()` ordena todo o conjunto. `GET /questions/random` lê apenas os ids que casam
com o filtro e sorteia na aplicação; aceita `seed` para resultados reproduzíveis.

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
`has_table` · `has_equation` · `has_source_text` · `difficulty` · `search` · `page` · `limit` ·
`sort` · `order` · `include_unpublished`

`topic` procura tags existentes e, quando não há correspondência, procura o termo no texto da
questão. `skill` só retorna questões que tenham vínculo de classificação cadastrado.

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

## Modelo de dados

27 tabelas. As centrais:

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
  única vez. `redact()` impede que uma chave completa vá para log.
- **Rate limiting** por chave ou IP, com limite por chave para planos distintos.
- **Endpoints administrativos exigem escopo `admin`** (`require_admin`).
- **Validação de entrada** via Pydantic em todos os parâmetros; erros padronizados.
- **SQL injection**: consultas exclusivamente por SQLAlchemy parametrizado.
- **TLS sempre verificado** na ingestão, com limite de tamanho de download e timeout.
- **CORS configurável**; container roda como usuário não-root.

---

## Testes

```bash
pytest -q          # 160 testes
ruff check app importer tests scripts
alembic upgrade head && alembic check
```

Cobrem: filtros, paginação, envelope, vazamento de gabarito, gabaritos por idioma, proveniência,
erros estruturados, aleatoriedade reprodutível, simulados, validação, deduplicação, hash de API
keys, revogação, e — contra os **PDFs oficiais reais** — a extração completa de um caderno e a
separação inglês/espanhol do gabarito.

Cada defeito encontrado em dados reais virou teste de regressão, entre eles: texto de fonte sem
mapa de caracteres é barrado e texto legítimo com fórmula não é; imagem CMYK vira PNG e é marcada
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

---

## Limitações conhecidas

Registradas com honestidade — são trabalho pendente, não recursos ocultos. Reproduza a situação
por ano com `python -m importer coverage`.

| Área | Situação |
|---|---|
| **Fontes sem mapa de caracteres** | O texto é recuperado pelos nomes dos glifos (ver acima). O que não se recupera — sobretudo fórmulas em fontes de símbolo sem referência no acervo — é **detectado e barrado**, nunca publicado |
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

1. **Fundir as cópias da mesma questão.** 784 grupos (1.893 questões) têm texto idêntico na mesma
   edição, uma cópia por cor de caderno. Os ids das cópias precisam continuar respondendo.
2. **Alternativas iguais entre si.** 62 questões publicadas têm duas ou mais alternativas com o mesmo
   texto, porque gráficos e frações viraram texto corrido. Quem responde não consegue distingui-las.
3. **Rodapé de 1998–2008** ("PROVA 1 — AMARELA — PÁGINA 5") no texto de cerca de 150 questões, todas em
   revisão.
4. **Acoplar OCR** às fórmulas em fontes de símbolo e às páginas sem camada de texto. O resultado
   tem de entrar marcado como transcrição automática, com confiança própria, nunca como leitura
   direta do PDF.
5. Popular a taxonomia de disciplinas/assuntos e classificar questões — sempre com
   `classification_method` e `confidence_score`, nunca como dado oficial.
6. Associar o texto-base compartilhado (`support_text`) às questões que ele serve.
7. FTS do PostgreSQL e busca semântica com pgvector.
8. Painel de revisão com PDF e questão estruturada lado a lado.

---

## Fontes

- INEP — Provas e Gabaritos:
  <https://www.gov.br/inep/pt-br/areas-de-atuacao/avaliacao-e-exames-educacionais/enem/provas-e-gabaritos>

Cada documento importado guarda sua URL, a página de origem, o SHA-256 e a data de coleta.
