# API da ENEM API

Como usar a API em um site ou aplicativo: rotas, parâmetros e o que cada resposta traz. A interface
OpenAPI gerada pelo servidor é a referência para parâmetros e formatos: `/docs` e `/openapi.json`. As
questões vêm dos PDFs do INEP, o instituto que elabora o ENEM. Cada instalação importa as provas para o
próprio banco; o [README](../README.md#instalação-e-execução) explica como.

## Base URL e formato

Base local: `http://localhost:8000/api/v1`. Respostas bem-sucedidas usam o envelope:

```json
{
  "data": [],
  "pagination": {"page": 1, "limit": 20, "total": 0, "total_pages": 0,
                 "has_next": false, "has_previous": false},
  "meta": {"api_version": "v1"}
}
```

`pagination` é `null` quando a resposta não é dividida em páginas. `page` começa em 1 e `limit` vai de 1 a
100 (padrão 20). Só não usam o envelope a exportação em JSONL ou CSV e as rotas `GET /health` e
`GET /ready`, que ficam fora de `/api/v1` e dizem se o servidor e o banco respondem: sem banco, `/ready`
devolve 503. Erros usam `error.code`, `error.message` e `error.details`:

| HTTP | `error.code` | Quando |
|---|---|---|
| 400 | `ANSWER_ACCESS_REQUIRED` | Correção de simulado sem `include_answer=true` |
| 401 | `API_KEY_REQUIRED`, `INVALID_API_KEY` | Falta a chave que a rota exige; a chave enviada é inválida, venceu ou foi revogada, mesmo em rota que não exige chave |
| 403 | `FORBIDDEN` | Rota administrativa com chave sem o escopo (a permissão) `admin` |
| 404 | `QUESTION_NOT_FOUND`, `EXAM_NOT_FOUND`... | Não existe item com o id ou o nome enviado |
| 409 | `QUESTION_CANCELLED`, `ANSWER_KEY_UNAVAILABLE` | Resposta a uma questão anulada ou sem gabarito oficial |
| 413 | `BODY_TOO_LARGE` | Corpo da requisição acima de 1 MB |
| 422 | `VALIDATION_ERROR` | Parâmetro ou corpo inválido, como `year` fora de 1998 a 2100 ou texto com o caractere NUL; `details` lista o campo (`field`) e o motivo (`message`) |
| 429 | `RATE_LIMIT_EXCEEDED` | Limite de requisições atingido; o cabeçalho `Retry-After` diz em quantos segundos tentar de novo |
| 500 | `INTERNAL_ERROR` | Falha do servidor; `details.request_id` identifica a requisição nos logs |

Um parâmetro com nome desconhecido é ignorado, sem erro. Um filtro com um valor que não existe, como
`area=quimica`, devolve uma lista vazia. Datas e horas estão em UTC e terminam em `Z`.

Para um site chamar a API pelo navegador, o endereço dele precisa estar em `CORS_ORIGINS`, no arquivo
`.env` de quem a opera. O padrão só tem `http://localhost:3000` e `http://localhost:5173`. O limite de
requisições também fica no `.env`: `RATE_LIMIT_ENABLED` e `RATE_LIMIT_REQUESTS` (100 por minuto no
`.env.example`; sem `.env`, vem ligado com 120). Ele vale por chave ou, sem chave, por IP; em IPv6, por
rede /64, que é o que uma única conexão recebe. Chaves erradas são contadas à parte, por IP: esgotado o
limite, toda requisição com chave vinda desse IP recebe 429.

Toda resposta traz o cabeçalho `X-Request-ID`. Se a requisição já tiver um, de até 100 caracteres
imprimíveis, ele volta igual; senão, o servidor cria um. A resposta a uma requisição com chave traz
`Cache-Control: no-store`, para que um cache no caminho não a entregue a quem não tem chave.

## Questões e filtros

`GET /questions` devolve as questões publicadas: as que cumprem os [requisitos](#revisão-administrativa),
como enunciado legível, cinco alternativas e gabarito oficial. As outras, em geral com `status`
`needs_review` (em revisão), só entram com `include_unpublished=true`. Filtros podem ser combinados:

| Parâmetro | Uso |
|---|---|
| `year`, `years`, `year_from`, `year_to` | Ano exato, lista separada por vírgulas e sem espaços, ou intervalo |
| `area` | `linguagens`, `ciencias-humanas`, `ciencias-natureza` ou `matematica` |
| `discipline` | Slug da disciplina (o nome em minúsculas e sem acento); só encontra questões classificadas |
| `topic` | Assunto: questões marcadas com ele (pelo slug ou por parte do nome) e também as que têm o termo no texto |
| `skill` | Habilidade da matriz de referência, a lista oficial do que o ENEM avalia: código H ou combinação H+C (habilidade e competência), como `H1C1`; só encontra questões classificadas |
| `language` | `pt-BR`, `en` ou `es` |
| `application` | Aplicação, isto é, a rodada da prova: `regular`, `segunda_aplicacao`, `terceira_aplicacao`, `reaplicacao_ppl` (PPL: pessoas privadas de liberdade), `reaplicacao`, `digital` ou `belem_ananindeua_e_marituba`; `GET /questions/facets` lista as existentes com rótulo |
| `exam`, `booklet` | Id da edição, isto é, ano e aplicação (em `GET /exams?year=2024`); chave do caderno, a prova impressa em uma cor (`stable_key`, em `GET /exams/{id}/booklets`) |
| `question_number`, `day` | Número impresso (1 a 250) e dia (1 ou 2), [em qualquer caderno](#onde-a-questão-está-impressa) |
| `cancelled` | Só anuladas ou só não anuladas. Anulada nunca é publicada: combine `cancelled=true` com `include_unpublished=true` |
| `has_image`, `has_source_text` | Tem [figura](#figuras); o texto contém "Disponível em", como a prova credita uma fonte |
| `difficulty` | [Dificuldade observada](#respostas-e-dificuldade-observada): `very_easy`, `easy`, `medium`, `hard` ou `very_hard`. `unknown` devolve as questões sem dificuldade oficial, ou seja, todas |
| `search` | Busca textual em enunciado e alternativas, de 2 a 200 caracteres, sem diferenciar maiúsculas nem acentos |
| `include_unpublished` | Incluir questões não publicadas |
| `page`, `limit`, `sort`, `order` | Paginação e ordenação: `sort` é `year` (padrão), `created_at`, `updated_at` ou `quality` (`data_quality_score`, quase sempre igual entre as publicadas); `order` é `desc` (padrão) ou `asc`. Com `booklet` ou `exam`, as questões do mesmo ano vêm [na ordem da prova](#onde-a-questão-está-impressa) |

```http
GET /api/v1/questions?year=2026&area=matematica&application=regular
GET /api/v1/questions?years=2024,2025&has_image=true&limit=10
GET /api/v1/questions?search=energia%20cin%C3%A9tica&year_from=2015
GET /api/v1/questions?booklet=ENEM-2024-REAPLICACAO_PPL-D2-CD7-AZUL&question_number=153
GET /api/v1/questions/random?area=matematica&limit=10&seed=7
```

Aceitam os mesmos filtros `/questions/count` (total), `/questions/facets` (quantas questões há em cada
ano, área, aplicação, idioma, dificuldade e `status`) e `/questions/random` (sorteio de 1 a 90 questões; a
mesma `seed`, um inteiro de 64 bits, repete o sorteio enquanto a base não mudar).

**Busca.** `search` e `topic` procuram o texto exato, também no meio de uma palavra: `sol` encontra
`solução`, e duas palavras só são encontradas juntas e nessa ordem. `%` e `_` não são curingas. Maiúsculas
e acentos não fazem diferença: `matematica` encontra `Matemática`. `GET /search?q=...` faz a mesma busca e
aceita `year`, `area`, `page`, `limit` e `include_answer`. O resultado vem do ano mais recente para o mais
antigo, não por relevância.

**Classificação.** O importador não classifica questões. Assuntos e habilidades são vínculos feitos por um
curador e [importados à parte](#importação-de-taxonomia-curada); nenhum comando cria disciplinas nem liga
questões a elas. Sem esses dados, `GET /disciplines`, `/topics` e `/skills` devolvem listas vazias, e
`discipline` e `skill` não encontram nada. Há uma H1 em cada área: use `skill` com `area`.

## O que vem em uma questão

Cada questão vem assim, também nas listas. Os valores são reais, de uma prova de 2024; `…` marca um corte,
e faltam duas das quatro ocorrências.

```json
{
  "id": "65c4f93f-b7f1-4b5b-bd2c-0d918a044205",
  "year": 2024, "application": "reaplicacao_ppl", "number": 161, "language": "pt-BR",
  "area": {"id": "b20a67c2-…", "slug": "matematica", "name": "Matemática e suas Tecnologias"},
  "disciplines": [], "topics": [], "skills": [],
  "response_stats": {"respondents": 0, "correct_responses": 0, "correct_percentage": null,
                     "observed_difficulty": null, "source": "platform"},
  "statement": "Uma microempresa pretende fabricar pipas para vender no próximo verão. …",
  "statement_html": null, "statement_markdown": null, "support_text": null,
  "alternatives": [
    {"letter": "A", "text": "58.", "image_url": null}, {"letter": "B", "text": "96.", "image_url": null},
    {"letter": "C", "text": "108.", "image_url": null}, {"letter": "D", "text": "184.", "image_url": null},
    {"letter": "E", "text": "672.", "image_url": null}],
  "assets": [
    {"id": "69c9988c-…", "asset_type": "image",
     "url": "/assets/questions/2024/…/q161-pt-BR-751b81ee8544.png", "mime_type": "image/png",
     "width": 640, "height": 523, "alt_text": null, "alt_text_generated_by_ai": false, "caption": null,
     "source_page": 26, "hash": "751b81ee8544…", "render_note": "colorspace:4"}],
  "cancelled": false,
  "difficulty": {"value": "unknown", "source": null, "confidence": null, "is_official": false},
  "has_image": true, "has_source_text": false,
  "status": "published", "data_quality_score": 0.9, "extraction_confidence": 1.0,
  "occurrences": [
    {"booklet_id": "3fb78e71-…", "booklet_stable_key": "ENEM-2024-REAPLICACAO_PPL-D2-CD5-AMARELO",
     "booklet_color": "amarelo", "day": 2, "number": 161, "page": 26},
    {"booklet_id": "951ddfcb-…", "booklet_stable_key": "ENEM-2024-REAPLICACAO_PPL-D2-CD6-CINZA",
     "booklet_color": "cinza", "day": 2, "number": 176, "page": 29}],
  "source": {
    "organization": "INEP - Instituto Nacional de Estudos e Pesquisas…", "type": "official_pdf",
    "url": "https://download.inep.gov.br/enem/provas_e_gabaritos/2024_PV_reaplicacao_PPL_D2_CD5.pdf",
    "source_page_url": "https://www.gov.br/inep/…/2024", "original_filename": "2024_PV_…_D2_CD5.pdf",
    "document_sha256": "50054a22a230…", "page": 26, "retrieved_at": "2026-08-28T22:12:56.119236Z",
    "is_official": true, "license_note": "Documento público publicado pelo INEP. …",
    "redistributable": false, "text_recovery": null},
  "created_at": "2026-08-28T22:13:09Z", "updated_at": "2026-08-28T22:13:09Z"
}
```

`null` quer dizer que a informação não existe na prova ou não foi importada. O importador nunca preenche
`statement_html`, `statement_markdown`, `support_text`, `alt_text` nem `caption`. `area` é `null` nas
edições anteriores a 2009, que não eram divididas em áreas. `data_quality_score` e `extraction_confidence`
vão de 0 a 1 e dizem se a importação ficou completa, não se a questão é difícil. `GET /questions/{id}`
devolve a questão com qualquer `status`: mostre ao público só as `published`.

### O id

O `id` vale para a base que o criou: outra instalação dá outro `id` à mesma questão. Ele não muda quando o
texto da questão é [corrigido](ENGENHARIA.md#corrigir-o-texto-sem-trocar-o-id). Se uma nova importação lê
outro texto no mesmo lugar do caderno, a questão nova tem outro `id` e responde também pelo antigo.

A base pode ter cópias da mesma questão, uma por cor de caderno. Quando elas são
[juntadas](ENGENHARIA.md#juntar-as-cópias-de-uma-mesma-questão), fica um `id`, e os das outras continuam
valendo em toda rota que recebe um id de questão, no caminho ou no corpo. A resposta traz o `id` atual. O
que fazer com um id guardado:

- Continue a usá-lo. Se a resposta trouxer outro `id`, troque o seu. Dois ids guardados podem ser a mesma
  questão: compare os das respostas.
- `POST /simulations/grade` é a exceção: cada resultado repete o id enviado, para casar com a sua lista.
- Um 404 quer dizer que o id é de outra base ou que a questão foi removida. Para reencontrá-la, guarde
  também o caderno (`booklet_stable_key`), o número e o idioma, e procure com `booklet`, `question_number`
  e `language`.

### Onde a questão está impressa

O INEP imprime a mesma prova em cadernos de cores diferentes, com as questões em outra ordem. A questão é
guardada uma vez, com uma ocorrência por caderno: a do exemplo é a 161 no amarelo, a 176 no cinza, a 153
no azul e a 179 no verde. `occurrences` traz todas, em ordem de dia e de número do caderno.

- `number` e `source` são os da primeira ocorrência que cumpre os filtros `booklet`, `question_number`,
  `day` e `exam`, também em `/questions/random`: com `question_number=176`, a questão do exemplo vem com
  `number` 176 e o PDF do caderno cinza. Sem esses filtros, e em `GET /questions/{id}`, são os da primeira
  de todas.
- `question_number` procura em todos os cadernos. Para uma questão de um caderno certo, junte `booklet`.
- `GET /booklets/{stable_key}/questions` segue a ordem do caderno, e `GET /exams/{id}/questions`, a do dia
  e do número. As questões de língua estrangeira têm o mesmo número em inglês e em espanhol e vêm juntas.

### Figuras

As figuras vêm [como a página as mostra](ENGENHARIA.md#a-figura-é-servida-como-a-página-a-mostra), em
`assets`, na ordem de leitura: de cima para baixo em cada coluna e, lado a lado, da esquerda para a
direita. A API não informa em que ponto do enunciado cada uma entra. Só há as imagens que o PDF guarda
como arquivo: gráficos, mapas e esquemas desenhados com linhas e letras ficam de fora, e uma questão que
cita uma figura pode vir com `has_image` `false`.

Quando a alternativa é uma figura, `text` é `null` e `image_url` traz o endereço. Essa figura também está
em `assets`: para mostrar só as do enunciado, descarte as que têm `url` igual a um `image_url`. Os
endereços são caminhos do servidor, fora de `/api/v1`: `http://localhost:8000/assets/...`. Se as imagens
ficam em um serviço S3, vem o endereço completo, montado com `S3_PUBLIC_BASE_URL`.

`source_page` é a página do caderno de onde a figura saiu, que pode não ser o de `source`. `hash` é o
SHA-256 da imagem original, como saiu do PDF, mesmo quando a servida é outra. `render_note` diz por que a
figura foi refeita, em PNG; `null` quer dizer que a servida tem os bytes originais. Os motivos vêm
separados por vírgula:

| `render_note` | Motivo |
|---|---|
| `format:jpx` | O original é JPEG 2000, que a maioria dos navegadores não mostra |
| `colorspace:4`, `colorspace:Separation`, `colorspace:DeviceN` | As cores estão em tinta de impressão e foram convertidas (`4` é CMYK) |
| `stencil` | O original é um molde, que só diz onde vai tinta. A figura foi recortada da página renderizada |
| `decode-array` | O PDF manda ler os tons de outro jeito, por exemplo invertidos |
| `smask` | A transparência vinha em uma segunda imagem |
| `clip:400x200+520+880` | A página mostra só um recorte de 400×200 pixels, a partir do ponto (520, 880) do original. Dois recortes da mesma folha têm o mesmo `hash` |
| `drawn:flipped` | A página desenha o original virado: `flipped` (de cima para baixo), `mirrored` (da esquerda para a direita), `sideways` (linhas e colunas trocadas) ou uma combinação, como `drawn:sideways-mirrored` |

## Gabaritos

O gabarito não é incluído por padrão. `include_answer=true` pede a resposta oficial em qualquer rota que
devolve questões. No exemplo, isso acrescenta `"correct_answer": "E"`, `"answer_is_official": true`,
`"answer_source_page": 1` e `"answer_source_erratum": null`. Quando `API_KEY_ENABLED=true`, essa operação
exige uma chave válida, de qualquer escopo, no cabeçalho `X-API-Key`; com a configuração desligada, é
pública. Quem opera a API cria a chave com o comando [`issue-key`](../README.md#o-importador).

`correct_answer` é `null` em questão anulada ou sem gabarito oficial. `answer_source_page` é a página no
PDF do gabarito, cujo endereço a API não dá. As cinco questões de língua estrangeira (91 a 95 de 2010 a
2016, 1 a 5 a partir de 2017) são registros distintos em inglês e em espanhol, com gabaritos separados.

`answer_source_erratum` é `null` quando o gabarito veio do link que a página do INEP publica para o
caderno. Quando a página traz o link do gabarito de outro caderno e a
[errata do catálogo](ENGENHARIA.md#errata-do-catálogo) indica o arquivo certo, o campo traz
`published_url` (o link da página), `corrected_url` (o arquivo oficial usado, com hash fixado) e `reason`.

## Respostas e dificuldade observada

`POST /questions/{id}/responses` recebe `{"selected_answer": "C", "participant_id": "<uuid>"}`: a
alternativa e um UUID aleatório, que o seu site cria e guarda no navegador. A resposta traz o acerto
(`is_correct`) e os totais da questão. Com `API_KEY_ENABLED=true`, a rota exige chave, porque dizer se a
letra está certa revela o gabarito.

O servidor armazena somente o SHA-256 do UUID e mantém uma resposta atual por identificador e questão. O
identificador é pseudônimo, não uma conta nem uma garantia de anonimato. Taxa de acerto e dificuldade
derivam exclusivamente das respostas registradas nesta instalação: não são microdados do ENEM nem
parâmetros da TRI, o método da nota oficial, e não devem ser apresentadas como estatística do INEP.
`correct_responses`, `correct_percentage` e `observed_difficulty` seguem o gabarito atual: se ele é
corrigido, as respostas já dadas são recontadas. Em questão anulada ou sem gabarito, valem `0`, `null` e
`null`.

`observed_difficulty` só aparece a partir de 20 respostas únicas por questão: `very_hard` abaixo de 25% de
acerto, `hard` abaixo de 40%, `medium` abaixo de 60%, `easy` abaixo de 75% e `very_easy` daí para cima.

## Relatos, proveniência e catálogo

- `POST /questions/{id}/reports`: relata um problema. `category` é `statement`, `alternatives`, `answer`,
  `image`, `source` ou `other`; `description` tem de 5 a 2.000 caracteres.
- `GET /questions/{id}/source`: PDF, hash, página e, em `meta.chain`, a cadeia de proveniência, da questão
  ao documento. `text_recovery` vale `"glyph-names"` quando o texto foi lido pelos
  [nomes dos glifos](ENGENHARIA.md#fontes-sem-mapa-de-caracteres-recuperar-pelo-nome-do-glifo-com-travas),
  os desenhos das letras (PDF sem mapa de caracteres), e `null` quando veio direto da camada de texto.
- Catálogo: `GET /years`, `/exams`, `/areas`, `/disciplines`, `/topics` e `/skills`. Um item:
  `/exams/{id}`, `/areas/{slug}`, `/disciplines/{slug}` e `/skills/{code}`. Cadernos de uma edição:
  `/exams/{id}/booklets`. Assuntos de uma disciplina: `/disciplines/{slug}/topics`.
- Questões publicadas de um item: `GET /exams/{id}/questions`, `/areas/{slug}/questions`,
  `/disciplines/{slug}/questions`, `/topics/{slug}/questions` e `/booklets/{stable_key}/questions`.
- Contagens da base, com todos os `status`: `GET /stats`, `/stats/years`, `/stats/areas` e `/dataset`.

**Simulados.** `POST /simulations` sorteia questões publicadas. Todos os campos são opcionais; além
destes, há `disciplines` e `exclude_ids`. Cada lista aceita até 50 itens, e `exclude_ids`, até 5.000:

```json
{"questions": 45, "areas": ["matematica"], "years": [2023, 2024], "languages": ["pt-BR", "en"], "seed": 7}
```

- `questions` vai de 1 a 180 (padrão 45). `returned` é menor que `requested` quando há poucas questões.
- Com mais de uma área, cada uma recebe a mesma parte das vagas; as que faltam em uma área passam para as
  outras.
- Sem `languages`, o sorteio mistura as questões de inglês e de espanhol.
- A mesma `seed`, com os mesmos filtros e a mesma base, repete o sorteio. A resposta traz a usada.
- O gabarito só vem com `include_answer=true` na URL.

`POST /simulations/grade?include_answer=true` corrige de 1 a 180 respostas,
`{"answers": [{"question_id": "...", "selected_answer": "E"}]}`, e devolve somente os resultados, sem
gravar nada. Exige chave se `API_KEY_ENABLED=true`. Resposta em branco (`null`) conta como errada; questão
anulada ou sem gabarito volta com `is_correct: null`. Um id desconhecido devolve 404 para a chamada toda.

**Exportação.** `GET /export/questions` só inclui questões de PDFs marcados como redistribuíveis, e o
importador não marca nenhum, porque as provas citam obras de terceiros. A exportação vem vazia até que
quem opera a API confira os direitos e marque os documentos no banco (`source_documents.redistributable`);
não há rota nem comando para isso. `format` é `jsonl` (padrão, uma questão por linha), `json` ou `csv`,
que traz só `id`, `year`, `number`, `language`, `statement`, `cancelled` e `status`. Aceita `year`,
`area`, `include_answer` e `limit` de 1 a 10.000 (padrão 1.000). No limite de requisições, conta uma a
cada 100 questões exportadas, como se fossem lidas página a página.

## Revisão administrativa

Todas as rotas abaixo exigem uma chave com o escopo `admin` no cabeçalho `X-API-Key`.

- `GET /admin/reviews?status=needs_review&year=2026`: fila paginada com conteúdo, gabarito oficial,
  proveniência, número de relatos e sinalizadores de qualidade (`flags`). `review_reasons` lista os
  códigos de bloqueio gravados pelo importador, explicados abaixo. `status=all` também mostra questões
  publicadas com metadados faltantes.
- `POST /admin/reviews/{id}`: `decision` é `publish`, `reject` ou `reopen`, com uma `note` de 5 a 2.000
  caracteres. É possível corrigir área, enunciado, alternativas e gabarito na mesma operação. Toda decisão
  grava a versão anterior e um registro de auditoria.
- `GET /admin/reports?status=open` e `PATCH /admin/reports/{id}`: modera relatos (`investigating`,
  `resolved` ou `dismissed`). Resolver ou descartar requer `resolution_note`.

`ANSWER_CONFLICT` significa que os gabaritos oficiais de duas cores dão letras diferentes para a mesma
questão. `MIXED_ALTERNATIVES`: umas alternativas são texto e outras são figura. `UNDECODABLE_STATEMENT` e
`UNDECODABLE_ALTERNATIVE`: o texto tem ao menos um caractere ilegível; `UNDECODABLE_TEXT` é o mesmo,
achado em uma questão já publicada pelo comando `quarantine-published`. `NOT_FOUND_IN_BOOKLET`: o caderno,
importado de novo, não traz mais a questão, mantida porque tem histórico.

Uma questão só pode ser publicada se não for anulada e tiver área (a partir de 2009), enunciado legível,
cinco alternativas legíveis, com texto ou figura, gabarito oficial em PDF com hash válido, sem conflito
entre cadernos, e a prova em PDF com hash válido e número de página. O que falta vem em
`error.details.flags` (HTTP 409, `QUESTION_REVIEW_BLOCKED`), por exemplo `answer_conflict` ou
`alternative_undecodable`. Publicar limpa `review_reasons` e grava no banco quem revisou e quando
(`reviewed_by`, o nome da chave, e `reviewed_at`). Importar o caderno de novo não desfaz uma decisão de
publicar ou rejeitar.

Um gabarito novo ou uma letra corrigida requerem o documento oficial e a página
(`answer_source_document_id` e `answer_source_page`); sem eles, a resposta é 422,
`ANSWER_SOURCE_REQUIRED`. Para resolver um `answer_conflict`, envie `answer_letter` com esses dois campos,
mesmo que a letra não mude. Não se aceita uma sugestão automática como gabarito. Os requisitos detectam
inconsistências, mas não substituem a leitura humana do PDF.

## Importação de taxonomia curada

`python -m importer taxonomy manifest.json --reviewed-by "Nome do curador"` importa competências,
habilidades, assuntos e seus vínculos com questões em uma transação. O manifesto cita páginas do PDF
oficial da matriz de referência. Esse PDF e a disciplina de cada assunto precisam já estar no banco, em
`source_documents` e `disciplines`; nenhum comando os cadastra.

```json
{
  "schema_version": 1, "reference_document_id": "<id do PDF oficial da matriz>",
  "competencies": [{"area_slug": "matematica", "code": "C1", "description": "...", "source_page": 12}],
  "skills": [{"area_slug": "matematica", "code": "H1", "competency_code": "C1",
              "description": "...", "source_page": 13}],
  "topics": [{"discipline_slug": "matematica", "slug": "razao-proporcao",
              "name": "Razão e proporção", "source_page": 13}],
  "classifications": [{"question_id": "<id da questão>", "source_document_id": "<id do PDF da prova>",
                       "source_page": 42, "skill_codes": ["H1C1"], "topic_slugs": ["razao-proporcao"]}]
}
```

Cada classificação leva `skill_codes`, `topic_slugs` ou os dois, e cita a página de uma ocorrência da
questão. Os vínculos são tratados como classificação manual verificada, **não** como uma atribuição
oficial do INEP. O importador recusa documento não oficial ou sem hash, e item de outra área.

## Limites dos dados

Os endpoints expõem o que foi efetivamente importado; não garantem que todos os cadernos e questões
estejam completos ou revisados. `GET /years` conta as questões de cada ano e quantas estão publicadas.

- De 1998 a 2008 o INEP não publica gabarito, e as questões ficam em revisão. De 2004 não há questões.
- O texto vem em uma linha só e sem formatação: `m²` aparece como `m2`, e frações, fórmulas e rótulos de
  gráficos saem embaralhados. Duas alternativas podem até ficar iguais. Na dúvida, veja o PDF de `source`.
- O texto que serve a mais de uma questão ("Texto para as questões 117 e 118") não vem em nenhuma delas,
  nem as figuras dele.
- Cópias de uma questão lidas com diferenças no texto continuam separadas, e ela aparece mais de uma vez.
