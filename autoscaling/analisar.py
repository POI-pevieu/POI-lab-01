#!/usr/bin/env python3
"""Tabelas e gráficos da atividade 5.2 (HPA x VPA) a partir de autoscaling/results/.

    loadtest/.venv/bin/python autoscaling/analisar.py

Lê, para cada autoscaling/results/<app>/<experimento>/:
    k6.json, k6_serie.csv, k6_etapas.csv   carga e resposta vistas pelo cliente (k6, pelo LB)
    coleta.jsonl                          estado do cluster a cada 5 s (coletor.py, na VM)
    eventos.json                          eventos do Kubernetes (escalas, despejos, resizes)

Escreve em autoscaling/results/_analise/:
    resumo_etapas.csv          app x experimento x etapa: vazão, latência, falhas, réplicas, CPU/memória
                               usadas e reservadas, eficiência
    resumo_experimentos.csv    app x experimento, o teste inteiro: as mesmas médias, mais CPU reservada
                               acumulada (núcleo·min), pods criados, resizes in-place e tempo de reação
    eventos.csv                eventos do autoscaling, com o minuto em que aconteceram
    comparativo.png            as três apps lado a lado nas métricas principais
    <app>/linha_do_tempo_hpa.png   base x hpa-1 x hpa-2 ao longo do teste
    <app>/linha_do_tempo_vpa.png   base x vpa-1 x vpa-2 ao longo do teste
    <app>/etapas.png               médias por etapa, os cinco experimentos

Tempo zero = início do k6 em cada experimento; como o perfil de carga é o mesmo, as curvas se alinham.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FuncFormatter  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

RAIZ = Path(__file__).resolve().parent
RESULTADOS = Path(os.environ.get("RESULTADOS_DIR", RAIZ / "results"))  # outro lugar só para testes
SAIDA = RESULTADOS / "_analise"
APPS = ["cofre-digital", "galeria-filtros", "bolsa-ficticia"]
EXPS = ["base", "hpa-1", "hpa-2", "vpa-1", "vpa-2"]
ROTULO = {
    "base": "base (sem autoscaling)",
    "hpa-1": "hpa-1 (CPU 70%, padrão)",
    "hpa-2": "hpa-2 (CPU 40%, agressiva)",
    "vpa-1": "vpa-1 (Recreate)",
    "vpa-2": "vpa-2 (InPlaceOrRecreate)",
}
# Uma cor fixa por experimento em todos os gráficos (validada com o validador de paleta do skill de
# dataviz: os trios base/hpa-1/hpa-2 e base/vpa-1/vpa-2 passam em todos os pares, inclusive daltonismo).
# A base é cinza e tracejada: é a referência, não mais uma categoria.
COR = {"base": "#8a8a8a", "hpa-1": "#257de0", "hpa-2": "#00b894", "vpa-1": "#f47230", "vpa-2": "#6a4ce2"}
ESTILO = {"base": (0, (4, 2))}
TINTA, TINTA2, GRADE = "#191919", "#666666", "#e6e6e6"

plt.rcParams.update({
    "font.size": 9, "axes.titlesize": 10, "axes.titleweight": "bold", "axes.titlelocation": "left",
    "axes.edgecolor": "#bdbdbd", "axes.labelcolor": TINTA2, "xtick.color": TINTA2, "ytick.color": TINTA2,
    "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True, "grid.color": GRADE,
    "grid.linewidth": 0.8, "legend.frameon": False, "figure.dpi": 110, "savefig.dpi": 140,
    "savefig.bbox": "tight", "text.color": TINTA,
})


# ---------------------------------------------------------------------------- leitura
def cpu_mem_efetivos(pod: dict) -> tuple[float | None, float | None, float | None]:
    """Request de CPU (núcleos), request de memória (MiB) e limite de CPU efetivos do pod.

    Usa os recursos aplicados ao container (status) quando existem: depois de um resize in-place eles
    são a verdade; o spec pode estar à frente enquanto o kubelet ainda não aplicou.
    """
    fonte = pod.get("aplicado") or pod["spec"]
    if fonte.get("req_cpu_m") is None:
        fonte = pod["spec"]
    cpu = fonte.get("req_cpu_m")
    lim = fonte.get("lim_cpu_m")
    return (cpu / 1000 if cpu is not None else None, fonte.get("req_mem_mib"),
            lim / 1000 if lim is not None else None)


def ler_coleta(arq: Path, t0: float) -> tuple[pd.DataFrame, dict]:
    linhas, vistos, inicial = [], {}, None
    resizes = 0
    for txt in arq.read_text().splitlines():
        a = json.loads(txt)
        vivos = [p for p in a["pods"] if not p["apagando"] and p["fase"] in ("Running", "Pending")]
        if inicial is None:
            inicial = {p["nome"] for p in a["pods"]}
        for p in vivos:
            req = (p["spec"]["req_cpu_m"], p["spec"]["req_mem_mib"])
            if p["nome"] in vistos and vistos[p["nome"]] != req:
                resizes += 1  # mesmo pod, requests diferentes: resize in-place
            vistos[p["nome"]] = req
        efet = [cpu_mem_efetivos(p) for p in vivos]
        uso = [p["uso"] for p in vivos if p.get("uso")]
        linha = {
            "ts": a["ts"], "t_min": (a["ts"] - t0) / 60,
            "replicas_prontas": sum(p["pronto"] for p in vivos),
            "pods_pendentes": sum(p["fase"] == "Pending" for p in vivos),
            "cpu_uso": sum(u["cpu_m"] for u in uso) / 1000 if uso else np.nan,
            "mem_uso_mib": sum(u["mem_mib"] for u in uso) if uso else np.nan,
            "cpu_reservada": sum(c for c, _, _ in efet if c is not None),
            "mem_reservada_mib": sum(m for _, m, _ in efet if m is not None),
            "cpu_req_pod": np.mean([c for c, _, _ in efet if c is not None]) if efet else np.nan,
            "mem_req_pod_mib": np.mean([m for _, m, _ in efet if m is not None]) if efet else np.nan,
            "cpu_lim_pod": np.mean([lim for _, _, lim in efet if lim is not None]) if efet else np.nan,
            "reinicios": sum(p["reinicios"] for p in a["pods"]),
        }
        if "hpa" in a:
            linha.update(hpa_desejadas=a["hpa"]["desejadas"], hpa_cpu_pct=a["hpa"]["cpu_util_pct"],
                         hpa_alvo_pct=a["hpa"]["cpu_alvo_pct"])
        if "vpa" in a:
            alvo = a["vpa"]["target"]
            linha.update(vpa_cpu_alvo=alvo["cpu_m"] / 1000 if alvo["cpu_m"] else np.nan,
                         vpa_mem_alvo_mib=alvo["mem_mib"] if alvo["mem_mib"] else np.nan)
        if "no" in a:
            linha.update(no_cpu_pct=100 * a["no"]["cpu_m"] / a["no"]["aloc_cpu_m"])
        linhas.append(linha)
    extra = {"pods_criados": len(set(vistos) - (inicial or set())), "resizes_inplace": resizes}
    return pd.DataFrame(linhas), extra


def ler_eventos(arq: Path, app: str, ini: float, fim: float) -> pd.DataFrame:
    if not arq.exists():
        return pd.DataFrame()
    linhas = []
    for e in json.loads(arq.read_text()).get("items", []):
        obj = e.get("involvedObject", {})
        if not obj.get("name", "").startswith(app):
            continue
        quando = e.get("lastTimestamp") or e.get("eventTime") or e.get("firstTimestamp")
        if not quando:
            continue
        ts = datetime.fromisoformat(quando.replace("Z", "+00:00")).timestamp()
        if not ini - 5 <= ts <= fim:
            continue
        linhas.append({"ts": ts, "t_min": round((ts - ini) / 60, 2), "tipo_objeto": obj.get("kind"),
                       "objeto": obj.get("name"), "motivo": e.get("reason"), "vezes": e.get("count") or 1,
                       "mensagem": (e.get("message") or "").replace("\n", " ")[:300]})
    return pd.DataFrame(linhas).sort_values("ts") if linhas else pd.DataFrame()


def carregar() -> dict:
    dados = {}
    for app in APPS:
        for exp in EXPS:
            pasta = RESULTADOS / app / exp
            if not (pasta / "k6.json").exists() or not (pasta / "coleta.jsonl").exists():
                continue
            k6 = json.loads((pasta / "k6.json").read_text())
            t0 = k6["inicio_epoch"]
            serie = pd.read_csv(pasta / "k6_serie.csv")
            serie["t_min"] = (serie.ts_epoch - t0) / 60
            coleta, extra = ler_coleta(pasta / "coleta.jsonl", t0)
            dados[(app, exp)] = {
                "k6": k6, "serie": serie, "etapas": pd.read_csv(pasta / "k6_etapas.csv"), "coleta": coleta,
                "eventos": ler_eventos(pasta / "eventos.json", app, t0, k6["fim_epoch"] + 60), **extra,
            }
    return dados


# ---------------------------------------------------------------------------- tabelas
def media_janela(df: pd.DataFrame, coluna: str, ini: float, fim: float, f="mean"):
    j = df[(df.ts >= ini) & (df.ts < fim)][coluna] if coluna in df else pd.Series(dtype=float)
    return getattr(j, f)() if len(j) else np.nan


def tabela_etapas(dados: dict) -> pd.DataFrame:
    linhas = []
    for (app, exp), d in dados.items():
        c = d["coleta"]
        for e in d["etapas"].itertuples():
            ini, fim = e.patamar_epoch, e.fim_epoch
            cpu_uso = media_janela(c, "cpu_uso", ini, fim)
            cpu_res = media_janela(c, "cpu_reservada", ini, fim)
            linhas.append({
                "app": app, "experimento": exp, "etapa": e.etapa, "ordem": e.ordem, "usuarios": e.vus,
                "req_s": e.req_s, "lat_media_ms": e.lat_media_ms, "lat_p50_ms": e.lat_p50_ms,
                "lat_p95_ms": e.lat_p95_ms, "lat_p99_ms": e.lat_p99_ms,
                "falhas_http_pct": e.falhas_http_pct, "falhas_check_pct": e.falhas_check_pct,
                "cache_acerto_pct": e.cache_acerto_pct,
                "replicas_media": media_janela(c, "replicas_prontas", ini, fim),
                "replicas_max": media_janela(c, "replicas_prontas", ini, fim, "max"),
                "cpu_uso_nucleos": cpu_uso, "cpu_reservada_nucleos": cpu_res,
                "cpu_req_pod_nucleos": media_janela(c, "cpu_req_pod", ini, fim),
                "mem_uso_mib": media_janela(c, "mem_uso_mib", ini, fim),
                "mem_reservada_mib": media_janela(c, "mem_reservada_mib", ini, fim),
                "eficiencia_cpu_pct": 100 * cpu_uso / cpu_res if cpu_res else np.nan,
            })
    return pd.DataFrame(linhas)


def tempo_reacao(c: pd.DataFrame, etapas: pd.DataFrame) -> float:
    """Segundos entre o início da etapa 'media' e a primeira mudança de capacidade (réplicas ou requests)."""
    e = etapas[etapas.ordem == 1]
    if e.empty or c.empty:
        return np.nan
    ini = e.inicio_epoch.iloc[0]
    antes = c[c.ts < ini].tail(1)
    if antes.empty:
        return np.nan
    cap0 = (antes.replicas_prontas.iloc[0], round(antes.cpu_reservada.iloc[0], 3))
    depois = c[c.ts >= ini]
    mudou = depois[(depois.replicas_prontas != cap0[0]) | (depois.cpu_reservada.round(3) != cap0[1])]
    return float(mudou.ts.iloc[0] - ini) if len(mudou) else np.nan


def janelas_sem_resposta(s: pd.DataFrame, c: pd.DataFrame) -> int:
    """Janelas do k6 com usuários ativos e nenhuma resposta enquanto o coletor via um pod pronto.
    Ignora os primeiros 15 s (o cofre leva ~1 s por requisição e a primeira janela pode ficar vazia) e a
    última janela, que é cortada no fim do teste."""
    s = s.iloc[:-1]
    vazias = s[(s.usuarios > 0) & (s.req_s.fillna(0) < 0.5) & (s.t_s >= 15)]
    if not len(vazias) or not len(c):
        return 0
    idx = np.clip(np.searchsorted(c.ts.values, vazias.ts_epoch.values), 0, len(c) - 1)
    return int((c.replicas_prontas.values[idx] > 0).sum())


def tabela_experimentos(dados: dict) -> pd.DataFrame:
    linhas = []
    for (app, exp), d in dados.items():
        k6, c, s = d["k6"], d["coleta"], d["serie"]
        ini, fim = k6["inicio_epoch"], k6["fim_epoch"]
        j = c[(c.ts >= ini) & (c.ts <= fim)]
        dt_min = j.ts.diff().fillna(0) / 60  # integra em degraus de ~5 s
        m = k6["metricas"]
        chk = m.get("checks", {}).get("values", {"passes": 0, "fails": 0})
        ev = d["eventos"]
        motivos = ev.motivo.value_counts().to_dict() if len(ev) else {}
        linhas.append({
            "app": app, "experimento": exp,
            "requisicoes": int(m["http_reqs"]["values"]["count"]), "req_s": m["http_reqs"]["values"]["rate"],
            "lat_p50_ms": m["http_req_duration"]["values"]["med"],
            "lat_p95_ms": m["http_req_duration"]["values"]["p(95)"],
            "lat_p99_ms": m["http_req_duration"]["values"]["p(99)"],
            "falhas_http_pct": 100 * m["http_req_failed"]["values"]["rate"],
            "falhas_check_pct": 100 * chk["fails"] / max(1, chk["passes"] + chk["fails"]),
            "replicas_media": j.replicas_prontas.mean(), "replicas_max": j.replicas_prontas.max(),
            "cpu_uso_nucleo_min": float((j.cpu_uso.fillna(0) * dt_min).sum()),
            "cpu_reservada_nucleo_min": float((j.cpu_reservada * dt_min).sum()),
            "mem_reservada_gib_min": float((j.mem_reservada_mib * dt_min).sum() / 1024),
            "eficiencia_cpu_pct": 100 * (j.cpu_uso.fillna(0) * dt_min).sum() / max(1e-9, (j.cpu_reservada * dt_min).sum()),
            "cpu_req_pod_final": j.cpu_req_pod.iloc[-1] if len(j) else np.nan,
            "mem_req_pod_final_mib": j.mem_req_pod_mib.iloc[-1] if len(j) else np.nan,
            "pods_criados": d["pods_criados"], "resizes_inplace": d["resizes_inplace"],
            "reinicios": int(j.reinicios.max() - j.reinicios.min()) if len(j) else 0,
            "tempo_reacao_s": tempo_reacao(c, d["etapas"]),
            "janelas_p95_acima_1s_pct": 100 * (s.lat_p95_ms > 1000).mean(),
            # critério de validade (README): janela de 5 s com usuários ativos, nenhuma resposta e algum pod
            # pronto = a carga não chegou ao cluster (rede/LB), e não um efeito do autoscaler
            "janelas_sem_resposta_pod_pronto": janelas_sem_resposta(s, c),
            "eventos": "; ".join(f"{k}={v}" for k, v in sorted(motivos.items())),
        })
    return pd.DataFrame(linhas)


# ---------------------------------------------------------------------------- gráficos
def sombrear_etapas(axes, etapas: pd.DataFrame, t0: float) -> None:
    for i, e in enumerate(etapas.itertuples()):
        x0, x1 = (e.inicio_epoch - t0) / 60, (e.fim_epoch - t0) / 60
        for ax in axes:
            if i % 2 == 0:
                ax.axvspan(x0, x1, color="#f2f2f2", lw=0, zorder=0)
        # nome da etapa dentro do primeiro painel, no alto (fora dele colidiria com o título)
        axes[0].text((x0 + x1) / 2, 0.96, f"{e.etapa}\n{e.vus}", transform=axes[0].get_xaxis_transform(),
                     ha="center", va="top", fontsize=7.5, color=TINTA)


def linha(ax, x, y, exp: str, **kw) -> None:
    ax.plot(x, y, color=COR[exp], lw=1.6, ls=ESTILO.get(exp, "-"), label=ROTULO[exp], **kw)


def suave(s: pd.Series, n: int = 3) -> pd.Series:
    return s.rolling(n, center=True, min_periods=1).median()


def linha_do_tempo(app: str, dados: dict, grupo: str, destino: Path) -> None:
    exps = [e for e in ("base", f"{grupo}-1", f"{grupo}-2") if (app, e) in dados]
    if len(exps) < 2:
        return
    ref = dados[(app, exps[0])]
    if grupo == "hpa":
        paineis = [
            ("Usuários simultâneos (carga do k6)", None),
            ("Vazão (req/s)", lambda d: (d["serie"].t_min, suave(d["serie"].req_s))),
            ("Latência p95 (s, escala log)", lambda d: (d["serie"].t_min, suave(d["serie"].lat_p95_ms) / 1000)),
            ("Réplicas prontas", lambda d: (d["coleta"].t_min, d["coleta"].replicas_prontas)),
            ("CPU reservada: soma dos requests (núcleos)", lambda d: (d["coleta"].t_min, d["coleta"].cpu_reservada)),
            ("CPU usada (núcleos)", lambda d: (d["coleta"].t_min, d["coleta"].cpu_uso)),
        ]
    else:
        paineis = [
            ("Usuários simultâneos (carga do k6)", None),
            ("Vazão (req/s)", lambda d: (d["serie"].t_min, suave(d["serie"].req_s))),
            ("Latência p95 (s, escala log)", lambda d: (d["serie"].t_min, suave(d["serie"].lat_p95_ms) / 1000)),
            ("Request de CPU por pod (núcleos); pontilhado = alvo do VPA",
             lambda d: (d["coleta"].t_min, d["coleta"].cpu_req_pod)),
            ("Request de memória por pod (MiB); pontilhado = alvo do VPA",
             lambda d: (d["coleta"].t_min, d["coleta"].mem_req_pod_mib)),
            ("CPU usada (núcleos)", lambda d: (d["coleta"].t_min, d["coleta"].cpu_uso)),
        ]
    fig, axes = plt.subplots(len(paineis), 1, figsize=(10, 2.1 * len(paineis)), sharex=True)
    sombrear_etapas(axes, ref["etapas"], ref["k6"]["inicio_epoch"])
    for ax, (titulo, f) in zip(axes, paineis):
        ax.set_title(titulo, pad=4)
        if f is None:  # a carga é a mesma em todos: desenha uma vez, em cinza
            ax.fill_between(ref["serie"].t_min, ref["serie"].usuarios, step="mid", color="#bdbdbd", lw=0)
            ax.set_ylim(0, ref["serie"].usuarios.max() * 1.45)
            continue
        for exp in exps:
            x, y = f(dados[(app, exp)])
            linha(ax, x, y, exp, drawstyle="steps-post" if "Réplicas" in titulo else "default")
            c = dados[(app, exp)]["coleta"]
            if "alvo do VPA" in titulo and exp != "base":
                col = "vpa_cpu_alvo" if "CPU" in titulo else "vpa_mem_alvo_mib"
                if col in c:
                    ax.plot(c.t_min, c[col], color=COR[exp], lw=1.2, ls=":")
        if "log" in titulo:
            ax.set_yscale("log")
            ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
            ax.yaxis.set_minor_formatter(FuncFormatter(lambda v, _: f"{v:g}" if f"{v:.0e}"[0] in "25" else ""))
        else:
            ax.set_ylim(bottom=0)
        if "Réplicas" in titulo:
            ax.yaxis.get_major_locator().set_params(integer=True)
    axes[-1].set_xlabel("minutos desde o início da carga")
    # legenda na linha do título, fora dos painéis, para não cobrir as curvas
    h, l = axes[1].get_legend_handles_labels()
    fig.legend(h, l, loc="upper right", bbox_to_anchor=(0.995, 1.0), ncol=3, fontsize=8.5)
    fig.suptitle(f"{app}: {'HPA' if grupo == 'hpa' else 'VPA'} x base", x=0.01, ha="left", fontsize=12,
                 fontweight="bold", y=1.0)
    fig.tight_layout()
    fig.savefig(destino / f"linha_do_tempo_{grupo}.png")
    plt.close(fig)


def barras_agrupadas(ax, g: pd.DataFrame, coluna: str, etapas: list[str], exps: list[str]) -> None:
    largura = 0.8 / len(exps)
    x = np.arange(len(etapas))
    for i, exp in enumerate(exps):
        v = g[g.experimento == exp].set_index("etapa").reindex(etapas)[coluna]
        ax.bar(x + (i - (len(exps) - 1) / 2) * largura, v, largura * 0.9, color=COR[exp], label=ROTULO[exp],
               hatch="///" if exp == "base" else None, edgecolor="white", lw=0.6)
    ax.set_xticks(x, etapas)
    ax.grid(axis="x", visible=False)


def grafico_etapas(app: str, te: pd.DataFrame, destino: Path) -> None:
    g = te[te.app == app]
    if g.empty:
        return
    etapas = g.sort_values("ordem").drop_duplicates("etapa").etapa.tolist()
    exps = [e for e in EXPS if e in set(g.experimento)]
    metricas = [
        ("lat_p95_ms", "Latência p95 (ms, escala log)"), ("req_s", "Vazão (req/s)"),
        ("falhas_check_pct", "Falhas (% dos checks)"), ("replicas_media", "Réplicas prontas (média)"),
        ("cpu_reservada_nucleos", "CPU reservada (núcleos)"), ("eficiencia_cpu_pct", "CPU usada / reservada (%)"),
    ]
    fig, axes = plt.subplots(2, 3, figsize=(14, 6.8))
    for ax, (col, titulo) in zip(axes.flat, metricas):
        barras_agrupadas(ax, g, col, etapas, exps)
        ax.set_title(titulo)
        if "log" in titulo:
            ax.set_yscale("log")
            ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
            ax.yaxis.set_minor_formatter(FuncFormatter(lambda v, _: f"{v:g}" if f"{v:.0e}"[0] in "25" else ""))
    h, l = axes.flat[0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", bbox_to_anchor=(0.5, 0.0), ncol=5, fontsize=8.5)
    fig.suptitle(f"{app}: médias por etapa (patamar, sem a rampa)", x=0.01, ha="left", fontsize=12, fontweight="bold")
    fig.tight_layout(rect=(0, 0.05, 1, 1))
    fig.savefig(destino / "etapas.png")
    plt.close(fig)


def grafico_comparativo(tx: pd.DataFrame, destino: Path) -> None:
    if tx.empty:
        return
    metricas = [
        ("lat_p95_ms", "Latência p95 do teste (ms)"), ("falhas_check_pct", "Falhas (% dos checks)"),
        ("cpu_reservada_nucleo_min", "CPU reservada (núcleo·min)"), ("eficiencia_cpu_pct", "CPU usada / reservada (%)"),
    ]
    apps = [a for a in APPS if a in set(tx.app)]
    fig, axes = plt.subplots(len(apps), len(metricas), figsize=(15, 2.9 * len(apps)), squeeze=False)
    for i, app in enumerate(apps):
        g = tx[tx.app == app].set_index("experimento")
        exps = [e for e in EXPS if e in g.index]
        for j, (col, titulo) in enumerate(metricas):
            ax = axes[i, j]
            v = g.loc[exps, col]
            barras = ax.bar(range(len(exps)), v, 0.7, color=[COR[e] for e in exps], edgecolor="white",
                            hatch=["///" if e == "base" else None for e in exps])
            ax.bar_label(barras, fmt="%.0f" if v.max() >= 10 else ("%.1f" if v.max() >= 1 else "%.2f"), fontsize=7.5, color=TINTA2, padding=2)
            ax.set_xticks(range(len(exps)), exps, fontsize=8)
            ax.grid(axis="x", visible=False)
            ax.set_title(titulo if i == 0 else "", fontsize=9)
            if j == 0:
                ax.set_ylabel(app, fontsize=10, color=TINTA, fontweight="bold")
    fig.suptitle("HPA x VPA nas três apps (teste inteiro)", x=0.01, ha="left", fontsize=12, fontweight="bold")
    fig.tight_layout()
    fig.savefig(destino / "comparativo.png")
    plt.close(fig)


def main() -> None:
    dados = carregar()
    if not dados:
        raise SystemExit("nenhum experimento em autoscaling/results/ (rode autoscaling/experimento/experimento.sh)")
    SAIDA.mkdir(parents=True, exist_ok=True)
    te, tx = tabela_etapas(dados), tabela_experimentos(dados)
    te.round(3).to_csv(SAIDA / "resumo_etapas.csv", index=False)
    tx.round(3).to_csv(SAIDA / "resumo_experimentos.csv", index=False)
    eventos = [d["eventos"].assign(app=a, experimento=e) for (a, e), d in dados.items() if len(d["eventos"])]
    if eventos:
        pd.concat(eventos)[["app", "experimento", "t_min", "tipo_objeto", "objeto", "motivo", "vezes", "mensagem"]] \
            .to_csv(SAIDA / "eventos.csv", index=False)
    for app in APPS:
        if not any(a == app for a, _ in dados):
            continue
        destino = SAIDA / app
        destino.mkdir(exist_ok=True)
        linha_do_tempo(app, dados, "hpa", destino)
        linha_do_tempo(app, dados, "vpa", destino)
        grafico_etapas(app, te, destino)
        print(f"{app}: {sorted(e for a, e in dados if a == app)} -> {destino}/")
    grafico_comparativo(tx, SAIDA)
    print(f"tabelas e comparativo em {SAIDA}/")


if __name__ == "__main__":
    main()
