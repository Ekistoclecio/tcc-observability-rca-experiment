# Stage 02 — workload determinístico

## Objetivo

Submeter as mesmas operações de negócio em sequência e taxa pré-fixadas, sem expor metadados experimentais ao SUT.

## Implementação

`scripts/experiment/workload.py` executa no host, fora do SUT. Configuração normativa em `config/experiment/workload.json`. Cada fluxo usa cookie jar próprio e percorre `GET /`, produto, criação/leitura do carrinho e checkout. Warm-up, steady state e drain são representados separadamente. A taxa de chegada é fixa em um fluxo a cada 2 s (0,5 fluxo/s), com até cinco fluxos simultâneos. O baseline medido e o probe durante qualquer fault usam os mesmos oito fluxos, taxa e concorrência; o baseline tem warm-up separado, e os probes curtos de precondição/recuperação permanecem como verificações de saúde. A janela normal termina junto ao workload medido; a coleta RAW faz o drain de 20 s antes das consultas, sem incluir uma cauda ociosa na métrica.

O cliente envia somente payload e headers funcionais exigidos pela loja. Não inclui run/fault/scenario/experiment IDs. Identificadores de sessão são os cookies normais do frontend. O loadgenerator upstream não é usado como origem de evidência RCA.

## Validação e invariantes

Testar configuração JSON, CLI, sintaxe e fluxo funcional sem fault; validar que uma etapa HTTP malsucedida faz o comando falhar. Repetibilidade significa mesmo algoritmo/configuração, não igualdade de latência ou contagens. Estado: perfil de carga de baseline e fault ativo padronizado antes das baterias de diagnóstico; a semântica/intensidade dos faults permanece inalterada.
