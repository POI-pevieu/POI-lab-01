# Atividade 5.2: provisionamento automático com HPA e VPA

Continuação da atividade 5.1. As três aplicações já rodavam no Kubernetes (minikube) da VM do grupo, acessíveis pelo load balancer `poi-atividades`. Agora o cluster ganha dois mecanismos de provisionamento automático:

- **HPA (Horizontal Pod Autoscaler)**: muda a **quantidade de réplicas** de um Deployment conforme a utilização de CPU.
- **VPA (Vertical Pod Autoscaler)**: muda os **recursos de cada pod** (requests e limits de CPU e memória) conforme o uso observado.

Para cada app definimos duas políticas de HPA e duas de VPA e rodamos as três apps sob a mesma carga em escada, que sobe em quatro degraus e depois volta ao nível baixo, com cada política e também sem nenhuma (a base). São 15 experimentos. Medimos o que o usuário vê (latência, vazão, falhas, pelo k6) e o que o cluster faz (réplicas, CPU e memória usadas e reservadas, decisões do HPA e do VPA).

> **Resumo.** Instalamos o metrics-server e o VPA 1.8.1 no minikube da VM do grupo, escrevemos 2 políticas de HPA e 2 de VPA para cada app e rodamos 15 experimentos isolados (3 apps × base, `hpa-1`, `hpa-2`, `vpa-1`, `vpa-2`), cada um com 5 degraus de carga (de 1× a 16× a demanda inicial) em 16 min. Os resultados mudam conforme o perfil da app:
>
> - **cofre-digital (CPU):** o HPA mais que dobrou a vazão no pico (3,3 → 7,7 req/s) e cortou a p95 de 11,6 s para 2,5 s. O VPA chegou perto (7,2 req/s), mas reagiu mais tarde (70 s × 45 s) e não devolveu a CPU depois do pico.
> - **galeria-filtros (memória):** o HPA e o VPA in-place empataram no pico (~124 req/s, p95 ~280 ms, contra 69 req/s e 1,7 s da base), mas o VPA usou um pod só e 29–37% menos memória. O VPA Recreate derrubou a única réplica 4 vezes.
> - **bolsa-ficticia (disco):** nenhuma política aumentou a vazão (~105 req/s em todas). O HPA escalou por CPU sem ganho, e com mais réplicas a p95 do pico piorou de 8 s para 13 s, porque as escritas disputam o mesmo SQLite.
>
> O HPA reage mais rápido e devolve recursos; o VPA é mais eficiente quando o recurso não se divide bem entre réplicas, desde que use o resize in-place. Nenhum dos dois ajuda quando o gargalo não é a métrica que ele observa. Detalhes em [Resultados](#resultados) e [Comparação e conclusões](#comparação-e-conclusões).

## Sumário

1. [O que tem nesta pasta](#o-que-tem-nesta-pasta)
2. [Arquitetura](#arquitetura)
3. [Instalação do metrics-server e do VPA](#instalação-do-metrics-server-e-do-vpa)
4. [Ajustes nos manifestos da 5.1](#ajustes-nos-manifestos-da-51)
5. [Políticas de provisionamento](#políticas-de-provisionamento)
6. [Metodologia dos testes de carga](#metodologia-dos-testes-de-carga)
7. [Resultados](#resultados)
8. [Comparação e conclusões](#comparação-e-conclusões)
9. [Limitações](#limitações)
10. [Como reproduzir](#como-reproduzir)
11. [Roteiro da demonstração em sala](#roteiro-da-demonstração-em-sala)

## O que tem nesta pasta

```
autoscaling/
  instalar/
    instalar.sh                  instala e confere metrics-server + VPA (roda na VM)
    desinstalar.sh               remove só o que esta atividade criou
    metrics-server/              kustomization: manifesto oficial v0.9.1 + ajuste para o minikube
  politicas/
    gerar.py                     gera os 12 YAMLs abaixo a partir de uma tabela única
    <app>/hpa-1-padrao.yaml      HPA: CPU 70%, comportamento padrão do Kubernetes
    <app>/hpa-2-agressiva.yaml   HPA: CPU 40%, sobe mais rápido e devolve réplicas depois de 1 min
    <app>/vpa-1-recreate.yaml    VPA: aplica a recomendação recriando o pod
    <app>/vpa-2-inplace.yaml     VPA: aplica a recomendação no pod em execução (resize in-place)
  experimento/
    experimento.sh               roda um experimento (app x política), do preparo à coleta
    rodar_todos.sh               roda os 15 e gera a análise
    coletor.py                   roda na VM: estado do cluster a cada 5 s
    agregar_k6.py                resume a saída bruta do k6 em janelas de 5 s e por etapa
    restaurar.sh                 devolve o cluster ao estado base se um experimento for interrompido
  analisar.py                    tabelas e gráficos
  results/<app>/<experimento>/   dados de cada experimento (k6.json, k6_serie.csv, k6_etapas.csv, coleta.jsonl,
                                 eventos.json, politica.yaml, objetos_finais.yaml, rede.json)
  results/_analise/              tabelas e gráficos finais
  results/_instalacao/           saída da instalação, da migração da bolsa e do ajuste do updater
  results/_vpa-limiar-12h/       1ª rodada do VPA no cofre, com o updater padrão: o VPA não aplicou nada
  results/_descartados/          experimentos refeitos por queda de rede (ver critério de validade)
```

A saída bruta do k6 (`k6_bruto.csv.gz`, uma linha por métrica de cada requisição, ~40 MB no total) fica fora do git (`.gitignore`); o que se versiona é o resumo dela em janelas de 5 s e por etapa, de onde saem todos os números e gráficos.

Os scripts de carga são os mesmos da atividade 2 (`loadtest/k6/`), com um perfil em escada acrescentado em `comum.js`. Os manifestos das apps continuam em `k8s/`.

## Arquitetura

```mermaid
flowchart LR
    subgraph NB["Notebook"]
        EXP["experimento.sh"]
        K6["k6<br/>(carga em escada)"]
        RES[("autoscaling/results/")]
    end
    LB["LB poi-atividades<br/>150.165.85.77<br/>:8124 :8224 :8324"]
    subgraph VM["VM do grupo (OpenStack)"]
        subgraph MK["minikube"]
            SVC["Services NodePort"]
            PODS["pods das apps"]
            MS["metrics-server"]
            HPA["controlador do HPA<br/>(kube-controller-manager)"]
            subgraph VPA["VPA"]
                REC["recommender"]
                UPD["updater"]
                ADM["admission controller"]
            end
        end
        COL["coletor.py"]
    end
    K6 -- "HTTP, conexão nova<br/>por requisição" --> LB --> SVC --> PODS
    MS -- "lê CPU/memória<br/>do kubelet a cada 15 s" --> PODS
    HPA -- "utilização de CPU" --> MS
    HPA -- "muda replicas" --> PODS
    REC -- "histórico de uso" --> MS
    UPD -- "despeja ou<br/>redimensiona" --> PODS
    ADM -- "aplica a recomendação<br/>nos pods novos" --> PODS
    COL -- "API do Kubernetes<br/>a cada 5 s" --> MK
    EXP -- "ssh: kubectl, coletor" --> VM
    EXP --> K6
    K6 --> RES
    COL --> RES
```

A carga sai do notebook pelo mesmo caminho de um usuário de fora: IP público do LB, listener do grupo e NodePort do Service. Como na atividade 2, o gerador de carga fica fora da máquina medida, senão disputaria CPU com os pods e o HPA/VPA reagiria a uma carga contaminada pelo próprio k6. O notebook também comanda o cluster por SSH (aplica políticas, liga o coletor, traz os resultados).

### Como cada mecanismo decide

**HPA.** A cada 15 s, o controlador lê no metrics-server o uso de CPU de cada pod, divide pelo request de CPU do pod (isso é a *utilização*) e calcula:

```
réplicas desejadas = ceil( réplicas atuais × utilização média / utilização alvo )
```

Com alvo de 70% e utilização média de 140%, ele pede o dobro de réplicas. O campo `behavior` limita a velocidade dessa mudança: quanto pode subir ou descer por período e por quanto tempo a recomendação precisa se manter antes de reduzir (a *janela de estabilização*). A utilização é relativa ao **request**, então o HPA depende de os pods declararem um request de CPU coerente.

**VPA.** São três componentes:

- O **recommender**, a cada minuto, lê o uso de cada container no metrics-server e o acumula em histogramas que perdem peso com o tempo (meia-vida de 24 h). A recomendação de CPU é o percentil 90 do uso e a de memória é o pico, as duas com margem de 15%. Com pouco histórico, a confiança é baixa e o intervalo aceitável fica largo: o limite inferior (*lowerBound*) é próximo do uso atual e o superior (*upperBound*) é muito alto.
- O **updater**, a cada minuto, compara o request de cada pod com esse intervalo. Se o request estiver fora dele, aplica a recomendação: no modo `Recreate` despeja o pod, e no modo `InPlaceOrRecreate` pede ao kubelet para redimensionar o container sem reiniciá-lo.
- O **admission controller** é um webhook que, quando um pod é criado, troca os requests e limits do manifesto pela recomendação atual. É assim que o pod recriado pelo `Recreate` nasce com os recursos novos.

Uma consequência importante para os testes: no começo, o upperBound é altíssimo e o VPA praticamente **só aumenta** recursos. Reduzir exige dias de histórico, mais do que dura um experimento.

**O ajuste que fez o VPA agir num teste de minutos.** Por padrão, o updater só mexe num pod com menos de 12 h de vida se o request estiver **fora** do intervalo [lowerBound, upperBound]. Com pouco histórico esse intervalo é largo: no cofre ele foi de ~100m a 1400m, e o request de 500m ficou dentro dele o teste inteiro. A primeira rodada do cofre com VPA mostrou isso: a recomendação subiu de 100m para 1168m, mas os pods ficaram em 500m do começo ao fim, e o log do updater repetia *"Not updating a short-lived pod, request within recommended range"*. Esses dois experimentos estão guardados em [`results/_vpa-limiar-12h/`](results/_vpa-limiar-12h/) como evidência. A flag `--in-recommendation-bounds-eviction-lifetime-threshold` controla esse prazo. O `instalar.sh` a configura em **1m** no `vpa-updater`; a partir daí, depois do primeiro minuto de vida, o pod é atualizado sempre que a recomendação difere mais de 10% do request (`--pod-update-threshold=0.1`, o padrão). Num cluster de produção os pods vivem dias e o padrão de 12 h faz sentido; aqui, sem o ajuste, o VPA seria só um recomendador.

## Instalação do metrics-server e do VPA

O HPA já vem no Kubernetes (o controlador faz parte do `kube-controller-manager`), mas depende das métricas de uso, que o cluster não tem sem o metrics-server. O VPA não vem no Kubernetes; é um projeto à parte (`kubernetes/autoscaler`).

Tudo é feito por um script, que roda **na VM**, de dentro do repositório:

```bash
ssh -p 2224 ubuntu@150.165.85.77
cd ~/POI-lab-01 && git pull
autoscaling/instalar/instalar.sh
```

O que ele faz, e por quê:

1. **Confere o cluster**: a versão do Kubernetes decide a versão do VPA. O modo de resize in-place, usado pela política `vpa-2`, exige Kubernetes 1.33 ou mais novo.
2. **metrics-server v0.9.1**: aplica o manifesto oficial da versão com uma kustomization (`instalar/metrics-server/`) que acrescenta só uma flag, `--kubelet-insecure-tls`. O kubelet do minikube usa um certificado autoassinado, sem o IP do nó; sem essa flag o metrics-server recusa a conexão e `kubectl top` responde "Metrics API not available". A resolução já é de 15 s no manifesto oficial (`--metric-resolution=15s`), o mesmo período do laço do HPA. Se o cluster já tiver um metrics-server (o addon do minikube, por exemplo), o script não mexe nele e só confere se ele funciona.
3. **VPA**: clona `kubernetes/autoscaler` na tag da versão compatível e roda `hack/vpa-up.sh`, que cria os CRDs (`VerticalPodAutoscaler` e `VerticalPodAutoscalerCheckpoint`), as permissões (RBAC), os três Deployments em `kube-system`, o certificado do admission controller e o `MutatingWebhookConfiguration`. Versões escolhidas pela tabela de compatibilidade do projeto:

   | Kubernetes | VPA |
   |---|---|
   | 1.36 a 1.38 | 1.8.1 |
   | 1.35 | 1.7.3 |
   | 1.34 | 1.6.0 |
   | 1.33 | 1.5.1 |

4. **Ajusta o updater do VPA** com `--in-recommendation-bounds-eviction-lifetime-threshold=1m`, para que ele aplique recomendações em pods com menos de 12 h de vida (o porquê está em [Como cada mecanismo decide](#como-cada-mecanismo-decide)).
5. **Confere** que a API de métricas responde (`kubectl top`), que os componentes estão prontos e que os CRDs e o webhook existem.

O script é idempotente e **não apaga nada**: se já existir um VPA de outra versão, ele para e avisa em vez de removê-lo.

Resultado na VM do grupo (log completo em [`results/_instalacao/instalar.log`](results/_instalacao/instalar.log)):

| Item | Valor |
|---|---|
| Cluster | minikube, 1 nó, Kubernetes v1.37.0, containerd 2.3.4 |
| Nó (alocável) | 4 CPUs, 7,8 GiB de RAM |
| metrics-server | v0.9.1 (`registry.k8s.io/metrics-server/metrics-server:v0.9.1`) com `--kubelet-insecure-tls` |
| VPA | 1.8.1: `vpa-recommender`, `vpa-updater` (com `--in-recommendation-bounds-eviction-lifetime-threshold=1m`, ver acima), `vpa-admission-controller` em `kube-system` |
| CRDs | `verticalpodautoscalers.autoscaling.k8s.io`, `verticalpodautoscalercheckpoints.autoscaling.k8s.io` |
| Webhook | `vpa-webhook-config` (MutatingWebhookConfiguration) |

Para conferir a qualquer momento:

```bash
kubectl top nodes                                   # metrics-server respondendo
kubectl -n kube-system get deploy metrics-server vpa-recommender vpa-updater vpa-admission-controller
kubectl api-resources | grep -i verticalpod         # CRDs do VPA
```

Para desfazer, `autoscaling/instalar/desinstalar.sh` remove só as políticas desta atividade (label `politica`). O VPA e o metrics-server só saem com `REMOVER_VPA=1` e `REMOVER_METRICS_SERVER=1`, e o metrics-server só se for o que este script instalou.

## Ajustes nos manifestos da 5.1

Duas mudanças nos manifestos de `k8s/`, as duas necessárias para que o autoscaling faça sentido:

**Bolsa: de StatefulSet para Deployment com um volume compartilhado.** Na 5.1 a bolsa era um StatefulSet com `volumeClaimTemplates`, que cria um PVC **para cada réplica**. Com o HPA criando réplicas, cada pod teria o próprio banco SQLite: um investidor criado num pod não existiria nos outros (404) e o saldo ficaria espalhado. Agora todas as réplicas montam o mesmo PVC. Isso é seguro porque a app já foi escrita para vários processos escreverem nos mesmos arquivos (ela roda 4 workers): toda escrita no SQLite abre a transação com `BEGIN IMMEDIATE`, em modo WAL, e o livro-caixa é protegido por `flock`. Para o kernel, pods no mesmo nó são só mais processos abrindo o mesmo arquivo. Isso vale porque o minikube tem um nó só; num cluster com vários nós seria preciso um volume `ReadWriteMany` ou trocar o SQLite por um servidor de banco.

**Cofre: `WORKERS` de 1 para 2.** O cofre é Python puro e cada worker fica preso a cerca de 1 núcleo pelo GIL. Com 1 worker, o pod nunca usaria mais de 1 CPU, por mais que o VPA aumentasse o limite: o VPA não teria o que dar. Com 2 workers o pod aproveita até 2 núcleos. Enquanto o limite for de 1 CPU, os dois dividem essa cota, e o HPA vê a mesma utilização de antes.

**Como a troca foi feita no cluster** (log em [`results/_instalacao/migracao.log`](results/_instalacao/migracao.log)), sem perder os dados da bolsa:

1. Backup do volume da bolsa antes de tudo (`tar` do diretório de dados na VM).
2. Remoção do StatefulSet e do Service headless que só ele usava. O PVC `data-bolsa-ficticia-0` **fica**, porque a política de retenção do StatefulSet é `Retain`.
3. Criação do Deployment montando **o mesmo PVC pelo nome**, com os dados da 5.1 intactos.
4. Aplicação do cofre com `WORKERS=2`.

Um detalhe que apareceu: o Deployment da galeria estava com um rollout parado havia 10 dias (o pod novo não cabia no nó ao lado do antigo, 3,35 + 1 CPU de requests em 4 disponíveis). Para destravar, o cofre ficou com 0 réplicas por alguns segundos. A bolsa e o cofre ficaram fora do ar por cerca de 30 a 40 s durante a migração.

## Políticas de provisionamento

Os 12 manifestos são gerados por `politicas/gerar.py` a partir de uma tabela única, para que as três apps recebam exatamente as mesmas regras e só mudem os limites que dependem do tamanho de cada uma. Todos têm os labels `app` e `politica`, que os scripts usam para nunca mexer em nada que não seja desta atividade.

### HPA

| | `hpa-1-padrao` | `hpa-2-agressiva` |
|---|---|---|
| métrica | CPU, 70% do request | CPU, 40% do request |
| réplicas | 1 a máx. (tabela abaixo) | 1 a máx. |
| subida | sem espera; dobra ou +4 pods a cada 15 s (o maior) | sem espera; triplica ou +4 pods a cada 15 s |
| descida | só depois de 5 min de recomendação baixa; pode cair 100% a cada 15 s | depois de 1 min; 1 pod a cada 30 s |
| ideia | o comportamento padrão do Kubernetes, escrito por extenso | mais folga por réplica (escala antes de a CPU apertar) e devolve recursos cedo |

A `hpa-1` é o que se ganha sem ajuste nenhum. A `hpa-2` troca custo por desempenho: com alvo de 40%, cada réplica trabalha com folga, então a latência deve ficar mais baixa, mas com mais pods reservados. A descida rápida devolve o recurso cedo, com o risco de oscilar se a carga voltar.

### VPA

| | `vpa-1-recreate` | `vpa-2-inplace` |
|---|---|---|
| modo | `Recreate` | `InPlaceOrRecreate` |
| como aplica | despeja o pod; o novo nasce com a recomendação (admission controller) | redimensiona o container em execução; recria só se não for possível |
| recursos controlados | CPU e memória, requests e limits (mantém a proporção limit/request do manifesto) | igual |
| `minReplicas` | 1 | 1 |
| limites mín./máx. | tabela abaixo | igual |

A única diferença entre as duas é **como** a recomendação chega ao pod, para isolar o custo da recriação. O `minReplicas: 1` é necessário porque o updater, por padrão (`--min-replicas=2`), não mexe em Deployments com uma réplica só, para não derrubar a única cópia da app. Como a galeria e a bolsa rodam com 1 réplica, sem esse ajuste o VPA só recomendaria e nunca aplicaria nada.

### Limites por app

| App | Perfil | Base (5.1) por pod | HPA: réplicas máx. | VPA: mínimo | VPA: máximo |
|---|---|---|---|---|---|
| cofre-digital | CPU | 2 réplicas, req. 500m / 256Mi, lim. 1 / 512Mi | 5 | 500m / 256Mi | 1400m / 512Mi |
| galeria-filtros | memória | 1 réplica, req. 1 / 1536Mi, lim. 2 / 2Gi | 2 | 1 / 1536Mi | 2500m / 3Gi |
| bolsa-ficticia | disco | 1 réplica, req. 500m / 512Mi, lim. 2 / 1Gi | 4 | 500m / 512Mi | 2 / 1Gi |

Os máximos saem da capacidade do nó (4 CPUs e 7,8 GiB, dos quais ~0,7 CPU já é usado pelo próprio Kubernetes):

- **Cofre**: 5 réplicas × 500m = 2,5 CPUs de requests, o que cabe com folga. O máximo do VPA (1,4 CPU por pod × 2 pods) é o equivalente, em CPU total, ao que o HPA pode dar.
- **Galeria**: cada pod pede 1 CPU e 1,5 GiB, então só cabem 2. O VPA pode subir a memória até 3 GiB, o que dá espaço para o cache crescer, que é o recurso que importa nessa app.
- **Bolsa**: 4 réplicas × 500m. O gargalo é o disco, que é um só e é compartilhado, então mais réplicas não aumentam o que o disco aguenta; o teste mostra isso.

O mínimo do VPA é o próprio request do manifesto base: o VPA só **cresce** a partir do dimensionamento da 5.1. Sem isso, com a app ociosa no repouso antes da carga, ele encolheria o pod até o mínimo (o alvo de CPU de um pod parado fica em ~25m) e a carga chegaria num pod de 100m. O teste mediria "VPA partindo do zero", e não a comparação justa com o HPA, que parte da mesma base e acrescenta réplicas.

HPA e VPA nunca rodam juntos na mesma app: a documentação do VPA avisa que os dois não devem atuar sobre a mesma métrica (CPU ou memória), porque um anularia o outro. Por exemplo, o VPA aumenta o request, a utilização relativa ao request cai e o HPA remove réplicas.

## Metodologia dos testes de carga

### Cenários

São 3 apps × 5 configurações = **15 experimentos**:

| Experimento | O que roda na app |
|---|---|
| `base` | o manifesto da 5.1, fixo: nenhum autoscaler (referência) |
| `hpa-1`, `hpa-2` | a mesma base + a política de HPA |
| `vpa-1`, `vpa-2` | a mesma base + a política de VPA |

### Perfil de carga

Cada experimento é uma única execução do k6 que passa por cinco patamares seguidos, com 10 s de rampa antes de cada um:

| Etapa | Duração | cofre-digital | galeria-filtros | bolsa-ficticia |
|---|---|---|---|---|
| `baixa` | 2 min | 2 usuários | 10 | 25 |
| `media` | 3 min | 4 | 40 | 100 |
| `alta` | 3 min | 8 | 80 | 200 |
| `pico` | 3 min | 16 | 160 | 400 |
| `final` | 5 min | 2 | 10 | 25 |

Cada etapa dobra a demanda da anterior (até 16× entre `baixa` e `pico`). São 16 min de carga, mais 50 s de rampas e 30 s de cauda coletando depois que a carga termina.

O formato é o mesmo nas três apps: dois minutos de aquecimento, três degraus de três minutos cada e cinco minutos de volta ao nível baixo. Esses cinco minutos finais existem para mostrar a **descida**: a `hpa-1` só começa a devolver réplicas depois de 5 min de recomendação baixa, então a duração foi escolhida para que a diferença entre as duas políticas de HPA apareça. Os números de usuários seguem a escala calibrada na atividade 2 para cada app e foram ajustados num piloto para que o nível baixo caiba folgado numa réplica e o pico passe da capacidade da base (seção [Calibração](#calibração)).

Cada usuário virtual repete as mesmas requisições da atividade 2 (mistura de endpoints de cada app), com 0,5 a 1,5 s de pausa entre elas.

### Calibração

Antes da rodada final, um piloto curto por app mediu quanto cada requisição custa nesta VM, para escolher os degraus:

| App | O que limita | Medido no piloto |
|---|---|---|
| cofre-digital | CPU | ~430 m·s de CPU por requisição; a base (2 pods de 500m) satura em ~4,7 req/s |
| galeria-filtros | CPU para aplicar filtros, memória para o cache | ~30 m·s por requisição; um pod satura em ~65 req/s com 100 usuários (CPU 1,9 de 2), acerto do cache ~53%, 1,5 GiB de memória |
| bolsa-ficticia | disco (fsync do SQLite e do livro-caixa) | vazão trava em ~106 req/s a partir de 200 usuários, com só ~0,57 CPU usada |

Esta VM é cerca de 3,5× mais lenta que a da atividade 2 no cofre, por isso o cofre usa poucos usuários. Um último piloto confirmou que a carga se espalha pelas réplicas que o HPA cria: com 5 pods do cofre, cada um ficou entre 110 e 620m de CPU, alternando ao longo do tempo, sem nenhum parado.

### Preparação de cada experimento

O `experimento.sh` deixa o cluster sempre no mesmo estado antes da carga:

1. **Remove** qualquer HPA/VPA desta atividade sobre a app (`-l app=<app>,politica`).
2. **Isola** a app: as outras duas ficam com 0 réplicas durante o experimento e voltam ao fim. Na atividade 2 cada app rodava sozinha na VM, e aqui vale o mesmo. Senão o HPA de uma app disputaria a CPU do nó com a carga ociosa das outras, e as políticas não seriam comparáveis.
3. **Reaplica o manifesto base e recria os pods.** Assim os pods começam com os recursos da 5.1, mesmo que um VPA anterior os tenha mudado, e com o estado limpo (o cache da galeria vazio).
4. **Zera o estado da app**: na bolsa, `POST /admin/reset` (banco e livro-caixa vazios).
5. Nos experimentos de VPA, **zera o histórico do recommender**: apaga os checkpoints das nossas políticas e reinicia o `vpa-recommender`. O recommender guarda em memória o uso de todos os pods com os mesmos labels. Sem isso, o `vpa-2` herdaria o histórico de carga do `vpa-1` e já começaria com a recomendação pronta.
6. **Aplica a política**, espera o LB ver a app saudável (3 respostas seguidas em `/health`) e, no HPA, espera a primeira medida de CPU.
7. **Mede o piso de latência da rede** até o LB (`rede.json`) e **repousa 60 s**.

No fim, devolve o cluster ao estado base: sem política, manifesto reaplicado e as três apps de pé.

### Uma conexão nova por requisição

O k6 roda com `noConnectionReuse` (`NOVA_CONEXAO=1`). O kube-proxy balanceia por **conexão TCP**, não por requisição. Com conexões persistentes (o padrão do k6 e dos navegadores), cada usuário ficaria preso ao pod que atendeu sua primeira conexão, e as réplicas que o HPA cria depois quase não receberiam carga. O HPA ia parecer inútil por um motivo que não tem nada a ver com ele. Abrir uma conexão por requisição distribui a carga entre as réplicas como um balanceador por requisição faria. O custo é um handshake TCP a mais por requisição. Esse handshake **não entra** na latência que o k6 reporta (`http_req_duration` conta só envio, espera e recebimento; a conexão fica em `http_req_connecting`), então o piso de rede embutido em cada latência é de **um** tempo de ida e volta até o LB, cerca de 113 ms a partir do notebook. Medimos esse piso antes de cada experimento (`rede.json`): ele é constante e igual em todos os experimentos.

### O que é coletado

| Fonte | Frequência | O que |
|---|---|---|
| k6 (notebook) | cada requisição | latência, status, checks; resumido em janelas de 5 s (`k6_serie.csv`) e por etapa (`k6_etapas.csv`) |
| `coletor.py` (VM) | 5 s | por pod: fase, pronto, reinícios, requests/limits do spec **e os efetivamente aplicados** (diferem durante um resize in-place), uso de CPU e memória (metrics-server); Deployment: réplicas; HPA: utilização medida e réplicas desejadas; VPA: recomendação (target, lowerBound, upperBound); nó: uso e alocável |
| eventos do Kubernetes | fim do teste | escalas do HPA, despejos e resizes do VPA, criação de pods (`eventos.json`) |

O coletor fala com a API por um `kubectl proxy` local, em vez de rodar um `kubectl` por consulta, para gastar o mínimo de CPU no nó medido. Os tempos do k6 (relógio do notebook) e do coletor (relógio da VM) se alinham porque os dois usam NTP. O script confere a diferença antes de começar e aborta se ela passar de 2 s.

### Métricas derivadas

- **CPU reservada**: soma dos requests de CPU dos pods vivos. É o que o cluster bloqueia para a app, ou seja, o custo. Acumulada no tempo vira **núcleo·min**.
- **Eficiência**: CPU usada / CPU reservada. Acima de 100% quer dizer que a app usa mais do que reservou (permitido até o limit, mas sem garantia).
- **Tempo de reação**: segundos entre o início do degrau `media` e a primeira mudança de capacidade (réplicas ou requests).
- **Acerto do cache da galeria visto pelo cliente**: `GET /filtro` com 200 (acerto) ou 404 (a imagem não está no cache do pod que respondeu).

### Critério de validade e experimentos descartados

Um experimento só conta se as falhas vierem da app ou do autoscaler, e não do caminho de rede. `analisar.py` conta as janelas de 5 s com usuários ativos, **nenhuma resposta** e algum pod pronto segundo o coletor (coluna `janelas_sem_resposta_pod_pronto` de `resumo_experimentos.csv`). Se o pod estava pronto e nada voltou, a carga não chegou ao cluster. As janelas sem pod pronto (as recriações do VPA) não contam, porque aí a queda é efeito da política. Em todos os experimentos apresentados a contagem é **0**; dois experimentos da primeira rodada tiveram 19 e 8:

| Experimento | O que aconteceu | O que foi feito |
|---|---|---|
| `bolsa-ficticia/base` | ~2 min sem nenhuma conexão completada no degrau `media`: 199 `dial: i/o timeout`. O pod estava pronto, sem reinício, e a CPU dele caiu para ~10m, ou seja, as requisições não chegavam | repetido |
| `bolsa-ficticia/vpa-2` | ~20 s sem resposta no degrau `media`, com o pod saudável; o resize in-place aconteceu 2 min depois, sem relação | repetido |

As execuções originais estão em [`results/_descartados/queda-de-rede/`](results/_descartados/queda-de-rede/), como evidência.

### Segurança: não mexer no que não é nosso

O projeto do OpenStack e o LB `poi-atividades` são compartilhados pela turma. Nenhum script desta atividade usa a CLI do OpenStack: o LB só recebe o tráfego de teste nas portas do grupo 24. Dentro do cluster, os scripts só apagam objetos com os labels desta atividade, e `desinstalar.sh` só remove o VPA ou o metrics-server se isso for pedido explicitamente.

## Resultados

Todos os números abaixo vêm de `results/_analise/` (gerado por `analisar.py`): `resumo_experimentos.csv` tem o teste inteiro, `resumo_etapas.csv` tem cada patamar (sem a rampa de 10 s). Os gráficos são de três tipos:

- **linha do tempo** (`linha_do_tempo_hpa.png`, `linha_do_tempo_vpa.png`): a carga, a vazão, a latência p95, as réplicas ou os recursos por pod e a CPU usada, em janelas de 5 s, com a base tracejada por baixo;
- **por etapa** (`etapas.png`): a média de cada patamar, lado a lado para os 5 experimentos;
- **comparativo** (`comparativo.png`): o teste inteiro, as 3 apps × 5 experimentos.

Duas leituras valem para todas as apps:

- A p95 do **teste inteiro** mistura 2 min de carga baixa e 5 min de volta ao baixo com 9 min de degraus. Por isso as tabelas por etapa (o patamar `pico`, principalmente) mostram melhor o efeito de cada política.
- Os ~110–170 ms do piso de rede (um RTT até o LB) estão dentro de toda latência. Uma p95 de ~200 ms na galeria quer dizer que o servidor respondeu em ~90 ms.

![Comparativo](results/_analise/comparativo.png)

### cofre-digital (CPU)

| Patamar `pico` (16 usuários) | base | hpa-1 | hpa-2 | vpa-1 | vpa-2 |
|---|---|---|---|---|---|
| vazão (req/s) | 3,3 | **7,7** | 7,3 | 6,8 | 7,2 |
| latência p95 (ms) | 11 565 | **2 464** | 2 823 | 3 129 | 2 688 |
| capacidade | 2 pods × 500m | 5 pods × 500m | 5 pods × 500m | 2 pods, ~1,2 CPU cada | 2 pods, ~1,1 CPU cada |
| CPU reservada (núcleos) | 1,0 | 2,5 | 2,5 | 2,35 | 2,17 |

| Teste inteiro | base | hpa-1 | hpa-2 | vpa-1 | vpa-2 |
|---|---|---|---|---|---|
| requisições | 2 128 | 3 171 | 3 163 | 2 916 | 3 014 |
| falhas | 0 | 1 (0,03%) | 0 | 1 (0,03%) | 0 |
| CPU reservada (núcleo·min) | 16,8 | 34,7 | 35,3 | 31,7 | 32,1 |
| CPU usada / reservada | 93% | 58% | 58% | 53% | 59% |
| tempo de reação (s) | — | 45 | 45 | 70 | 75 |
| pods criados / resizes in-place | — | 3 / 0 | 4 / 0 | 7 / 0 | 0 / 9 |

![cofre: HPA](results/_analise/cofre-digital/linha_do_tempo_hpa.png)
![cofre: VPA](results/_analise/cofre-digital/linha_do_tempo_vpa.png)

Médias por etapa, os 5 experimentos lado a lado: [`etapas.png`](results/_analise/cofre-digital/etapas.png).

**O que se vê:**

- **Sem autoscaling a app satura.** A partir do degrau `alta` a CPU dos dois pods fica no limite (1 CPU cada), a vazão para em ~3,3 req/s e a p95 passa de 11 s no pico: as requisições esperam na fila.
- **O HPA mais que dobra a vazão no pico** (3,3 → 7,7 req/s) e corta a p95 em quase 5×. Ele chega ao teto de 5 réplicas ainda no degrau `alta` e a CPU usada sobe até ~3 núcleos, que é o que a carga pede.
- **As duas políticas de HPA chegam ao mesmo lugar**, porque a carga do pico pede mais do que as 5 réplicas permitidas. A diferença está nas bordas. A `hpa-2` (alvo 40%) já tinha ido a 5 réplicas no degrau `media`, com p95 1,4 s contra 1,7 s da `hpa-1`. Na descida, a `hpa-2` começa a devolver réplicas 1,8 min depois do fim do pico (1 min de janela mais o atraso da métrica, que é a média dos últimos ~30 s) e para em 3, que é o que a carga baixa pede com alvo de 40%. A `hpa-1` segura as 5 pelos 5 min da janela de estabilização e só cai 5,5 min depois do pico, com o teste já acabando. Na média da etapa `final`: 3,7 contra 5,0 réplicas.
- Um detalhe da `hpa-2`: ela começou o teste com **1** réplica, não 2. No repouso a CPU ficou abaixo do alvo e o HPA desceu até o `minReplicas: 1`. Como o cofre é rápido para iniciar, isso não pesou na etapa `baixa`.
- **O VPA chega perto do HPA, mas mais tarde.** O recommender trabalha com o percentil 90 de um histograma que precisa de alguns minutos de amostras; o alvo de CPU sobe em degraus, um por minuto (pontilhado no gráfico), e o updater só age no ciclo seguinte. O primeiro aumento veio ~70 s depois do início do degrau `media`, contra ~45 s do HPA. No pico, com ~1,1–1,2 CPU por pod, a vazão ficou em 6,8–7,2 req/s.
- **Recreate × in-place.** O `vpa-1` despejou pods 7 vezes; cada pod novo leva alguns segundos para ficar pronto, e nesses momentos o outro pod carrega tudo (a CPU usada mostra os buracos). O `vpa-2` fez 9 redimensionamentos **sem recriar nem reiniciar** nenhum container, e ficou à frente do `vpa-1` em vazão e latência.
- **O VPA não devolve recursos depois do pico.** Na etapa `final` os pods ficaram com ~1,3–1,4 CPU cada (2,6–2,8 núcleos reservados), mais do que o HPA no mesmo momento. Com poucos minutos de histórico ele nunca reduz (ver [Como cada mecanismo decide](#como-cada-mecanismo-decide)).

### galeria-filtros (memória)

| Patamar `pico` (160 usuários) | base | hpa-1 | hpa-2 | vpa-1 | vpa-2 |
|---|---|---|---|---|---|
| vazão (req/s) | 69,3 | 123,6 | **124,6** | 114,4 | 123,5 |
| latência p95 (ms) | 1 722 | 284 | 280 | 320 | **279** |
| capacidade | 1 pod, 1 CPU / 1,5 GiB | 2 pods | 2 pods | 1 pod, ~2,1 CPU / 2,0 GiB | 1 pod, ~2,1 CPU / 1,8 GiB |
| memória reservada (GiB) | 1,5 | 3,0 | 3,0 | 2,0 | **1,8** |
| acerto do cache | 53% | 52% | 52% | **66%** | 51% |

| Teste inteiro | base | hpa-1 | hpa-2 | vpa-1 | vpa-2 |
|---|---|---|---|---|---|
| requisições | 34 370 | 45 242 | 45 453 | 41 909 | 45 206 |
| falhas | 0,01% | 0,00% | 0,01% | **0,07%** | 0,00% |
| CPU reservada (núcleo·min) | 16,8 | 31,1 | 27,7 | 30,6 | 29,8 |
| memória reservada (GiB·min) | 25,3 | 46,6 | 41,5 | 32,4 | **29,5** |
| tempo de reação (s) | — | 30 | 25 | 55 | 85 |
| pods criados / resizes in-place | — | 1 / 0 | 1 / 0 | 4 / 0 | 0 / 6 |

![galeria: HPA](results/_analise/galeria-filtros/linha_do_tempo_hpa.png)
![galeria: VPA](results/_analise/galeria-filtros/linha_do_tempo_vpa.png)

Médias por etapa, os 5 experimentos lado a lado: [`etapas.png`](results/_analise/galeria-filtros/etapas.png).

**O que se vê:**

- **A base satura no pico**: 1 pod com 2 CPUs de limite faz ~69 req/s e a p95 vai a 1,7 s.
- **O HPA resolve, mas paga em memória.** Com 2 réplicas a vazão quase dobra (124 req/s) e a p95 fica em 280 ms. Só que cada réplica nova é um pod inteiro de 1,5 GiB: a memória reservada dobra (3 GiB) e o cache não melhora, porque cada pod tem o seu e metade das requisições cai no pod que não tem a imagem (o acerto fica em ~52%). Para uma app limitada por memória, escalar horizontalmente multiplica justamente o recurso caro. O teto de 2 réplicas também é do nó: uma terceira de 1 CPU não caberia.
- **O VPA in-place (`vpa-2`) empata com o HPA com 1 pod só**: 123,5 req/s e p95 279 ms no pico, reservando 1,8 GiB em vez de 3 GiB. No teste inteiro foram 29,5 GiB·min contra 41,5–46,6 do HPA, 29–37% menos memória. Foram 6 redimensionamentos sem nenhuma recriação.
- **O VPA Recreate (`vpa-1`) mostra o custo da recriação** numa app com 1 réplica: são 4 despejos, e em cada um a galeria fica ~10–15 s sem nenhum pod pronto (o coletor amostra a cada 5 s; no gráfico, a vazão vai a zero e a p95 passa de 10 s). Daí as falhas (0,07%, a maior entre as configurações) e a vazão menor no pico.
- **Mas só o Recreate faz o cache crescer.** A capacidade do cache é calculada **quando o processo inicia** (40% do limite de memória do container). O pod recriado nasce com mais memória e um cache maior: o acerto subiu de ~50% para 66% no pico e 78% no fim. No in-place a memória do container cresce, mas o processo já calculou o tamanho do cache e não o refaz, e o acerto fica em ~51%. É um exemplo de que o resize in-place só ajuda apps que usam o recurso novo **sem reiniciar**.
- **Na descida, de novo, o VPA não devolve nada**: o pod termina com 2,5 CPUs e ~2–2,4 GiB. A `hpa-2` volta a 1 réplica 1,8 min depois do pico; a `hpa-1`, 5,5 min depois.

### bolsa-ficticia (disco)

| Patamar `pico` (400 usuários) | base | hpa-1 | hpa-2 | vpa-1 | vpa-2 |
|---|---|---|---|---|---|
| vazão (req/s) | 104,7 | 105,7 | 105,3 | 108,4 | 108,3 |
| latência p50 (ms) | 2 169 | 887 | 230 | 2 162 | 2 271 |
| latência p95 (ms) | 8 020 | 10 196 | 13 098 | 7 584 | **7 479** |
| falhas | 0,02% | 0,08% | 0,54% | 0,01% | 0,01% |
| capacidade | 1 pod × 500m | 2 pods | ~4 pods | 1 pod, 0,76 CPU | 1 pod, 0,72 CPU |
| CPU usada (núcleos) | 0,64 | 0,70 | 0,82 | 0,65 | 0,64 |

| Teste inteiro | base | hpa-1 | hpa-2 | vpa-1 | vpa-2 |
|---|---|---|---|---|---|
| requisições | 63 510 | 63 601 | 63 910 | 61 856 | 63 989 |
| falhas | 0,01% | 0,03% | 0,17% | **0,39%** | 0,01% |
| CPU reservada (núcleo·min) | 8,4 | 15,5 | **21,3** | 10,8 | 10,6 |
| CPU usada / reservada | 76% | 44% | 35% | 54% | 60% |
| tempo de reação (s) | — | 40 | 25 | 250 | 240 |
| pods criados / resizes in-place | — | 1 / 0 | 3 / 0 | 2 / 0 | 0 / 2 |

![bolsa: HPA](results/_analise/bolsa-ficticia/linha_do_tempo_hpa.png)
![bolsa: VPA](results/_analise/bolsa-ficticia/linha_do_tempo_vpa.png)

Médias por etapa, os 5 experimentos lado a lado: [`etapas.png`](results/_analise/bolsa-ficticia/etapas.png).

**O que se vê:**

- **Nenhuma política aumenta a vazão.** Base, HPA e VPA param todos em ~105 req/s a partir de 200 usuários, o mesmo teto do piloto (seção [Calibração](#calibração)). O gargalo é o disco: cada operação faz `fsync` no SQLite e no livro-caixa, e só há um disco, compartilhado por todas as réplicas. A CPU usada nunca passa de ~0,8 núcleo.
- **O HPA escala porque olha a métrica errada.** Com request de 500m, os ~0,6 núcleo que a app usa já são 120% de utilização, acima dos dois alvos. A `hpa-1` sobe para 2 réplicas e a `hpa-2` para 4, reservando 2× e 2,5× a CPU da base sem nenhum ganho de vazão.
- **Mais réplicas pioram a cauda.** No pico, a p95 vai de 8,0 s (base) para 10,2 s (2 pods) e 13,1 s (4 pods), e as falhas sobem para 0,5% na `hpa-2`. Mais processos disputam o mesmo lock de escrita do SQLite (`BEGIN IMMEDIATE`) e o mesmo `flock`, então as escritas esperam mais na fila. A mediana melhora (2,2 s → 0,2 s) porque as leituras, que não precisam do lock, ganham workers. O resultado é uma distribuição em dois grupos: leituras rápidas e escritas cada vez mais lentas.
- **O VPA quase não age, e está certo.** A CPU usada mal passa do request; o alvo só ultrapassa 10% do request no degrau `alta`, ~4 min depois do início da carga, e a recomendação final é ~0,7–0,76 CPU. A memória não muda. A vazão e a latência ficam iguais às da base, com 25–30% a mais de CPU reservada.
- **Mas o Recreate custou caro mesmo assim.** Um dos 2 despejos do `vpa-1` caiu no degrau `alta`: a bolsa ficou sem pod pronto, a vazão do patamar caiu para 90 req/s e as falhas foram a 1,4% (0,39% no teste inteiro, a maior das cinco). O `vpa-2` fez a mesma mudança in-place, sem nenhuma falha a mais que a base.
- **Para uma app limitada por disco, a resposta certa é não escalar por CPU**: escalar exige mais disco (IOPS) ou outra arquitetura de persistência (um banco servidor em vez de SQLite num volume compartilhado). A métrica certa para um autoscaler seria a latência ou a fila de escrita, e não a CPU.


## Comparação e conclusões

| | cofre (CPU) | galeria (memória) | bolsa (disco) |
|---|---|---|---|
| melhor desempenho no pico | **HPA** (7,7 req/s, p95 2,5 s) | **HPA ≈ VPA in-place** (~124 req/s, p95 ~280 ms) | ninguém (~105 req/s em todos) |
| menor custo para esse desempenho | VPA in-place (2,2 núcleos no pico vs 2,5) | **VPA in-place** (1,8 GiB vs 3 GiB) | base (o resto só gasta mais) |
| pior escolha | base (satura) | VPA Recreate (recria a única réplica sob carga) | HPA agressivo (4× a CPU, pior cauda) |

**HPA × VPA, de modo geral:**

1. **O HPA reage mais rápido.** Foram 25–45 s, contra 55–250 s do VPA. O HPA olha a utilização dos últimos ~30 s e cria uma réplica com o tamanho já conhecido. O VPA precisa acumular amostras no histograma antes de mudar a recomendação, e com histórico zerado demora mais.
2. **O HPA devolve recursos e o VPA não.** Com a `hpa-2`, as réplicas voltaram 1,8 min depois do pico; com a `hpa-1`, 5,5 min depois. O VPA terminou todos os testes com os pods no tamanho do pico. Em carga que oscila, o HPA acompanha a demanda nos dois sentidos, e o VPA só ajusta para cima em escala de minutos (para baixo, em escala de dias).
3. **O VPA é mais eficiente quando o recurso caro não se divide.** Na galeria, cada réplica do HPA duplica 1,5 GiB de memória e um cache independente. O VPA in-place deu o mesmo desempenho com um pod só e 29–37% menos memória. Para apps limitadas por memória, crescer verticalmente é mais barato.
4. **O VPA tem teto: o tamanho de um nó (e, no cofre, o GIL do Python).** O cofre só aproveita CPU extra porque tem 2 workers por pod; com 1 worker o VPA não teria o que dar. O HPA escala até onde houver nós.
5. **O modo de atualização do VPA importa mais que a política.** O Recreate derruba o pod para aplicar a recomendação. Com 1 réplica isso é indisponibilidade (galeria: 4 quedas de ~10 s; bolsa: 1,4% de falhas num degrau). O in-place (`InPlaceOrRecreate`, GA no VPA 1.6+ e Kubernetes 1.33+) aplicou 17 mudanças nos três apps sem recriar nem reiniciar nenhum container. A ressalva aparece na galeria: o Recreate foi o único que fez o cache crescer, porque a app só lê o limite de memória quando inicia.
6. **Nenhum dos dois resolve um gargalo que não é CPU nem memória.** Na bolsa, o HPA por CPU escalou sem ganho e piorou a cauda; o VPA praticamente não mexeu. O autoscaler só ajuda se a métrica que ele observa for o gargalo real.

**Entre as políticas de HPA:** o alvo de 40% (`hpa-2`) escala antes e devolve mais cedo; o de 70% (`hpa-1`) segura réplicas 5 min a mais. Quando a carga passa do teto de réplicas (cofre, galeria) as duas chegam ao mesmo desempenho no pico, e a `hpa-2` só ganha nos degraus intermediários (cofre `media`: p95 1,4 s × 1,7 s) e no custo da descida. Quando o gargalo não é CPU (bolsa), a `hpa-2` é a pior configuração das cinco, por escalar mais.

**Recomendação por perfil:**

- **CPU-bound sem estado** (cofre): HPA. Um alvo de ~50–60% com a janela de descida padrão é um meio-termo entre as duas políticas testadas.
- **Memory-bound com cache** (galeria): VPA in-place para o dimensionamento, e réplicas fixas (ou um HPA com mínimo de 2) para disponibilidade. Se a app só lê o limite de memória ao iniciar, vale fazê-la ler de novo, ou aceitar o Recreate com 2+ réplicas e um PodDisruptionBudget.
- **Disk-bound** (bolsa): não escalar por CPU. O caminho é mais IOPS no volume ou trocar o SQLite compartilhado por um banco servidor; aí sim um HPA por latência ou fila faria sentido.
- **Nunca** VPA Recreate com 1 réplica sob carga, e nunca HPA e VPA na mesma métrica.

## Limitações

- **Um nó só.** O minikube tem 4 CPUs. Isso pôs teto nas duas abordagens: o HPA não passa de 5 réplicas no cofre e de 2 na galeria, e o VPA não passa de 1,4 CPU por pod no cofre. Num cluster real o HPA pode crescer além de um nó (com o cluster autoscaler), e o VPA nunca passa do tamanho de um nó.
- **Rede compartilhada até a VM.** A carga sai do notebook e passa pelo LB `poi-atividades`, compartilhado pela turma, e pela rede da universidade. Em quase todos os experimentos há de 1 a 4 conexões (entre milhares) que não abriram (`dial: i/o timeout`) enquanto o pod estava saudável. Duas vezes a queda foi longa (seção abaixo) e o experimento foi repetido.
- **VPA com pouco histórico.** Cada experimento começa com o histórico zerado, para que um não herde a carga do outro. Em produção o recommender teria dias de amostras: reagiria com uma recomendação já pronta e também reduziria recursos, o que aqui ele nunca chega a fazer. Por isso, o tempo de reação e o custo na descida do VPA medidos aqui são o pior caso dele.
- **O updater ajustado para minutos.** A flag `--in-recommendation-bounds-eviction-lifetime-threshold=1m` (ver [O ajuste que fez o VPA agir](#como-cada-mecanismo-decide)) faz o VPA agir em pods novos. Com o padrão de 12 h, ele só recomendaria durante um teste de 16 min (é o que mostra `results/_vpa-limiar-12h/`).
- **Uma execução por configuração.** Cada experimento rodou uma vez (16 min de carga, milhares de requisições). As diferenças grandes (base × autoscaling) são muito maiores que o ruído entre janelas. As pequenas, como `hpa-1` × `hpa-2` no pico ou `vpa-1` × `vpa-2` na bolsa, ficam dentro do que poderia mudar entre repetições.
- **HPA só por CPU.** As duas políticas de HPA usam CPU, a métrica que o metrics-server fornece. Para a galeria, limitada por memória, um HPA por memória seria possível, mas a memória da galeria cresce com o cache e quase não cai, e um HPA por memória só subiria. Para a bolsa, o ideal seria uma métrica de fila ou de latência (métricas customizadas, com Prometheus Adapter ou KEDA), fora do escopo desta atividade.
- **Latência medida do notebook.** Toda latência inclui ~110–170 ms de RTT até o LB. Isso desloca todos os números igualmente e não muda as comparações.

## Como reproduzir

Na VM (uma vez):

```bash
ssh -p 2224 ubuntu@150.165.85.77
cd ~/POI-lab-01 && git pull
autoscaling/instalar/instalar.sh
```

No notebook (precisa de `k6` e acesso SSH à VM):

```bash
autoscaling/experimento/experimento.sh cofre-digital hpa-1     # um experimento (~20 min)
caffeinate -i autoscaling/experimento/rodar_todos.sh            # os 15 (~5h) + análise
loadtest/.venv/bin/python autoscaling/analisar.py               # só refazer tabelas e gráficos
```

Para mudar uma política: edite a tabela em `politicas/gerar.py`, rode `python3 autoscaling/politicas/gerar.py` e apague a pasta do experimento em `results/` para que ele rode de novo.

## Roteiro da demonstração em sala

Uma demonstração de ~10 min, mostrando os dois mecanismos funcionando ao vivo no cofre (o efeito mais visível). Use três terminais.

**Terminal 1 (VM): estado inicial.**

```bash
ssh -p 2224 ubuntu@150.165.85.77
kubectl top nodes                                    # metrics-server funcionando
kubectl -n kube-system get deploy | grep -E 'metrics|vpa'
kubectl get deploy,pods -o wide
```

**HPA.** Na VM:

```bash
kubectl apply -f ~/POI-lab-01/autoscaling/politicas/cofre-digital/hpa-2-agressiva.yaml
kubectl get hpa -w                                   # deixe aberto: TARGETS e REPLICAS mudando
```

No terminal 2 (VM), as réplicas surgindo:

```bash
watch -n 2 'kubectl top pods -l app=cofre-digital; kubectl get pods -l app=cofre-digital'
```

No terminal 3 (notebook), carga de 8 usuários por 4 min:

```bash
k6 run -e ETAPAS=demo:8:4m -e NOVA_CONEXAO=1 -e BASE_URL=http://150.165.85.77:8124 loadtest/k6/cofre_digital.js
```

Em ~30 s a utilização passa de 40% e o HPA sobe para 3 e depois 5 réplicas. Ao parar a carga, a `hpa-2` devolve 1 pod a cada 30 s depois de 1 min. Para explicar a decisão: `kubectl describe hpa cofre-digital-hpa-2-agressiva` (seção *Events* e *Conditions*). Depois, remova:

```bash
kubectl delete hpa -l app=cofre-digital,politica
```

**VPA.** Na VM:

```bash
kubectl apply -f ~/POI-lab-01/autoscaling/politicas/cofre-digital/vpa-2-inplace.yaml
kubectl describe vpa cofre-digital-vpa-2-inplace     # Recommendation: Target, Lower/Upper Bound
```

Rode a mesma carga no notebook. Em 1 a 2 min o recommender sobe o target de CPU e o updater redimensiona os pods **sem reiniciar** (a coluna RESTARTS continua 0):

```bash
kubectl get pods -l app=cofre-digital -o custom-columns=POD:.metadata.name,REQ:.spec.containers[0].resources.requests.cpu,APLICADO:.status.containerStatuses[0].resources.requests.cpu,RESTARTS:.status.containerStatuses[0].restartCount
kubectl get events --field-selector reason=InPlaceResizedByVPA
```

No fim, volte ao estado base (só mexe nos objetos desta atividade):

```bash
kubectl delete vpa -l app=cofre-digital,politica
kubectl apply -f ~/POI-lab-01/k8s/cofre-digital.yaml && kubectl rollout restart deploy/cofre-digital
```

Os gráficos em `results/_analise/` mostram o mesmo comportamento com as 3 apps e as 4 políticas.
