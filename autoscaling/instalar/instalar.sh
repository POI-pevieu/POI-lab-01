#!/usr/bin/env bash
# Instala no cluster (minikube) o que o HPA e o VPA precisam, e confere se tudo funciona.
# Roda NA VM do cluster, de dentro do repositório:  autoscaling/instalar/instalar.sh
#
#   1. metrics-server v0.9.1: coleta CPU/memória dos pods (API metrics.k8s.io). O HPA lê a utilização
#      de CPU daqui, e o recommender do VPA monta o histórico de uso a partir dela.
#   2. Vertical Pod Autoscaler (recommender, updater e admission controller), na versão compatível com
#      o Kubernetes do cluster (tabela de compatibilidade do projeto).
#
# O HPA não precisa de instalação: o controlador dele faz parte do kube-controller-manager.
# É idempotente: rodar de novo só confere e reaplica.
#
# Variáveis opcionais:
#   KUBECTL       comando do kubectl (padrão: kubectl)
#   VPA_VERSAO    força uma versão do VPA (ex.: 1.8.1)
set -euo pipefail

AQUI="$(cd "$(dirname "$0")" && pwd)"
KUBECTL="${KUBECTL:-kubectl}"
kc() { $KUBECTL "$@"; }
log() { echo; echo "==> $*"; }

# ------------------------------------------------------------------ 0. cluster
log "cluster"
kc cluster-info | head -1
VERSAO_K8S=$(kc version -o json | python3 -c 'import json,sys; v=json.load(sys.stdin)["serverVersion"]; print(v["major"]+"."+v["minor"].rstrip("+"))')
MINOR=${VERSAO_K8S#*.}
echo "Kubernetes $VERSAO_K8S"
kc get nodes -o wide
if ((MINOR < 33)); then
  echo "Kubernetes $VERSAO_K8S é antigo demais: o resize in-place de pods (usado pela política vpa-2) exige 1.33+." >&2
  exit 1
fi

# ------------------------------------------------------------------ 1. metrics-server
log "metrics-server"
ADDON=nao
if command -v minikube >/dev/null && minikube addons list -o json 2>/dev/null \
  | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("metrics-server",{}).get("Status")=="enabled" else 1)'; then
  ADDON=sim
fi
if [[ "$ADDON" == sim ]]; then
  # Já existe um metrics-server (addon do minikube): usamos ele e não mexemos em nada.
  echo "metrics-server já instalado pelo addon do minikube; vou só conferir se funciona"
elif kc -n kube-system get deploy metrics-server >/dev/null 2>&1 \
  && [[ "$(kc -n kube-system get deploy metrics-server -o 'jsonpath={.metadata.labels.k8s-app}')" == metrics-server ]] \
  && ! kc -n kube-system get deploy metrics-server -o 'jsonpath={.spec.template.spec.containers[0].image}' | grep -q ':v0.9.1$'; then
  echo "já existe um metrics-server de outra versão em kube-system; não vou substituí-lo." >&2
  echo "Se ele funcionar (kubectl top nodes), dá para seguir sem reinstalar." >&2
  kc top nodes >&2 || exit 1
else
  kc apply -k "$AQUI/metrics-server"
fi
kc -n kube-system rollout status deploy/metrics-server --timeout=180s
echo "esperando a API de métricas responder (a primeira coleta leva até ~30 s)..."
for i in $(seq 40); do
  if kc top nodes >/dev/null 2>&1 && [[ -n "$(kc top pods -A --no-headers 2>/dev/null | head -1)" ]]; then break; fi
  ((i == 40)) && { echo "a API de métricas não respondeu em 2 min" >&2; kc -n kube-system logs deploy/metrics-server --tail=20 >&2; exit 1; }
  sleep 3
done
kc top nodes
kc top pods -A | head -15

# ------------------------------------------------------------------ 2. VPA
# Tabela de compatibilidade do projeto (docs/installation.md): 1.8.x -> k8s 1.36-1.38, 1.7.x -> 1.35-1.37,
# 1.6.x -> 1.34-1.36. Para 1.33 usamos a 1.5.1, a primeira com o modo InPlaceOrRecreate em beta.
if [[ -z "${VPA_VERSAO:-}" ]]; then
  if ((MINOR >= 36)); then VPA_VERSAO=1.8.1
  elif ((MINOR == 35)); then VPA_VERSAO=1.7.3
  elif ((MINOR == 34)); then VPA_VERSAO=1.6.0
  else VPA_VERSAO=1.5.1
  fi
