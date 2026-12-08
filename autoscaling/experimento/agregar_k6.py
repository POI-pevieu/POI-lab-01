#!/usr/bin/env python3
"""Resume a saída bruta do k6 de um experimento (k6_bruto.csv.gz, uma linha por métrica por requisição).

    python3 agregar_k6.py <pasta do experimento> [--janela 5]

Escreve na mesma pasta:
    k6_serie.csv    uma linha por janela de N segundos: usuários, requisições, vazão, falhas e latência
                    (média, p50, p95, p99). Na galeria, também acertos e faltas do cache vistos pelo cliente
                    (GET /filtro com 200 = acerto, 404 = falta).
    k6_etapas.csv   uma linha por etapa do perfil em escada, só com o patamar (a rampa fica de fora).

O CSV bruto fica fora do git (.gitignore): os dois resumos guardam tudo o que a análise usa.
Só usa a biblioteca padrão do Python.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
from collections import defaultdict
from pathlib import Path


def percentil(ordenados: list[float], p: float) -> float | None:
    """Percentil com interpolação linear (o mesmo critério do k6)."""
    if not ordenados:
        return None
    k = (len(ordenados) - 1) * p / 100
    f, c = math.floor(k), math.ceil(k)
    return ordenados[f] + (ordenados[c] - ordenados[f]) * (k - f)


class Acumulador:
    def __init__(self):
        self.lat: list[float] = []
        self.falhas_http = 0
        self.checks_ok = 0
        self.checks_falha = 0
        self.cache_acerto = 0
        self.cache_falta = 0
        self.vus: list[float] = []

    def linha(self, duracao_s: float) -> dict:
        lat = sorted(self.lat)
        n = len(lat)
        checks = self.checks_ok + self.checks_falha
        consultas = self.cache_acerto + self.cache_falta
        r = lambda v, d=1: None if v is None else round(v, d)
        return {
            "usuarios": r(max(self.vus) if self.vus else None, 0),
            "requisicoes": n,
            "req_s": r(n / duracao_s, 2),
            "falhas_http_pct": r(100 * self.falhas_http / n if n else None, 2),
            "falhas_check_pct": r(100 * self.checks_falha / checks if checks else None, 2),
            "lat_media_ms": r(sum(lat) / n if n else None),
            "lat_p50_ms": r(percentil(lat, 50)),
            "lat_p95_ms": r(percentil(lat, 95)),
            "lat_p99_ms": r(percentil(lat, 99)),
            "lat_max_ms": r(lat[-1] if lat else None),
            "cache_acerto_pct": r(100 * self.cache_acerto / consultas if consultas else None, 2),
        }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pasta", type=Path)
    ap.add_argument("--janela", type=int, default=5, help="tamanho da janela da série, em segundos")
    args = ap.parse_args()

    resumo = json.loads((args.pasta / "k6.json").read_text())
    etapas = resumo.get("etapas") or []
    inicio = math.floor(resumo["inicio_epoch"])
    janelas: dict[int, Acumulador] = defaultdict(Acumulador)
    por_etapa: dict[str, Acumulador] = defaultdict(Acumulador)

    def etapa_do_patamar(ts: float) -> str | None:
        # o CSV do k6 tem resolução de 1 s; uma amostra conta no patamar se cai inteira dentro dele
        for e in etapas:
            if e["patamar_epoch"] <= ts and ts + 1 <= e["fim_epoch"] + 1e-6:
                return e["nome"]
        return None

    with gzip.open(args.pasta / "k6_bruto.csv.gz", "rt", newline="") as f:
        for row in csv.DictReader(f):
            nome = row["metric_name"]
            if nome not in ("http_req_duration", "checks", "vus"):
                continue
            ts = int(row["timestamp"])
            alvos = [janelas[(ts - inicio) // args.janela]]
            e = etapa_do_patamar(ts)
            if e:
                alvos.append(por_etapa[e])
            v = float(row["metric_value"])
            for a in alvos:
                if nome == "vus":
                    a.vus.append(v)
                elif nome == "checks":
                    if v >= 1:
                        a.checks_ok += 1
                    else:
                        a.checks_falha += 1
                else:
                    a.lat.append(v)
                    if row["expected_response"] == "false":
                        a.falhas_http += 1
                    if "/filtro" in row["name"]:
                        if row["status"] == "200":
                            a.cache_acerto += 1
                        elif row["status"] == "404":
                            a.cache_falta += 1

    campos = list(Acumulador().linha(1).keys())
    with (args.pasta / "k6_serie.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["ts_epoch", "t_s", *campos])
        w.writeheader()
        for k in sorted(janelas):
            w.writerow({"ts_epoch": inicio + k * args.janela, "t_s": k * args.janela,
                        **janelas[k].linha(args.janela)})

    with (args.pasta / "k6_etapas.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["etapa", "ordem", "vus", "inicio_epoch", "patamar_epoch", "fim_epoch", *campos])
        w.writeheader()
        for i, e in enumerate(etapas):
            duracao = e["fim_epoch"] - e["patamar_epoch"]
            w.writerow({"etapa": e["nome"], "ordem": i, "vus": e["vus"],
                        **{k: round(e[k], 3) for k in ("inicio_epoch", "patamar_epoch", "fim_epoch")},
                        **por_etapa[e["nome"]].linha(duracao)})
    print(f"{args.pasta}: {len(janelas)} janelas de {args.janela}s, {len(etapas)} etapas")


if __name__ == "__main__":
    main()
