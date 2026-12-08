#!/usr/bin/env bash
# Devolve o cluster ao estado base depois de um experimento interrompido de forma abrupta (kill -9, queda
# do notebook, perda da conexão), quando o próprio experimento.sh não conseguiu arrumar a casa:
#   - para o coletor na VM (pelo pidfile)
#   - remove as políticas desta atividade (HPA/VPA com label "politica")
#   - recria as três apps a partir dos manifestos de k8s/ (réplicas e recursos originais)
#
# Uso:  autoscaling/experimento/restaurar.sh            (do notebook)
# Só mexe no que esta atividade criou.
set -euo pipefail
RAIZ="$(cd "$(dirname "$0")/../.." && pwd)"
VM_SSH="${VM_SSH:-ssh -p 2224 -o BatchMode=yes -o ServerAliveInterval=30 ubuntu@150.165.85.77}"
KUBECTL="${KUBECTL:-kubectl}"
DIR_VM=/tmp/poi-autoscaling
na_vm() { $VM_SSH "$@"; }

echo "parando o coletor (se houver)"
na_vm "if test -f $DIR_VM/coletor.pid; then kill \$(cat $DIR_VM/coletor.pid) 2>/dev/null; rm -f $DIR_VM/coletor.pid; fi"
echo "removendo políticas desta atividade"
na_vm "$KUBECTL delete hpa,vpa -l politica --ignore-not-found"
# Recria as três do zero: escala tudo para 0 e reaplica os manifestos, que trazem as réplicas e os
# recursos originais. Assim pods com recursos mudados pelo VPA somem, e não é preciso o pod extra do
# rolling update (que, para a galeria, não cabe na CPU com as outras apps de pé). ~30 s fora do ar.
APPS="deploy/cofre-digital deploy/galeria-filtros deploy/bolsa-ficticia"
na_vm "$KUBECTL scale $APPS --replicas=0"
na_vm "$KUBECTL wait --for=delete pod -l 'app in (cofre-digital,galeria-filtros,bolsa-ficticia)' --timeout=120s" || true
for app in cofre-digital galeria-filtros bolsa-ficticia; do
  na_vm "$KUBECTL apply -f -" <"$RAIZ/k8s/$app.yaml"
done
for app in cofre-digital galeria-filtros bolsa-ficticia; do
  na_vm "$KUBECTL rollout status deploy/$app --timeout=300s"
done
na_vm "$KUBECTL get deploy; $KUBECTL get hpa,vpa"
