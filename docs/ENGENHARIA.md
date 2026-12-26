# Decisões de engenharia

O que os PDFs do INEP fazem de inesperado, como o importador lida com cada caso e o que foi medido.
Para instalar e usar a API, veja o [README](../README.md).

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

## Ler o PDF

### Ordem de leitura em duas colunas

O caderno é diagramado em duas colunas com marca d'água, código de barras e rodapé corrido.
Ler blocos na ordem padrão intercala as colunas e corrompe todo enunciado afetado. O parser
atribui coluna pela linha média da página e ordena por `(página, coluna, y)`.

### Fontes sem mapa de caracteres: recuperar pelo nome do glifo, com travas

Vários cadernos embutem subsets **Type0 / Identity-H** sem `ToUnicode` e sem tabela `cmap`
própria. Em Identity-H o código do caractere **é** o índice do glifo, então sem tabela para
mapear de volta o extrator devolve índices como se fossem letras:

```
(Use √3 ൌ1,7݁1,7ඥ1,3 )     ← malaiala, siríaco, e  (o espaço na maioria dos subsets)
```

As duas engines falham do mesmo jeito — PyMuPDF emite os codepoints falsos, o poppler emite
`U+FFFD`. Mas o programa da fonte embutida **ainda nomeia os glifos**, e
[`importer/glyph_recovery.py`](../importer/glyph_recovery.py) lê o texto de volta por esses nomes:

| Nome do glifo | Como vira caractere |
|---|---|
| Nome padrão (`ccedilla`, `atilde`, `uni00E9`) | Pela Adobe Glyph List |
| Nome numerado (`g68`, `glyph68`, `cid68`) | O número é o índice do glifo na fonte **completa** de onde o subset saiu; a tabela [`importer/data/glyph_reference.json`](../importer/data/glyph_reference.json) diz qual caractere ocupa esse índice |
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
  bloqueado por [`importer/text_quality.py`](../importer/text_quality.py) com
  `UNDECODABLE_STATEMENT` / `UNDECODABLE_ALTERNATIVE`.
- **Um símbolo perdido basta para segurar a questão.** Em um enunciado longo ele costuma ser parte de uma
  fórmula, e sem ele a questão não se resolve: "Use 3 como aproximação para ▯" não diz o que vale 3.
  `quarantine-published --apply` aplica a mesma regra às questões já publicadas e as leva para revisão com
  `UNDECODABLE_TEXT`; em 22/12/2026 eram 107.
- **A origem fica registrada.** A questão montada com texto recuperado recebe
  `text_recovery = "glyph-names"`, exposto na API junto da proveniência.

Medido sobre as 386 provas do acervo, as questões com texto indecifrável caíram de **4.253 para
158**, contando só as que tinham três ou mais símbolos perdidos, em pelo menos 2% do texto. Os cadernos de 2021, que tinham ~65% de lixo e nenhum irmão limpo, agora são lidos por
inteiro. O que sobra são, sobretudo, fórmulas em fontes de símbolo (SymbolMT, MT-Extra) sem fonte
completa de referência no acervo, e isso continua barrado.

### A figura é servida como a página a mostra

O arquivo guardado dentro do PDF muitas vezes não é o que a página exibe. Estes casos ocorrem no
acervo, e servir o arquivo cru aparece como defeito visível em todos:

| caso | efeito de servir cru | `render_note` |
|---|---|---|
| JPEG 2000 | não renderiza fora do Safari | `format:jpx` |
| CMYK | cores trocadas | `colorspace:4` |
| JPEG de uma tinta só (`Separation`, `DeviceN`) | negativo | `colorspace:Separation` |
| Carimbo (`ImageMask`: só diz onde vai tinta) | negativo, e sem a cor da tinta | `stencil` |
| `/Decode [1 0]` | negativo | `decode-array` |
| SMask | fundo preto no lugar de transparente | `smask` |
| Figura guardada virada, que a página desvira ao desenhar | de cabeça para baixo | `drawn:flipped` |
| Folha digitalizada inteira, da qual a página recorta uma figura | a folha toda, e na questão errada | `clip:400x200+520+880` |

Os seis primeiros, menos o carimbo, se resolvem renderizando a imagem com `Pixmap`. Uma armadilha medida no caminho:
**contar componentes de cor não basta**. Uma `Separation` reporta um componente, como uma foto em tons
de cinza, mas nela 255 é preto. O colorspace precisa ser identificado pelo nome.