fi
log "Vertical Pod Autoscaler $VPA_VERSAO (Kubernetes $VERSAO_K8S)"
command -v git >/dev/null || { echo "precisa do git (sudo apt install git)" >&2; exit 1; }
command -v openssl >/dev/null || { echo "precisa do openssl (gera o certificado do admission controller)" >&2; exit 1; }

INSTALADA=$(kc -n kube-system get deploy vpa-recommender -o 'jsonpath={.spec.template.spec.containers[0].image}' 2>/dev/null || true)
if [[ "$INSTALADA" == *":$VPA_VERSAO" ]]; then
  echo "VPA $VPA_VERSAO já instalado ($INSTALADA)"
else
  FONTE=$(mktemp -d)
  trap 'rm -rf "$FONTE"' EXIT
  git clone --quiet --depth 1 --branch "vertical-pod-autoscaler-$VPA_VERSAO" \
    https://github.com/kubernetes/autoscaler.git "$FONTE/autoscaler"
  if [[ -n "$INSTALADA" ]]; then
    # nada é removido automaticamente: se houver outra versão, quem decide o que fazer é uma pessoa
    echo "já existe um VPA instalado ($INSTALADA), diferente da versão $VPA_VERSAO. Não vou removê-lo." >&2
    echo "Para usar o que está lá: VPA_VERSAO=${INSTALADA##*:} $0" >&2
    exit 1
  fi
  # REGISTRY e TAG vazios = imagens oficiais da versão do checkout (registry.k8s.io/autoscaling)
  (cd "$FONTE/autoscaler/vertical-pod-autoscaler" && unset REGISTRY TAG && ./hack/vpa-up.sh)
fi

# O updater só aplica uma recomendação a um pod com menos de 12 h de vida se o request estiver FORA do
# intervalo [lowerBound, upperBound]. Com pouco histórico esse intervalo é largo (ex.: 100m a 1400m), então
# o request do manifesto quase sempre fica dentro dele e o VPA nunca age num teste de minutos (log:
# "Not updating a short-lived pod, request within recommended range"). Com 1m, depois do primeiro minuto
# o pod é atualizado sempre que o alvo difere mais de 10% do request (--pod-update-threshold=0.1).
FLAG_VIDA="--in-recommendation-bounds-eviction-lifetime-threshold=1m"
ARGS_UPDATER=$(kc -n kube-system get deploy vpa-updater -o 'jsonpath={.spec.template.spec.containers[0].args}')
if [[ "$ARGS_UPDATER" != *"$FLAG_VIDA"* ]]; then
  if [[ -z "$ARGS_UPDATER" ]]; then
    kc -n kube-system patch deploy vpa-updater --type=json \
      -p "[{\"op\":\"add\",\"path\":\"/spec/template/spec/containers/0/args\",\"value\":[\"$FLAG_VIDA\"]}]"
  else
    kc -n kube-system patch deploy vpa-updater --type=json \
      -p "[{\"op\":\"add\",\"path\":\"/spec/template/spec/containers/0/args/-\",\"value\":\"$FLAG_VIDA\"}]"
  fi
fi
for d in vpa-recommender vpa-updater vpa-admission-controller; do
  kc -n kube-system rollout status deploy/$d --timeout=180s
done

# ------------------------------------------------------------------ 3. conferência
log "conferência"
kc get crd verticalpodautoscalers.autoscaling.k8s.io verticalpodautoscalercheckpoints.autoscaling.k8s.io
kc get mutatingwebhookconfiguration vpa-webhook-config
kc -n kube-system get deploy metrics-server vpa-recommender vpa-updater vpa-admission-controller \
  -o custom-columns='NOME:.metadata.name,PRONTOS:.status.readyReplicas,IMAGEM:.spec.template.spec.containers[0].image'
kc api-resources --api-group=autoscaling.k8s.io
kc api-resources --api-group=metrics.k8s.io
echo
echo "Tudo pronto: metrics-server e VPA $VPA_VERSAO instalados. Próximo passo: aplicar as políticas"
echo "(autoscaling/politicas/<app>/*.yaml) ou rodar os experimentos (autoscaling/experimento/)."
