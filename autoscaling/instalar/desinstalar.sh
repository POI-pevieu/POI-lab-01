#!/usr/bin/env bash
# Desfaz o que a atividade 5.2 colocou no cluster. Roda NA VM do cluster, de dentro do repositório.
#
#   autoscaling/instalar/desinstalar.sh                    remove só as políticas (HPA/VPA com label "politica")
#   REMOVER_VPA=1 autoscaling/instalar/desinstalar.sh      também remove o VPA
#   REMOVER_METRICS_SERVER=1 ...                           também remove o metrics-server v0.9.1 que instalamos
#
# Nada além disso é apagado. Os pods que o VPA já redimensionou ficam como estão até serem recriados;
# por isso, no fim, as apps são reiniciadas com os recursos do manifesto base (k8s/).
set -euo pipefail
AQUI="$(cd "$(dirname "$0")" && pwd)"
RAIZ="$(cd "$AQUI/../.." && pwd)"
KUBECTL="${KUBECTL:-kubectl}"
kc() { $KUBECTL "$@"; }

echo "políticas que serão removidas:"
kc get hpa,vpa -A -l politica 2>/dev/null || true
kc delete hpa,vpa -A -l politica --ignore-not-found

if [[ "${REMOVER_VPA:-0}" == 1 ]]; then
  IMAGEM=$(kc -n kube-system get deploy vpa-recommender -o 'jsonpath={.spec.template.spec.containers[0].image}' 2>/dev/null || true)
  if [[ -n "$IMAGEM" ]]; then
    VERSAO=${IMAGEM##*:}
    FONTE=$(mktemp -d); trap 'rm -rf "$FONTE"' EXIT
    git clone --quiet --depth 1 --branch "vertical-pod-autoscaler-$VERSAO" https://github.com/kubernetes/autoscaler.git "$FONTE/a"
    (cd "$FONTE/a/vertical-pod-autoscaler" && ./hack/vpa-down.sh)
  fi
fi

if [[ "${REMOVER_METRICS_SERVER:-0}" == 1 ]]; then
  # só o que nós instalamos (manifesto v0.9.1); um metrics-server do addon do minikube fica
  if kc -n kube-system get deploy metrics-server -o 'jsonpath={.spec.template.spec.containers[0].image}' 2>/dev/null | grep -q ':v0.9.1$' \
    && ! kc -n kube-system get deploy metrics-server -o 'jsonpath={.metadata.labels.addonmanager\.kubernetes\.io/mode}' 2>/dev/null | grep -q .; then
    kc delete -k "$AQUI/metrics-server" --ignore-not-found
  else
    echo "o metrics-server do cluster não é o que instalamos (v0.9.1); deixei como está"
  fi
fi

kc apply -f "$RAIZ/k8s/"
kc rollout restart deploy/cofre-digital deploy/galeria-filtros deploy/bolsa-ficticia