O carimbo é recortado da página renderizada. A cor da tinta, que pode ser branca, e o que há embaixo dela só
existem na página. O recorte mantém a resolução do original, até 8 pixels por ponto.

Os dois últimos dependem de como a página desenha a imagem, e a lista de imagens do PDF não diz isso.
[`image_placement.py`](../importer/parsers/image_placement.py) passa a página pelo motor de renderização e
anota cada desenho: que área a imagem ocuparia, que parte dela o recorte deixa ver e como ela foi
virada. As provas de 2010 desenham a mesma folha duas ou três vezes na página, cada vez para mostrar
outra figura, então cada desenho conta como uma figura.

O `hash` do asset continua sendo o do arquivo original, e a coluna `render_note` registra **por
que** a imagem foi derivada, para que imagem derivada nunca se passe por bytes originais.

A conferência que achou os casos de uma tinta, de carimbo e de figura virada comparou cada figura
guardada com a página de onde ela saiu. Só comparar as questões entre si não bastava: a figura em
negativo era igual em todas as cores de caderno.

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

### De quem é a figura

A figura pertence à questão em cujo trecho ela está, na ordem de leitura. Três casos enganavam essa regra:

- **Texto compartilhado.** A figura que vem depois de "Texto para as questões 137 e 138" é do texto, não da
  questão 136, impressa acima. Ela não é guardada em nenhuma questão.
- **Página de uma coluna só.** Uma figura à direita ia para a última questão da página, como se houvesse uma
  segunda coluna. A página conta como de uma coluna quando mais de 60% das linhas longas cruzam o meio dela.
- **Logotipo de 2009.** Ele abre cada área e virava figura da primeira questão dela. Uma mesma imagem em
  questões de números diferentes do caderno não é figura de nenhuma.

## Separar as questões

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

### Formatos que mudam ao longo dos anos

Os cadernos de 2009 usam outra diagramação: o marcador é `Questão` com o número em **linha
separada**, e as alternativas são separadas por **espaço** (`A a poluição da água...`) em vez de
tabulação. O padrão com espaço também casa com prosa comum, então só é aceito quando a letra é a
próxima esperada na sequência A→E. Com isso, 2009 passou de 45 questões (3 publicáveis) para 90
completas, sem alterar o resultado de 2024.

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

### Alternativas que quebram entre blocos

Uma alternativa frequentemente atravessa a fronteira de dois blocos do PDF, então tratar bloco como
unidade trunca o texto. O extractor trabalha sobre um **fluxo de linhas**: uma alternativa começa em
`<LETRA><TAB>` (ou `<LETRA><espaço>`, nos anos antigos) e segue até a próxima letra ou questão.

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

Quando as alternativas são figuras, a regra se inverte: as cinco letras aparecem sozinhas, e a única que tem
texto é o comando lido como alternativa ("A projeção ortogonal … é"). Esse texto volta para o enunciado, e
vale a letra isolada.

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

### Alternativas em figura

Em Matemática e Ciências da Natureza, muitas alternativas são diagramas: a letra é impressa
sozinha ao lado da figura. O extractor reconhece o rótulo isolado, dá cada figura à letra impressa
logo antes dela e grava o vínculo em `question_alternatives.asset_id`, exposto como `image_url`.

Partir da figura, e não da letra, evita que uma alternativa pegue a figura da vizinha. As letras que têm
texto também contam: a figura ao lado de uma delas não passa para a letra de baixo. Uma imagem única que
mostra várias alternativas não é de nenhuma, e a alternativa sem figura fica vazia e segura a questão.

Os cadernos imprimem cinco textos ou cinco figuras. Uma questão que mistura os dois vai para revisão com
`MIXED_ALTERNATIVES`, porque o texto costuma ser uma legenda ou uma linha do enunciado.

Duas armadilhas encontradas: o filtro de mobília descartava blocos com menos de 3 caracteres — ou
seja, os próprios rótulos; e as figuras formam uma grade de duas sub-colunas, cuja ordem de leitura
resulta em `D, A, B, E, C`. A ordem autoritativa é a letra impressa, não a posição.

### Conteúdo residual que muda o hash

