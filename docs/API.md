# API da ENEM API

Documentação dos endpoints atualmente implementados. A interface OpenAPI gerada
pelo servidor é a referência para contratos e parâmetros: `/docs` e
`/openapi.json`.

## Base URL e formato

Base local: `http://localhost:8000/api/v1`.

Respostas bem-sucedidas usam o envelope:

```json
{
  "data": [],
  "pagination": {
    "page": 1,
    "limit": 20,
    "total": 0,
    "total_pages": 0,
    "has_next": false,
    "has_previous": false
  },
  "meta": {"api_version": "v1"}
}
```

Erros usam `error.code`, `error.message` e `error.details`. Parâmetros inválidos
retornam HTTP 422 e `VALIDATION_ERROR`.

## Questões e filtros

`GET /questions` retorna questões publicadas por padrão. Filtros podem ser
combinados:

| Parâmetro | Uso |
|---|---|
| `year`, `years`, `year_from`, `year_to` | Ano exato, lista ou intervalo |
| `area`, `discipline` | Slug da área ou disciplina |
| `topic` | Nome/slug de tag; quando não há tag correspondente, busca no enunciado, texto de apoio e alternativas |
| `skill` | Código H da matriz ou combinação H+C, como `H1C6`; só encontra questões classificadas |
| `language`, `application` | Idioma e aplicação (`regular`, `segunda_aplicacao`, `terceira_aplicacao`, `reaplicacao_ppl`, `reaplicacao`, `digital`, `belem_ananindeua_e_marituba`; `GET /questions/facets` lista as existentes com rótulo) |
| `exam`, `booklet` | ID da edição ou chave estável do caderno |
| `question_number`, `day` | Número impresso e dia |
| `cancelled` | Incluir somente questões anuladas ou não anuladas |
| `has_image`, `has_table`, `has_equation`, `has_source_text` | Presença de recursos |
| `difficulty` | `very_easy`, `easy`, `medium`, `hard`, `very_hard` ou `unknown` |
| `search` | Busca textual em enunciado e alternativas |
| `include_unpublished` | Incluir registros ainda não aprovados para publicação |
| `page`, `limit`, `sort`, `order` | Paginação e ordenação |

Exemplos:

```http
GET /api/v1/questions?year=2026&area=matematica&application=regular
GET /api/v1/questions?years=2024,2025&has_image=true&limit=10
GET /api/v1/questions?topic=razão%20e%20proporção
GET /api/v1/questions?skill=H1C6
GET /api/v1/questions?year_from=2015&year_to=2025&sort=quality&order=desc
```

Tema pode buscar texto enquanto a curadoria de tags não existe. Habilidade é
uma classificação ligada à questão e, portanto, não é inferida a partir do
código digitado. `GET /topics`, `GET /skills` e `GET /disciplines` retornam os
catálogos disponíveis no banco.

Endpoints associados: `/questions/count`, `/questions/facets`,
`/questions/random` e `/questions/{id}`.

## Gabaritos

O gabarito não é incluído por padrão. `include_answer=true` pede a resposta
oficial. Quando `API_KEY_ENABLED=true`, essa operação exige uma chave válida no
cabeçalho `X-API-Key`; com a configuração desligada, o endpoint permanece
público. Questões anuladas retornam `correct_answer: null`.

```http
GET /api/v1/questions/{id}?include_answer=true
X-API-Key: sua-chave
```

As questões 1–5 de inglês e espanhol são registros distintos, com gabaritos
separados por idioma.

`answer_source_erratum` é `null` quando o gabarito veio do link que a página do
INEP publica para o caderno. Quando a página linka o gabarito de outro caderno e
a errata do catálogo (`data/metadata/errata.json`) indica o arquivo certo,
o campo traz `published_url` (o link da página), `corrected_url` (o arquivo
oficial usado, com hash fixado) e `reason`.

## Respostas e dificuldade observada

`POST /questions/{id}/responses` recebe a alternativa e um UUID aleatório
estável do navegador:

```json
{
  "selected_answer": "C",
  "participant_id": "9e29401d-66e2-40eb-a1ea-20ef668a103e"
}
```

O servidor armazena somente o SHA-256 do UUID e mantém uma resposta atual por
identificador e questão. O identificador é pseudônimo, não uma conta nem uma
garantia de anonimato. Taxa de acerto e dificuldade derivam exclusivamente das
respostas registradas nesta plataforma; dificuldade observada só aparece a
partir de 20 respostas únicas por questão. Não são microdados do ENEM nem
parâmetros TRI.

## Relatos, proveniência e catálogo

- `POST /questions/{id}/reports`: relata problemas de enunciado, alternativas,
  gabarito, imagem ou fonte.
