#!/usr/bin/env bash
# Roda UM experimento de autoscaling: uma app sob o perfil de carga em escada, com uma política (ou nenhuma).
#
# Uso:  autoscaling/experimento/experimento.sh <app> <experimento>
#       app:         cofre-digital | galeria-filtros | bolsa-ficticia
#       experimento: base | hpa-1 | hpa-2 | vpa-1 | vpa-2
# Ex.:  autoscaling/experimento/experimento.sh cofre-digital hpa-1
#
# O que acontece (detalhes no autoscaling/README.md, seção "Metodologia"):
#   1. preparação: remove HPA/VPA da app, escala as outras duas apps para 0 (isolamento), reaplica o
#      manifesto base (k8s/<app>.yaml) e recria os pods, zera o estado da app e, nos experimentos de
#      VPA, zera o histórico do recommender. Depois aplica a política e espera o LB ver a app saudável.
#   2. coleta: sobe o coletor.py na VM (estado do cluster a cada 5 s) e roda o k6 no notebook, pelo LB.
#   3. fim: para o coletor, traz os arquivos, guarda eventos e o estado final dos objetos, agrega o k6
#      e devolve o cluster ao estado base (sem política, as três apps de pé).
#
# Resultados em autoscaling/results/<app>/<experimento>/. Se o experimento já tem resultado, é pulado
# (apague a pasta para repetir).
#
# Variáveis opcionais:
#   VM_SSH        comando para entrar na VM (padrão: ssh pelo LB, porta 2224)
#   KUBECTL       kubectl na VM (padrão: kubectl)
#   LB_IP         IP público do load balancer (padrão: 150.165.85.77)
#   ETAPAS        troca o perfil de carga da app (nome:usuarios:duracao,...)
#   RAMPA         rampa antes de cada etapa (padrão: 10s)
#   REPOUSO       segundos entre a preparação e o início da carga (padrão: 60)
#   CAUDA         segundos de coleta depois que o k6 termina (padrão: 30)
#   RESULTADOS_DIR  pasta de saída (padrão: autoscaling/results)
#   K6_NA_VM      1 = roda o k6 dentro da VM em vez do notebook (precisa do k6 instalado lá)
#   K6_URL        com K6_NA_VM=1, para onde o k6 manda a carga (padrão: o mesmo endereço do LB)
# O corpo inteiro fica dentro de { ... }: o bash lê o bloco todo antes de executar, então editar este
# arquivo enquanto um experimento roda não muda nem quebra a execução em andamento.
{
set -euo pipefail

RAIZ="$(cd "$(dirname "$0")/../.." && pwd)"
VM_SSH="${VM_SSH:-ssh -p 2224 -o BatchMode=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=6 ubuntu@150.165.85.77}"
KUBECTL="${KUBECTL:-kubectl}"
LB_IP="${LB_IP:-150.165.85.77}"
RAMPA="${RAMPA:-10s}"
REPOUSO="${REPOUSO:-60}"
CAUDA="${CAUDA:-30}"
NS=default
DIR_VM=/tmp/poi-autoscaling
APPS_TODAS=(cofre-digital galeria-filtros bolsa-ficticia)

APP="${1:?uso: $0 <app> <experimento>}"
EXP="${2:?uso: $0 <app> <experimento>}"

# Perfil de carga de cada app: etapas nome:usuarios:duracao. Calibrado no piloto (ver README, "Calibração").
# Todas têm o mesmo formato: sobe em quatro degraus e volta ao nível baixo por 5 min, tempo suficiente
# para a política padrão do HPA (janela de estabilização de 5 min) começar a devolver réplicas.
case "$APP" in
  cofre-digital)
    PORTA=8124; SCRIPT=cofre_digital.js; RESET=""
    # piloto: ~430 ms de CPU por requisição nesta VM (3,5x a VM da atividade 2) e ~0,26 núcleo por usuário.
    # baixa cabe num pod; alta esgota a base (2 pods x 1 CPU); pico (~4 núcleos) passa do nó inteiro
    ETAPAS_APP="baixa:2:2m,media:4:3m,alta:8:3m,pico:16:3m,final:2:5m" ;;
  galeria-filtros)
    PORTA=8224; SCRIPT=galeria_filtros.js; RESET=""
    ETAPAS_APP="baixa:10:2m,media:40:3m,alta:80:3m,pico:160:3m,final:10:5m" ;;
  bolsa-ficticia)
    PORTA=8324; SCRIPT=bolsa_ficticia.js; RESET="POST /admin/reset"
    ETAPAS_APP="baixa:25:2m,media:100:3m,alta:200:3m,pico:400:3m,final:25:5m" ;;
  *) echo "app desconhecida: $APP (use ${APPS_TODAS[*]})" >&2; exit 2 ;;
