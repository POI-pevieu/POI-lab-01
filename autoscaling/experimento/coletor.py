#!/usr/bin/env python3
"""Coleta, a cada INTERVALO segundos, o estado de uma app no cluster e grava uma linha JSON por amostra.

Roda na VM do cluster (onde o kubectl funciona), em segundo plano, durante um experimento:

    python3 coletor.py --app cofre-digital --saida /tmp/coleta.jsonl [--intervalo 5] [--namespace default]

Para quando recebe SIGTERM/SIGINT. Só usa a biblioteca padrão do Python.

Para não abrir um processo do kubectl a cada consulta (o que custaria CPU do próprio nó medido), o
coletor sobe um `kubectl proxy` local e fala com a API do Kubernetes por HTTP.

Cada linha tem:
    ts                    epoch da amostra
    deploy                réplicas desejadas, atuais, prontas e atualizadas do Deployment
    pods[]                nome, fase, pronto, sendo apagado, criação, reinícios, nó,
                          requests/limits do spec e os efetivamente aplicados (status.containerStatuses[].resources,
                          que é o que muda num resize in-place), uso de CPU (milicores) e memória (MiB)
    hpa                   réplicas atuais/desejadas, utilização de CPU medida e alvo (se houver HPA)
    vpa                   recomendação (target, lowerBound, upperBound, uncappedTarget) e modo (se houver VPA)
    no                    uso de CPU/memória do nó e o alocável (metrics-server)
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

PARAR = False


def _parar(*_):
    global PARAR
    PARAR = True


def cpu_milicores(q: str | None) -> float | None:
    """'250m' -> 250, '1' -> 1000, '123456789n' -> 123.46, '1500u' -> 1.5."""
    if q is None:
        return None
    q = str(q)
    for suf, fator in (("n", 1e-6), ("u", 1e-3), ("m", 1.0)):
        if q.endswith(suf):
            return float(q[:-1]) * fator
    return float(q) * 1000.0


_MEM = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}


def mem_mib(q: str | None) -> float | None:
    """'512Mi' -> 512, '1Gi' -> 1024, '524288Ki' -> 512, '1e9' -> 953.67."""
    if q is None:
        return None
    q = str(q)
    for suf in ("Ki", "Mi", "Gi", "Ti", "k", "M", "G", "T"):
        if q.endswith(suf):
            return float(q[: -len(suf)]) * _MEM[suf] / 2**20
    return float(q) / 2**20


def recursos(r: dict | None) -> dict:
    r = r or {}
    req, lim = r.get("requests", {}), r.get("limits", {})
    return {
        "req_cpu_m": cpu_milicores(req.get("cpu")), "req_mem_mib": mem_mib(req.get("memory")),
        "lim_cpu_m": cpu_milicores(lim.get("cpu")), "lim_mem_mib": mem_mib(lim.get("memory")),
    }


class Api:
    def __init__(self, kubectl: list[str]):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.porta = s.getsockname()[1]
        self.proc = subprocess.Popen([*kubectl, "proxy", f"--port={self.porta}", "--address=127.0.0.1"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        prazo = time.time() + 20
        while time.time() < prazo:
            try:
                self.get("/version")
                return
            except OSError:
                if self.proc.poll() is not None:
                    raise SystemExit(f"kubectl proxy morreu: {self.proc.stderr.read().decode()}")
                time.sleep(0.3)
        raise SystemExit("kubectl proxy não respondeu em 20 s")

    def get(self, caminho: str, opcional: bool = False):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.porta}{caminho}", timeout=4) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if opcional and e.code == 404:  # CRD do VPA ausente, metrics-server sem dados ainda, etc.
                return None
            raise

    def fechar(self):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def amostra(api: Api, ns: str, app: str) -> dict:
    sel = f"labelSelector=app%3D{app}"
    linha: dict = {"ts": round(time.time(), 3)}

    d = api.get(f"/apis/apps/v1/namespaces/{ns}/deployments/{app}", opcional=True)
    if d:
        st = d.get("status", {})
        linha["deploy"] = {
            "desejadas": d["spec"].get("replicas"), "atuais": st.get("replicas", 0),
            "prontas": st.get("readyReplicas", 0), "atualizadas": st.get("updatedReplicas", 0),
        }

    uso = {}
    m = api.get(f"/apis/metrics.k8s.io/v1beta1/namespaces/{ns}/pods?{sel}", opcional=True)
    for item in (m or {}).get("items", []):
        c = item["containers"][0]["usage"]
        uso[item["metadata"]["name"]] = {
            "cpu_m": cpu_milicores(c.get("cpu")), "mem_mib": mem_mib(c.get("memory")),
            "janela_ts": item.get("timestamp"),
        }

    pods = []
    for p in api.get(f"/api/v1/namespaces/{ns}/pods?{sel}").get("items", []):
        meta, spec, st = p["metadata"], p["spec"], p.get("status", {})
        cs = (st.get("containerStatuses") or [{}])[0]
        pronto = any(c["type"] == "Ready" and c["status"] == "True" for c in st.get("conditions", []))
        pod = {
            "nome": meta["name"], "fase": st.get("phase"), "pronto": pronto,
            "apagando": "deletionTimestamp" in meta, "criado": meta.get("creationTimestamp"),
            "reinicios": cs.get("restartCount", 0), "no": spec.get("nodeName"),
            "spec": recursos(spec["containers"][0].get("resources")),
            # recursos de fato aplicados ao container (diferem do spec durante/depois de um resize in-place)
            "aplicado": recursos(cs.get("resources")) if cs.get("resources") else None,
            "resize": [c.get("type") for c in st.get("conditions", []) if c.get("type", "").startswith("PodResize")],
            "uso": uso.get(meta["name"]),
        }
        pods.append(pod)
    linha["pods"] = pods

    hpas = api.get(f"/apis/autoscaling/v2/namespaces/{ns}/horizontalpodautoscalers", opcional=True) or {}
    for h in hpas.get("items", []):
        if h["spec"]["scaleTargetRef"]["name"] != app:
            continue
        st = h.get("status", {})
        medida = next((cm["resource"]["current"].get("averageUtilization") for cm in st.get("currentMetrics") or []
                       if cm.get("type") == "Resource" and cm["resource"]["name"] == "cpu"), None)
        alvo = next((mt["resource"]["target"].get("averageUtilization") for mt in h["spec"].get("metrics", [])
                     if mt.get("type") == "Resource" and mt["resource"]["name"] == "cpu"), None)
        linha["hpa"] = {
            "nome": h["metadata"]["name"], "atuais": st.get("currentReplicas"), "desejadas": st.get("desiredReplicas"),
            "cpu_util_pct": medida, "cpu_alvo_pct": alvo,
            "min": h["spec"].get("minReplicas"), "max": h["spec"]["maxReplicas"],
        }

    vpas = api.get(f"/apis/autoscaling.k8s.io/v1/namespaces/{ns}/verticalpodautoscalers", opcional=True) or {}
    for v in vpas.get("items", []):
        if v["spec"]["targetRef"]["name"] != app:
            continue
        recs = ((v.get("status") or {}).get("recommendation") or {}).get("containerRecommendations") or [{}]
        r = recs[0]
        linha["vpa"] = {
            "nome": v["metadata"]["name"], "modo": (v["spec"].get("updatePolicy") or {}).get("updateMode"),
            **{chave: {"cpu_m": cpu_milicores((r.get(chave) or {}).get("cpu")),
                       "mem_mib": mem_mib((r.get(chave) or {}).get("memory"))}
               for chave in ("target", "lowerBound", "upperBound", "uncappedTarget")},
        }

    nos = api.get("/apis/metrics.k8s.io/v1beta1/nodes", opcional=True)
    if nos and nos.get("items"):
        n = nos["items"][0]
        info = api.get(f"/api/v1/nodes/{n['metadata']['name']}")
        aloc = info["status"]["allocatable"]
        linha["no"] = {
            "cpu_m": cpu_milicores(n["usage"]["cpu"]), "mem_mib": mem_mib(n["usage"]["memory"]),
            "aloc_cpu_m": cpu_milicores(aloc["cpu"]), "aloc_mem_mib": mem_mib(aloc["memory"]),
        }
    return linha


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app", required=True, help="nome do Deployment e valor do label app (ex.: cofre-digital)")
    ap.add_argument("--saida", required=True)
    ap.add_argument("--intervalo", type=float, default=5.0)
    ap.add_argument("--namespace", default="default")
    ap.add_argument("--kubectl", default=os.environ.get("KUBECTL", "kubectl"),
                    help='comando do kubectl (ex.: "minikube kubectl --")')
    args = ap.parse_args()

    signal.signal(signal.SIGTERM, _parar)
    signal.signal(signal.SIGINT, _parar)
    api = Api(args.kubectl.split())
    erros_seguidos = 0
    try:
        with open(args.saida, "a", buffering=1) as f:
            proximo = time.time()
            while not PARAR:
                try:
                    f.write(json.dumps(amostra(api, args.namespace, args.app), separators=(",", ":")) + "\n")
                    erros_seguidos = 0
                except Exception as e:  # uma amostra perdida não deve derrubar a coleta inteira
                    erros_seguidos += 1
                    print(f"{time.strftime('%H:%M:%S')} amostra falhou: {e!r}", file=sys.stderr, flush=True)
                    if erros_seguidos >= 12:
                        raise
                proximo += args.intervalo
                time.sleep(max(0.0, proximo - time.time()))
    finally:
        api.fechar()


if __name__ == "__main__":
    main()