- `GET /questions/{id}/source`: apresenta PDF, hash, página e cadeia de
  proveniência. `text_recovery` vale `"glyph-names"` quando o texto foi lido pelos
  nomes dos glifos da fonte embutida (PDF sem mapa de caracteres) e `null` quando
  veio direto da camada de texto. O mesmo campo aparece em `source` no payload da
  questão.
- `GET /years`, `/exams`, `/exams/{id}/booklets`, `/areas`, `/disciplines`,
  `/topics` e `/skills`: dados de catálogo.
- `GET /stats` e `GET /dataset`: métricas atuais da base.
- `GET /search?q=...`: busca textual.
- `POST /simulations`: gera uma lista filtrada; aceita áreas, anos, disciplinas,
  idiomas, IDs a excluir e seed.
- `POST /simulations/grade?include_answer=true`: corrige até 90 respostas em uma
  única chamada e devolve somente os resultados. Segue a mesma exigência de
  chave de API para gabaritos quando `API_KEY_ENABLED=true`.
- `GET /export/questions`: exporta apenas questões cuja fonte está marcada
  como redistribuível.

## Revisão administrativa

Todas as rotas abaixo exigem `X-API-Key` válido com o escopo `admin`; chamadas
sem chave recebem 401 e chaves sem escopo recebem 403.

- `GET /admin/reviews?status=needs_review&year=2026`: fila paginada com conteúdo,
  gabarito oficial, proveniência, relatos associados e sinalizadores de qualidade.
  `review_reasons` lista os códigos de bloqueio gravados pelo importador
  (`MISSING_ANSWER_KEY`, `UNDECODABLE_STATEMENT`, `ANSWER_CONFLICT`, ...).
  `ANSWER_CONFLICT` significa que os gabaritos oficiais de duas cores dão letras
  diferentes para a mesma questão. `status=all` também permite encontrar questões
  publicadas com metadados faltantes.
- `POST /admin/reviews/{id}`: registra `publish`, `reject` ou `reopen`. É possível
  corrigir área, enunciado, alternativas e gabarito na mesma operação. Toda decisão
  grava uma versão anterior e um `audit_log`.
- `GET /admin/reports?status=open` e `PATCH /admin/reports/{id}`: modera relatos.
  Resolver ou descartar requer uma nota de resolução.

Uma questão só pode ser publicada se tiver área (a partir de 2009; as edições
anteriores não eram divididas em áreas), enunciado legível, cinco alternativas
com conteúdo textual ou imagem, gabarito oficial válido, PDF da questão e gabarito com
hashes válidos e número de página. Uma correção de gabarito requer fonte oficial; não se
aceita uma sugestão automática como gabarito. Os requisitos detectam inconsistências
estruturais e de proveniência, mas não substituem a leitura humana do PDF.

## Importação de taxonomia curada

`python -m importer taxonomy manifest.json --reviewed-by "Nome do curador"` importa
competências, habilidades, assuntos e seus vínculos com questões em uma transação.
O manifesto usa `schema_version: 1` e inclui `reference_document_id` oficial com SHA-256,
páginas para cada competência/habilidade/assunto, e uma lista `classifications`.
Cada classificação informa `question_id`, `source_document_id`, `source_page` e
`skill_codes` e/ou `topic_slugs`. A página de evidência precisa corresponder a uma
ocorrência importada da questão. Códigos de habilidade no vínculo são tratados como
classificação manual verificada, **não** como uma atribuição oficial do INEP.

Exemplo abreviado:

```json
{
  "schema_version": 1,
  "reference_document_id": "<id do PDF oficial da matriz>",
  "competencies": [
    {"area_slug": "matematica", "code": "C1", "description": "...", "source_page": 12}
  ],
  "skills": [
    {"area_slug": "matematica", "code": "H1", "competency_code": "C1",
     "description": "...", "source_page": 13}
  ],
  "topics": [
    {"discipline_slug": "matematica", "slug": "razao-proporcao",
     "name": "Razão e proporção", "source_page": 13}
  ],
  "classifications": [
    {"question_id": "<id da questão>", "skill_codes": ["H1C1"],
     "topic_slugs": ["razao-proporcao"], "source_document_id": "<id do caderno>",
     "source_page": 42}
  ]
}
```

O importador recusa referências sem fonte oficial/hash, páginas que não correspondam
à ocorrência ou assunto/habilidade de outra área. Não há manifesto oficial de vínculo
questão-habilidade carregado no banco atual; por isso a importação não inventa tags.

## Limites dos dados

Os endpoints expõem o que foi efetivamente importado; não garantem que todos os
cadernos e questões estejam completos ou revisados. A classificação por
habilidade/tema depende de tags curadas ou explicitamente identificadas como
automáticas. Acertos observados na plataforma não devem ser apresentados como
estatística oficial do INEP.
