#!/usr/bin/env bash
# Roda os 15 experimentos (3 apps x base, hpa-1, hpa-2, vpa-1, vpa-2), um depois do outro, e gera a análise.
# ~20 min cada, ~5h no total. Experimentos que já têm resultado são pulados, então dá para
# interromper (Ctrl+C) e rodar de novo para continuar de onde parou.
#
# Uso:  caffeinate -i autoscaling/experimento/rodar_todos.sh [app ...]
#       (caffeinate impede o Mac de dormir no meio; no Linux, rode sem ele)
# O corpo inteiro fica dentro de { ... }: o bash lê o bloco todo antes de executar, então editar este
# arquivo enquanto um experimento roda não muda nem quebra a execução em andamento.
{
set -euo pipefail
RAIZ="$(cd "$(dirname "$0")/../.." && pwd)"
if [[ $# -gt 0 ]]; then APPS=("$@"); else APPS=(cofre-digital galeria-filtros bolsa-ficticia); fi

for app in "${APPS[@]}"; do
  for exp in base hpa-1 hpa-2 vpa-1 vpa-2; do
    "$RAIZ/autoscaling/experimento/experimento.sh" "$app" "$exp"
  done
done

PY="$RAIZ/loadtest/.venv/bin/python"
[[ -x "$PY" ]] || { python3 -m venv "$RAIZ/loadtest/.venv" && "$PY" -m pip install -q -r "$RAIZ/loadtest/requirements.txt"; }
"$PY" "$RAIZ/autoscaling/analisar.py"
exit
}