Créditos bibliográficos, cabeçalhos de área e a seção de redação são impressos entre as questões e,
na ordem de leitura, caem logo após a alternativa E. Colados nela, faziam a mesma questão gerar
hashes diferentes em cada caderno. O extractor reconhece esses padrões e os exclui — mas apenas
**depois** das alternativas, porque `Disponível em:` também ocorre legitimamente dentro do enunciado.

A seção de redação exige cuidado extra: no 1º dia ela fica **no meio** do caderno (página 19),
entre Linguagens e Ciências Humanas. Tratá-la como fim do caderno descarta todas as imagens de
Ciências Humanas; ela é um intervalo a excluir, não um limite final.

### Cadernos de acessibilidade não são questões novas

Um caderno `ledor` ou `ampliada` é a mesma prova rediagramada. O layout muda o texto extraído o
bastante para o hash não bater, então cada questão entrava **duas vezes**: 2.221 de 10.608
registros eram duplicatas, e nos anos recentes estavam publicadas. Eles só são importados quando
nada mais cobre aquele dia — verificado que as mesmas 64 combinações (ano, aplicação, dia)
continuam cobertas, com 368 → 264 cadernos.

### Uma questão ruim não derruba o caderno

Cada questão é persistida dentro de um savepoint. Uma grade de fórmulas impossível de interpretar,
ou uma violação de constraint, marca aquela questão para revisão e o restante do caderno é
importado normalmente — indispensável numa importação de centenas de cadernos.

### Uma importação que falha não estraga o que havia

- **O PDF é baixado e lido antes de gravar as questões.** O SQLite tem uma única trava de escrita, e ela não
  fica presa durante o download.
- **Só um PDF é salvo, e inteiro.** O download vai para um arquivo `.part`, que recebe o nome final quando
  está completo. Uma página de erro no lugar da prova é recusada.
- **O registro da importação sobrevive à falha**, com o motivo.
- **Um PDF do qual não se lê nenhuma questão não esvazia o caderno**: as questões guardadas ficam, e a
  importação falha.

## Gabaritos e catálogo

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

### Um catálogo alterado não leva a outro lugar

O que está em `data/metadata` decide de onde a importação baixa e em que pasta grava, e uma mudança
nesses arquivos pode chegar por um pull request. Duas regras valem para qualquer conteúdo deles:

- O link de prova ou de gabarito que a importação usaria precisa começar com
  `https://download.inep.gov.br/`; se não começar, o ano inteiro é recusado. A comparação é com o começo
  do endereço, não com o host que um leitor de URL encontra nele: em
  `https://outro\@download.inep.gov.br/`, o `urllib` lê o host oficial e o `requests` iria ao outro.
- Um ano, uma aplicação ou um caderno cujo nome leve para fora de `data/raw` (com `..` ou um caminho
  absoluto) é recusado antes do download.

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

### TLS: corrigir, não desabilitar

`download.inep.gov.br` apresenta certificado válido para `*.inep.gov.br` (emissor
*RNP ICPEdu GR46 OV TLS CA 2025*), mas envia **apenas o certificado folha**, omitindo o
intermediário. Qualquer cliente falha com `unable to get local issuer certificate`.

A saída fácil seria `verify=False`. Em vez disso, o cliente lê a extensão AIA do próprio
certificado, busca o intermediário publicado e monta a cadeia — **mantendo a verificação TLS
ligada**. O endereço não prova nada, porque o certificado que o informa foi lido sem verificação: o
intermediário só é aceito se for de uma autoridade certificadora e assinado por uma raiz do `certifi`. Se
a verificação falha, a cadeia guardada é descartada e montada de novo. O mesmo acontece quando o `certifi`
muda, porque a versão nova pode ter retirado uma raiz em que não se confia mais. O host também derruba
conexões de forma intermitente, então há retry com backoff.

## Identidade da questão

### Identidade da questão não inclui o número

Cada cor de caderno renumera as mesmas questões. Verificado nos cadernos reais de 2024: a questão
do "Amazonês" é a **nº 6 no Azul** e a **nº 9 no Amarelo**, com alternativas byte a byte iguais.
Se o número entrasse no `content_hash`, cada cor viraria uma questão nova e a separação
`question` / `question_occurrence` perderia o sentido.

Ao importar os dois cadernos, o resultado correto é **95 questões e 190 ocorrências** — e não 188
questões, que foi o que a primeira versão produziu antes da correção.

### Reimportar tem de remover o que ficou para trás