esac
ETAPAS="${ETAPAS:-$ETAPAS_APP}"
URL="http://$LB_IP:$PORTA"

POLITICA=""
case "$EXP" in
  base) ;;
  hpa-[12]|vpa-[12])
    POLITICA=$(ls "$RAIZ/autoscaling/politicas/$APP/$EXP"-*.yaml 2>/dev/null | head -1)
    [[ -n "$POLITICA" ]] || { echo "política $EXP não encontrada em autoscaling/politicas/$APP/" >&2; exit 2; } ;;
  *) echo "experimento desconhecido: $EXP (use base, hpa-1, hpa-2, vpa-1 ou vpa-2)" >&2; exit 2 ;;
esac

# RESULTADOS_DIR troca a pasta de saída (o piloto de calibração usa outra, para não se misturar aos resultados)
PASTA="${RESULTADOS_DIR:-$RAIZ/autoscaling/results}/$APP/$EXP"
if [[ -f "$PASTA/k6.json" && -f "$PASTA/coleta.jsonl" ]]; then
  echo "$APP/$EXP já tem resultado em ${PASTA#$RAIZ/}, pulando (apague a pasta para repetir)"
  exit 0
fi

log() { echo "[$(date +%H:%M:%S)] $APP/$EXP: $*"; }
na_vm() { $VM_SSH "$@"; }
# cada argumento vai escapado com %q: o ssh junta tudo numa string que o shell da VM interpreta de novo,
# e um jsonpath com {"|"} ou espaços seria quebrado lá
kc() { na_vm "$KUBECTL $(printf '%q ' "$@")"; }

# ------------------------------------------------------------------ checagens
command -v k6 >/dev/null || { echo "k6 não encontrado no notebook" >&2; exit 1; }
na_vm true || { echo "não consegui entrar na VM com: $VM_SSH" >&2; exit 1; }
kc top nodes >/dev/null || { echo "metrics-server não responde (rode autoscaling/instalar/instalar.sh)" >&2; exit 1; }
if [[ "$EXP" == vpa-* ]]; then
  kc get crd verticalpodautoscalers.autoscaling.k8s.io >/dev/null \
    || { echo "VPA não instalado (rode autoscaling/instalar/instalar.sh)" >&2; exit 1; }
fi
kc get deploy "$APP" >/dev/null || { echo "Deployment $APP não existe no cluster" >&2; exit 1; }
if [[ "${K6_NA_VM:-0}" == 1 ]]; then
  na_vm "command -v k6" >/dev/null || { echo "K6_NA_VM=1, mas o k6 não está instalado na VM" >&2; exit 1; }
else
  # o k6 marca o tempo com o relógio do notebook e o coletor com o da VM: as duas séries só se alinham
  # se os relógios concordarem (os dois usam NTP; aqui só conferimos)
  DIF=$(python3 -c "import sys,time; print(abs(float(sys.argv[1]) - time.time()))" "$(na_vm 'date +%s.%N')")
  python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) < 2 else 1)" "$DIF" \
    || { echo "relógios do notebook e da VM diferem em ${DIF}s (inclui o tempo do ssh); confira o NTP" >&2; exit 1; }
fi

if na_vm "test -f $DIR_VM/coletor.pid && kill -0 \$(cat $DIR_VM/coletor.pid) 2>/dev/null"; then
  echo "há um coletor de um experimento anterior rodando na VM. Se nenhum experimento está em andamento," >&2
  echo "rode autoscaling/experimento/restaurar.sh e tente de novo." >&2
  exit 1
fi

# ------------------------------------------------------------------ preparação
OUTRAS=()
for a in "${APPS_TODAS[@]}"; do [[ "$a" != "$APP" ]] && OUTRAS+=("$a"); done

restaurar() {
  local codigo=$?
  set +e
  [[ -n "${COLETOR_PID:-}" ]] && na_vm "kill $COLETOR_PID 2>/dev/null"
  log "devolvendo o cluster ao estado base"
  kc delete hpa,vpa -l "app=$APP,politica" --ignore-not-found >/dev/null
  recriar_app
  # réplicas originais das outras apps, guardadas como "app=n" (o bash 3.2 do macOS não tem arrays associativos)
  for par in ${REPLICAS_ORIGINAIS[@]+"${REPLICAS_ORIGINAIS[@]}"}; do kc scale deploy/"${par%%=*}" --replicas="${par#*=}" >/dev/null; done
  exit "$codigo"
}
REPLICAS_ORIGINAIS=()
trap restaurar EXIT
trap 'exit 130' INT TERM

