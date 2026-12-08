#!/usr/bin/env python3
"""Gera os 12 manifestos de política (2 HPA + 2 VPA por app) a partir de uma tabela só.

    python3 autoscaling/politicas/gerar.py

Os YAMLs gerados ficam versionados ao lado deste script e são o que se aplica no cluster. Gerar a
partir daqui garante que as três apps recebem exatamente as mesmas regras e que só mudam os
limites que dependem do tamanho de cada app. Detalhes e justificativas em autoscaling/README.md.
"""
from pathlib import Path

AQUI = Path(__file__).resolve().parent

# Limites por app, calculados sobre o que cabe no nó do minikube (ver README, "Limites por app"):
#   CPU: 4 núcleos, dos quais o sistema reserva ~1,1 (kube-system 850m + metrics-server 100m + VPA ~150m).
#        Com a app isolada sobram ~2,9 CPU de request. HPA: max_replicas x request do pod <= 2,9.
#        VPA: max_cpu x réplicas <= 2,9. O VPA não conhece o tamanho do nó: um teto maior deixaria o pod
#        recriado em Pending, e o HPA, pods que nunca ficam prontos.
#   Memória: o container do minikube tem limite de 6 GiB no Docker, embora o kubelet anuncie 7,75 GiB
#        (ele enxerga a RAM da VM). O teto real é 6 GiB, menos ~0,8 GiB do sistema.
#   VPA mínimo = o request do manifesto base. Com o updater agindo em pods novos
#        (--in-recommendation-bounds-eviction-lifetime-threshold=1m, ver instalar.sh), o VPA, ocioso,
#        encolheria o pod até o mínimo logo antes da carga; o teste mediria "VPA partindo do zero" e não
#        "VPA crescendo a partir do dimensionamento da 5.1", que é a comparação justa com o HPA.
APPS = {
    "cofre-digital": {
        "max_replicas": 5,   # 5 x 500m = 2,5 CPU
        "vpa_min": ("500m", "256Mi"), "vpa_max": ("1400m", "512Mi"),  # 2 réplicas x 1,4 = 2,8 CPU
    },
    "galeria-filtros": {
        "max_replicas": 2,   # 2 x 1 CPU; a terceira (3 CPU) ficaria em Pending
        "vpa_min": ("1", "1536Mi"), "vpa_max": ("2500m", "3Gi"),  # 1 réplica; limite de memória = 3Gi x 4/3 = 4 GiB
    },
    "bolsa-ficticia": {
        "max_replicas": 4,   # 4 x 500m = 2 CPU; mais que isso só aumenta a fila pelo lock de escrita do SQLite
        "vpa_min": ("500m", "512Mi"), "vpa_max": ("2", "1Gi"),
    },
}

HPA = {
    "hpa-1-padrao": {
        "descricao": "CPU a 70% do request, com o comportamento padrão do Kubernetes",
        "alvo": 70,
        # O que o Kubernetes usa quando behavior é omitido, escrito por extenso para ficar documentado:
        # sobe na hora (dobra ou +4 pods a cada 15 s, o que for maior) e só desce depois que a
        # recomendação ficou baixa por 5 minutos seguidos.
        "behavior": """\
    scaleUp:
      stabilizationWindowSeconds: 0
      selectPolicy: Max
      policies:
        - type: Percent
          value: 100
          periodSeconds: 15
        - type: Pods
          value: 4
          periodSeconds: 15
    scaleDown:
      stabilizationWindowSeconds: 300
      selectPolicy: Max
      policies:
        - type: Percent
          value: 100
          periodSeconds: 15""",
    },
    "hpa-2-agressiva": {
        "descricao": "CPU a 40% do request, sobe mais rápido e devolve réplicas depois de 1 min",
        "alvo": 40,
        # Alvo baixo = folga maior por réplica (escala antes de a CPU apertar). Sobe até triplicar a
        # cada 15 s. Desce depois de só 60 s de recomendação baixa, uma réplica a cada 30 s, para
        # devolver recursos cedo sem derrubar tudo de uma vez se a carga oscilar.
        "behavior": """\
    scaleUp:
      stabilizationWindowSeconds: 0
      selectPolicy: Max
      policies:
        - type: Percent
          value: 200
          periodSeconds: 15
        - type: Pods
          value: 4
          periodSeconds: 15
    scaleDown:
      stabilizationWindowSeconds: 60
      selectPolicy: Max
      policies:
        - type: Pods
          value: 1
          periodSeconds: 30""",
    },
}

VPA = {
    "vpa-1-recreate": {
        "descricao": "aplica a recomendação recriando o pod (despejo + novo pod com os recursos novos)",
        "modo": "Recreate",
    },
    "vpa-2-inplace": {
        "descricao": "aplica a recomendação no pod em execução (resize in-place), sem reiniciar; "
                     "recria só se o resize não for possível",
        "modo": "InPlaceOrRecreate",
    },
}


def hpa(app: str, nome: str, p: dict, a: dict) -> str:
    return f"""\
# {app} / {nome}: {p['descricao']}.
# Gerado por autoscaling/politicas/gerar.py (edite lá).
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: {app}-{nome}
  labels:
    app: {app}
    politica: {nome}
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: {app}
  minReplicas: 1
  maxReplicas: {a['max_replicas']}
  metrics:
    - type: Resource
      resource:
        name: cpu
        target:
          type: Utilization
          averageUtilization: {p['alvo']}
  behavior:
{p['behavior']}
"""


def vpa(app: str, nome: str, p: dict, a: dict) -> str:
    return f"""\
# {app} / {nome}: {p['descricao']}.
# Gerado por autoscaling/politicas/gerar.py (edite lá).
apiVersion: autoscaling.k8s.io/v1
kind: VerticalPodAutoscaler
metadata:
  name: {app}-{nome}
  labels:
    app: {app}
    politica: {nome}
spec:
  targetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: {app}
  updatePolicy:
    updateMode: {p['modo']}
    # O updater, por padrão (--min-replicas=2), não mexe em Deployments com menos de 2 réplicas, para
    # não derrubar a única cópia da app. A galeria e a bolsa rodam com 1 réplica; sem isto o VPA só
    # recomendaria e nunca aplicaria nada.
    minReplicas: 1
  resourcePolicy:
    containerPolicies:
      - containerName: {app}
        controlledResources: [cpu, memory]
        # requests e limits mudam juntos, mantendo a proporção limit/request do manifesto base
        controlledValues: RequestsAndLimits
        minAllowed:
          cpu: {a['vpa_min'][0]}
          memory: {a['vpa_min'][1]}
        maxAllowed:
          cpu: {a['vpa_max'][0]}
          memory: {a['vpa_max'][1]}
"""


def main() -> None:
    for app, a in APPS.items():
        pasta = AQUI / app
        pasta.mkdir(exist_ok=True)
        for velho in pasta.glob("*.yaml"):
            velho.unlink()
        for nome, p in HPA.items():
            (pasta / f"{nome}.yaml").write_text(hpa(app, nome, p, a))
        for nome, p in VPA.items():
            (pasta / f"{nome}.yaml").write_text(vpa(app, nome, p, a))
        print(f"{app}: {', '.join(sorted(x.name for x in pasta.glob('*.yaml')))}")


if __name__ == "__main__":
    main()