A identidade da questão é o hash do conteúdo, então melhorar o extrator **muda o hash** e a
importação insere uma linha nova em vez de atualizar a antiga. Sem limpeza as duas sobrevivem: uma
das rodadas deixou quatro questões no mesmo número de caderno, duas corretas e duas fantasmas.

Ao final de cada caderno, o que aquele caderno não produz mais perde a ocorrência. A mesma questão em
outra cor apenas perde essa ocorrência. A que não está em mais nenhum caderno tem três destinos:

- **Há outra questão no mesmo número e idioma do caderno:** a nova herda o histórico (respostas, relatos,
  versões, classificação) e o id antigo, que entra em `question_aliases` e continua a responder. A antiga é
  apagada, com uma entrada de auditoria.
- **Não há, e ela tem histórico:** fica em revisão com `NOT_FOUND_IN_BOOKLET`.
- **Não há, e ela não tem histórico:** é apagada.

### Reimportar não desfaz uma revisão

A questão que um revisor publicou ou rejeitou fica como ele deixou: texto, alternativas, gabarito, figuras
e status. O texto corrigido já não é igual ao do PDF, então ela é procurada pelo lugar em que está impressa.
A importação só atualiza as ocorrências, com a letra que o gabarito de cada caderno dá.

Nas outras, a anulação acompanha o gabarito: se todos os cadernos em que a questão está passam a dar uma
letra, ela deixa de ser anulada.

### Corrigir o texto sem trocar o id

Uma melhoria no extrator muda o texto, o texto muda o `content_hash`, e reimportar cria uma questão
nova no lugar da antiga. O id antigo continua a responder, mas o da questão passa a ser outro. Para manter
o mesmo id existe `refresh-text`: ele relê os PDFs, encontra cada questão pelo **lugar em que está impressa**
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

O relatório também conta, em `identical`, as questões que ficaram com o texto igual ao de outra da mesma
edição. Juntá-las é outro passo, descrito a seguir.

### Juntar as cópias de uma mesma questão

O código de barras traz a cor do caderno. Enquanto ele esteve no texto, cada cor tinha a sua cópia da
mesma questão; com o texto limpo, 784 questões apareciam duas ou mais vezes na mesma edição.
`merge-duplicates` deixa uma de cada:

```bash
python -m importer merge-duplicates            # relatório, sem gravar nada
python -m importer merge-duplicates --apply    # junta, uma transação por edição
```

- **Fica** a cópia que tem histórico (revisão, respostas, relatos); entre as outras, a publicada e mais
  completa.
- **Vão para ela** as ocorrências das demais, com caderno, número, página e a letra do gabarito de cada
  cor, e também o histórico delas.
- **O id da cópia continua valendo.** Ele entra em `question_aliases`, e toda rota que recebe um id de
  questão aceita o antigo e responde com a questão atual.
- **Uma entrada de auditoria por cópia** guarda onde ela estava impressa e o que tinha de diferente
  (acentos, imagens).

Só se junta o que todos os cadernos confirmam. Ficam de fora, listadas em `left_alone`, as cópias impressas
sob dois números do mesmo caderno, em dias ou áreas diferentes, com gabaritos que discordam, anuladas só em
parte dos cadernos, ou com menos de 100 caracteres de texto, porque duas questões feitas de figuras podem
ter o mesmo texto.

Em 22/12/2026 foram juntadas **1.109 cópias**: 9.972 questões viraram 8.863, com as mesmas 29.183
ocorrências, as mesmas letras e nenhum id sem resposta. A leitura corrigida depois, no mesmo dia, revelou
mais algumas cópias, e hoje são 8.838.

Depois de melhorar o extrator, a ordem é `refresh-text`, `merge-duplicates` e só então `import`.

## Desempenho da API

### Serialização em lote

Serializar uma página de questões buscava área, disciplinas, assuntos e documento-fonte uma vez por
questão: ~5 consultas por item, 256 para uma página de 50. As buscas passaram a ser feitas uma vez
por página, e a contagem ficou constante (11 consultas) independente do tamanho da página. Há teste
de regressão que falha se a contagem voltar a crescer com o número de itens.

### Amostragem aleatória sem `ORDER BY RANDOM()`

`ORDER BY RANDOM()` ordena todo o conjunto. `GET /questions/random` lê apenas os ids que casam
com o filtro e sorteia na aplicação; aceita `seed` para resultados reproduzíveis.