aguardar_pods_estaveis() {  # sem pods terminando e com todas as réplicas prontas
  local prazo=$((SECONDS + 300)) linha
  while ((SECONDS < prazo)); do
    linha=$(kc get pods -l app="$APP" -o 'jsonpath={range .items[*]}{.metadata.deletionTimestamp}{"|"}{.status.containerStatuses[0].ready}{"\n"}{end}')
    if ! grep -q '^[^|]' <<<"$linha" && ! grep -q 'false' <<<"$linha" && [[ -n "$linha" ]]; then return 0; fi
    sleep 3
  done
  echo "pods de $APP não estabilizaram em 5 min" >&2; return 1
}

# Pods novos com os recursos do manifesto base. Não usa "rollout restart": o rolling update cria o pod
# novo ANTES de tirar o antigo, e depois de um VPA o antigo pode estar com 2 CPUs. Na galeria, o novo
# (1 CPU) não cabe ao lado dele no nó de 4 CPUs, fica em Pending e o rollout trava (aconteceu no
# galeria/vpa-1). Escalar para 0, esperar os pods saírem e reaplicar o manifesto (que traz as réplicas
# originais) evita isso, ao custo de alguns segundos fora do ar, sem carga nenhuma.
recriar_app() {
  kc scale deploy/"$APP" --replicas=0 >/dev/null
  kc wait --for=delete pod -l app="$APP" --timeout=180s >/dev/null 2>&1 || true
  na_vm "$KUBECTL apply -f -" <"$RAIZ/k8s/$APP.yaml" >/dev/null
  kc rollout status deploy/"$APP" --timeout=300s >/dev/null
  aguardar_pods_estaveis
}

log "preparando (isolamento, manifesto base, pods novos)"
kc delete hpa,vpa -l "app=$APP,politica" --ignore-not-found >/dev/null
for a in "${OUTRAS[@]}"; do
  REPLICAS_ORIGINAIS+=("$a=$(kc get deploy "$a" -o 'jsonpath={.spec.replicas}')")
  kc scale deploy/"$a" --replicas=0 >/dev/null
done
recriar_app

if [[ "$EXP" == vpa-* ]]; then
  # O recommender guarda em memória o histórico de uso de todo pod com os mesmos labels, e o grava em
  # VerticalPodAutoscalerCheckpoints. Sem zerar os dois, um experimento herdaria a carga do anterior.
  log "zerando o histórico do VPA (checkpoints + reinício do recommender)"
  # só os checkpoints das nossas políticas para esta app (o nome é <nome-do-vpa>-<container>)
  for ck in $(kc get verticalpodautoscalercheckpoints -n "$NS" -o name | grep "/$APP-vpa-" || true); do
    kc delete -n "$NS" "$ck" >/dev/null
  done
  kc -n kube-system rollout restart deploy/vpa-recommender >/dev/null
  kc -n kube-system rollout status deploy/vpa-recommender --timeout=180s >/dev/null
fi

if [[ -n "$POLITICA" ]]; then
  log "aplicando ${POLITICA#$RAIZ/}"
  na_vm "$KUBECTL apply -f -" <"$POLITICA"
fi

log "esperando o LB enxergar a app saudável em $URL"
ok=0
for _ in $(seq 120); do
  if curl -fsS -m 3 "$URL/health" >/dev/null 2>&1; then ok=$((ok + 1)); else ok=0; fi
  ((ok >= 3)) && break
  sleep 2
done
((ok >= 3)) || { echo "$URL/health não respondeu pelo LB" >&2; exit 1; }

if [[ -n "$RESET" ]]; then
  log "zerando o estado da app ($RESET)"
  curl -fsS -m 120 --retry 10 --retry-all-errors --retry-delay 3 -X "${RESET%% *}" "$URL${RESET#* }" >/dev/null
fi

if [[ "$EXP" == hpa-* ]]; then
  log "esperando o HPA receber a primeira medida de CPU"
  for _ in $(seq 60); do
    [[ -n "$(kc get hpa -l app="$APP" -o 'jsonpath={.items[0].status.currentMetrics[0].resource.current.averageUtilization}')" ]] && break
    sleep 3
  done
fi

log "repouso de ${REPOUSO}s antes da carga"
sleep "$REPOUSO"

# ------------------------------------------------------------------ coleta
mkdir -p "$PASTA"
# piso de latência da rede até o LB, com a app ociosa: cada requisição do k6 abre uma conexão nova
# (NOVA_CONEXAO=1), então paga o handshake TCP (1 RTT) mais a requisição (1 RTT). É constante entre
# experimentos, mas entra em todas as latências medidas pelo k6.
for _ in $(seq 10); do
  curl -s -m 5 -o /dev/null -w '%{time_connect} %{time_total}\n' "$URL/health"
