# RX 6650 XT: investigação do crash e resultados dos testes

Resultados recuperados dos relatórios de 29 de dezembro de 2026. Os testes usaram Windows 11 x64, Radeon RX 6650 XT de 8 GB, driver AMD 26.10.1 e jogo na atualização 01.018.000. As execuções de validação foram offline em 1080p.

## Identificação do crash

Na instalação Show 26 PC v0.1.19-beta.2, com runtime 0.1.18-beta.7, sete registros mostraram a violação de acesso `0xc0000005` em `amdvlk64.dll+0x7e4326`. Seis ocorreram no trabalhador de preparação de pipelines, incluindo uma sessão online, e um no trabalhador assíncrono ao carregar o menu offline. A instrumentação posterior restringiu a reprodução à criação de um pipeline de computação. Também houve uma falha separada de memória virtual. Após liberar memória, a falha no driver voltou a ocorrer.

Os testes do fix e os A/B na versão estável usaram o pacote `show26-pc-0.1.18.zip` e a revisão AnyKyty `909db9eca716c150c5ae92bb13ef85fe31f0d2c2`. A revisão de origem registrada para a beta também foi `909db9eca716c150c5ae92bb13ef85fe31f0d2c2`. Veja a [identificação do pacote estável e as instruções de compilação](../anykyty/source/relative-vgpr.md).

## Testes A/B dos contornos anteriores

| Pacote e preparação | Controle | Resultado com o contorno |
| --- | --- | --- |
| v0.1.19-beta.2, camada Vulkan externa | A criação do pipeline afetado falhou no driver. | Com a otimização desativada para esse pipeline, a preparação de diagnóstico levou 116,7 s e compilou 593 módulos sem falhas. Uma execução posterior com a DLL final e cache reutilizado chegou ao tutorial offline. |
| v0.1.19-beta.2, recompilação nativa com o cache anterior reaproveitado | A criação do pipeline era o ponto de falha observado com o runtime original. | A criação levou 1,780386 s. A preparação terminou em 109,4 s, com 203 módulos compilados, 390 restaurados, 616 pipelines gráficos criados, dois reaproveitados, 82 de computação criados e zero falhas. A execução chegou ao menu offline. |
| v0.1.18, configuração de cache anterior reproduzida em cópias independentes | O runtime distribuído e o recompilado sem o patch falharam no mesmo ponto. | O patch específico da placa e do driver permitiu criar o pipeline em 1,948028 s. |
| v0.1.18, cache de pipelines do jogo vazio e cache do driver preservado | O runtime distribuído e o recompilado sem o patch falharam no mesmo ponto. | O mesmo patch específico permitiu criar o pipeline em 1,764678 s. A preparação terminou em 108,3 s, com 593 módulos e zero falhas. A execução chegou à tela de título. |
| v0.1.18, limite genérico com cache do driver preservado | Sem o limite, a criação do pipeline afetado falhou. | Com o limite de 131.072 palavras, o pipeline afetado veio do cache. A preparação terminou em 12,1 s e o jogo chegou à tela de título em 109,1 s. |
| v0.1.18, limite genérico com os caches do jogo e do driver para o título removidos antes de cada execução | A mesma compilação sem a variável de limite falhou ao criar o pipeline. | Com o limite de 131.072 palavras, o driver criou o pipeline em 3,295342 s. A preparação terminou em 114,4 s, com 593 módulos, 618 pipelines gráficos e 82 de computação, zero acertos de cache e zero falhas. O jogo chegou à tela de título em 246,6 s e entrou no menu. |

As recompilações nativas dos A/B estáveis usaram WinLibs GCC 15.2.0 r7 e Clang 23.1.7. Elas foram executadas sem a camada Vulkan externa. O limite genérico desativava a otimização Vulkan para módulos de computação a partir do tamanho configurado. Os tempos refletem condições de cache diferentes.

Identificadores SHA-256 recalculados a partir dos backups dos contornos anteriores:

| Artefato | SHA-256 |
| --- | --- |
| Camada Vulkan externa `Show26Fix.dll` | `e2b0be9b35028842d1552bbe46a70eabf5c272169244878f692b6318dbc29f09` |
| Módulo nativo com o contorno específico, v0.1.19-beta.2 | `0e0c6daaf6f406e476c611af39079cf45f9cb4e967ae122c76e2a63e755a0d24` |
| Módulo nativo com o limite genérico, v0.1.18 | `39034484b2614be77709778fd2324bea9259769d33e434565dad8916030ef130` |

## Fix no lowering de VGPRs relativos

O [patch do runtime](../anykyty/source/relative-vgpr.patch) reaproveita o valor de um slot quando todos os blocos predecessores registram o mesmo valor. Entradas de nós phi têm prioridade. Uma entrada desconhecida ou divergente força a sincronização. Os flags de otimização Vulkan permanecem com os valores padrão.

O módulo original e o corrigido passaram no `spirv-val --target-env vulkan1.3`. A contagem caiu de 146.883 para 146.573 palavras SPIR-V e de 10.361 para 10.259 operações `OpStore`. As duas compilações de diagnóstico produziram SPIR-V idêntico byte a byte entre si. O controle sem o patch e com os flags padrão caiu na criação do pipeline, mesmo com o arquivo de cache AMD do jogo movido para fora da pasta de cache.

| Execução com o patch | Criação do pipeline | Resultado |
| --- | ---: | --- |
| Diagnóstico 1, apenas o arquivo de entrada do cache do jogo preservado | 4,880948 s | Recompilou 593 módulos e criou 618 pipelines gráficos e 82 de computação. Encerrado após a entrada no código do jogo. |
| Diagnóstico 2, caches frios | 4,134757 s | Encerrado após a criação bem-sucedida, quando uma compilação paralela reduziu a memória disponível. |
| Release, caches frios e instrumentação de diagnóstico removida | 5,708693 s | Preparação concluída em 184,4 s, com 593 módulos, 618 pipelines gráficos e 82 de computação, zero acertos de cache e zero falhas. A tela de título apareceu em 306,0 s e o menu offline foi verificado visualmente. |

SHA-256 do módulo gráfico Release testado: `195319c2cde5fe56838c40008cec29e12dada902961e0d916dddb1cf5efa846c`.

No CTest, passaram 9 de 11 testes com o patch e 8 de 10 sem ele. Tanto `kyty_shim_recompiler_robustness` quanto `kyty_shim_recompiler_valid_spirv` falharam nas duas compilações porque o caso de amostragem de imagem multiamostrada esperava uma recusa que não ocorreu. Os casos posteriores nesses executáveis ficaram sem cobertura. O teste de VGPRs relativos passou com os novos casos de valores iguais, divergentes e aresta de retorno ainda desconhecida. Uma verificação isolada da mesclagem passou em 682 combinações, incluindo até quatro predecessores, estados ausentes e precedência de valores na entrada.

## Jogo offline com cache aquecido

O mesmo módulo Release reutilizou os 593 módulos, 618 pipelines gráficos e 82 de computação da preparação anterior. A execução registrou duas apresentações de escalações, seis entradas de rebatedores, dez arremessos e transições de replay. O jogador fechou a janela antes de completar a primeira entrada. O relatório registrou zero falhas de shader e o log não registrou perda do dispositivo Vulkan nem repetição da violação de acesso. Seis de oito cadeias de preparação gráfica terminaram e duas ficaram sem um módulo de estágio. Os registros disponíveis não explicam essas duas falhas.

A mediana de 167 leituras do contador de FPS da janela foi 18,75 FPS, incluindo transições. As amostras foram colhidas aproximadamente a cada dois segundos, do início do jogo ao encerramento. Das 17.206 apresentações de quadro, 2.810 ficaram acima de 50 ms, 45 acima de 250 ms e 25 acima de 1 s. A mais longa levou 7.709 ms. O teste não teve uma execução equivalente sem o patch para comparar desempenho.

A cobertura do fix termina na primeira entrada parcial, em uma única combinação de GPU e driver. Partida completa, modo online, equivalência visual e outras GPUs e drivers seguem sem validação. A reprodução e os dois resultados de validação SPIR-V não determinam a causa interna da falha no driver.
