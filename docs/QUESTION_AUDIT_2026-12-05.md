# Auditoria das questões — 05/12/2026

## O que foi verificado

- Banco local configurado no projeto: 11.261 questões em 311 cadernos importados.
- Suíte automatizada: 117 testes passaram; há um aviso de depreciação do TestClient.
- `verify-questions` percorreu todas as 6.700 questões então publicadas, usando os mesmos modelos e a mesma serialização das rotas públicas e com gabarito. Conferiu alternativas, idioma do gabarito oficial, procedência e existência dos arquivos de imagem locais.
- 6.663 passaram. As outras 37 tinham status `published` indevido: 16 anuladas e 21 sem área. Após backup, `quarantine-published --apply` moveu as 37 para `needs_review`, com `QuestionVersion` e `AuditLog` por questão.
- Nova execução de `verify-questions`: **6.663 de 6.663 publicadas passaram**, sem falhas nos critérios acima. A API local respondeu em `/health`, `/ready`, `/api/v1/questions/count`, questão aleatória, detalhe com gabarito, procedência e imagem (HTTP 200).
- A checagem separou **515 candidatas à revisão visual**: o texto menciona figura, gráfico, tabela, mapa ou diagrama, mas não há asset vinculado. É um sinal heurístico, não prova de erro; o relatório traz 25 exemplos para triagem.

## Lacunas que permanecem

As 4.598 questões em revisão não estão prontas para uso público. A auditoria de integridade anterior à quarentena identificou 18 sem alternativas, 108 com quantidade incorreta, 632 sem área (incluindo as 21 agora em revisão) e 47 gabaritos apontando para alternativas ausentes. Esses números podem se sobrepor e não devem ser somados.

O relatório de cobertura atribuiu 2.464 bloqueios a texto indecifrável, 1.030 à falta de gabarito oficial, 224 à extração incompleta e 840 a outros motivos antes da quarentena. Destacam-se 2004, sem questões extraídas, 2010 sem publicadas e 2021 com apenas 184 de 1.553 publicadas. Esses resultados pedem OCR seletivo, descoberta de gabaritos oficiais antigos e revisão do extrator por edição.

**Limite da verificação:** passar na serialização não comprova que o texto, as fórmulas e as figuras reproduzem fielmente cada PDF. A inspeção visual por caderno e a comparação com o documento oficial continuam necessárias, sobretudo para as 515 candidatas acima. Não foi feita validação de todos os PDFs remotos nem de todas as respostas por conferência manual.

## Próximos passos sugeridos

1. Aplicar OCR apenas nas páginas que o parser marcou como ilegíveis e validar o resultado contra o PDF antes de publicar.
2. Priorizar 2004, 2010, 2021 e os 840 bloqueios de causa residual, com relatório por caderno e motivo.
3. Revisar visualmente amostras de cada caderno e todas as questões com referência a figura, tabela ou equação sem asset.
4. Curar disciplina, assunto e habilidade com evidência; a base atual registra zero vínculos dessa taxonomia.
5. Colocar `verify-questions` e cobertura no processo de importação ou CI, impedindo novas publicações com falhas estruturais.

Para reproduzir: `python -m importer validate-database`, `python -m importer coverage` e `python -m importer verify-questions`.