done | python3 -c '
import json, statistics as st, sys
v = [tuple(map(float, l.split())) for l in sys.stdin if l.strip()]
print(json.dumps({"amostras": len(v), "conexao_ms_mediana": round(1000 * st.median(c for c, _ in v), 1),
                  "health_ms_mediana": round(1000 * st.median(t for _, t in v), 1),
                  "health_ms_max": round(1000 * max(t for _, t in v), 1)}))' >"$PASTA/rede.json"
log "rede até o LB: $(cat "$PASTA/rede.json")"
na_vm "mkdir -p $DIR_VM && cat > $DIR_VM/coletor.py" <"$RAIZ/autoscaling/experimento/coletor.py"
na_vm "rm -f $DIR_VM/coleta.jsonl $DIR_VM/coletor.log"
# "cd ... || exit" separado: com "cd && nohup ... &" o & mandaria a lista inteira para o fundo, num subshell
# que herda a saída do ssh e a mantém aberta, e o ssh ficaria esperando o coletor terminar
COLETOR_PID=$(na_vm "cd $DIR_VM || exit 1; nohup python3 coletor.py --app $APP --namespace $NS --kubectl '$KUBECTL' \
  --saida $DIR_VM/coleta.jsonl </dev/null >$DIR_VM/coletor.log 2>&1 & echo \$! | tee $DIR_VM/coletor.pid")
log "coletor rodando na VM (pid $COLETOR_PID); carga: $ETAPAS"

INICIO=$(date +%s)
# grava em .tmp e só renomeia se o k6 terminar: um experimento interrompido não conta como feito
ARGS_K6="--quiet -e ETAPAS=$ETAPAS -e RAMPA=$RAMPA -e NOVA_CONEXAO=1 -e APP=$APP -e CENARIO=$EXP -e NIVEL=escada"
if [[ "${K6_NA_VM:-0}" == 1 ]]; then
  # k6 dentro da VM: não depende do notebook nem da internet, mas disputa CPU com o nó medido
  na_vm "mkdir -p $DIR_VM/k6 && rm -f $DIR_VM/k6.json $DIR_VM/k6_bruto.csv.gz"
  for f in comum.js "$SCRIPT"; do na_vm "cat > $DIR_VM/k6/$f" <"$RAIZ/loadtest/k6/$f"; done
  na_vm "cd $DIR_VM && k6 run $ARGS_K6 -e BASE_URL=${K6_URL:-$URL} -e SAIDA=$DIR_VM/k6.json \
    --out csv=$DIR_VM/k6_bruto.csv.gz k6/$SCRIPT"
  na_vm "cat $DIR_VM/k6.json" >"$PASTA/k6.json.tmp"
  na_vm "cat $DIR_VM/k6_bruto.csv.gz" >"$PASTA/k6_bruto.csv.gz"
else
  # shellcheck disable=SC2086
  k6 run $ARGS_K6 -e BASE_URL="$URL" -e SAIDA="$PASTA/k6.json.tmp" \
    --out csv="$PASTA/k6_bruto.csv.gz" "$RAIZ/loadtest/k6/$SCRIPT"
fi
log "carga terminou em $(( ($(date +%s) - INICIO) / 60 )) min; coletando mais ${CAUDA}s"
sleep "$CAUDA"

na_vm "kill $COLETOR_PID; rm -f $DIR_VM/coletor.pid"
COLETOR_PID=""
sleep 2
na_vm "cat $DIR_VM/coleta.jsonl" >"$PASTA/coleta.jsonl.tmp"
na_vm "cat $DIR_VM/coletor.log" >"$PASTA/coletor.log"
[[ -s "$PASTA/coletor.log" ]] || rm -f "$PASTA/coletor.log"

# eventos do período (escalas do HPA, evicções/resize do VPA, criação de pods) e estado final dos objetos
kc get events -n "$NS" -o json >"$PASTA/eventos.json"
kc get hpa,vpa -l app="$APP" -o yaml >"$PASTA/objetos_finais.yaml"
cp "$POLITICA" "$PASTA/politica.yaml" 2>/dev/null || true

mv "$PASTA/coleta.jsonl.tmp" "$PASTA/coleta.jsonl"
mv "$PASTA/k6.json.tmp" "$PASTA/k6.json"
python3 "$RAIZ/autoscaling/experimento/agregar_k6.py" "$PASTA"
log "concluído: ${PASTA#$RAIZ/}"
exit
}
