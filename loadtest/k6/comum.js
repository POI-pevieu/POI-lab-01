// Partes comuns dos scripts k6: perfil de carga e gravação do resumo em JSON.
//
// Variáveis (-e NOME=valor):
//   VUS       usuários simultâneos no patamar
//   RAMPA     tempo de subida até VUS (padrão 10s)
//   DURACAO   tempo no patamar (padrão 2m)
//   SAIDA     caminho do JSON de resumo (sem SAIDA, só imprime no terminal)
//   APP, CENARIO, NIVEL   gravados no JSON para identificar a execução
//
// Perfil em escada (atividade 5.2, autoscaling): com ETAPAS, VUS e DURACAO são ignorados e o teste
// passa por vários patamares seguidos, cada um precedido de uma rampa de RAMPA:
//   ETAPAS        nome:usuarios:duracao separados por vírgula
//                 ex.: baixa:4:2m,media:16:3m,alta:32:3m,pico:64:3m,final:4:5m
//   NOVA_CONEXAO  1 = abre uma conexão TCP nova a cada requisição (noConnectionReuse). Sem isso, cada
//                 usuário fica preso ao pod que atendeu sua primeira conexão e as réplicas criadas
//                 pelo HPA quase não recebem carga (o kube-proxy balanceia por conexão, não por requisição).

function segundos(txt) {
  const m = /^(\d+(?:\.\d+)?)(ms|s|m|h)$/.exec(txt);
  if (!m) throw new Error(`duração inválida: ${txt} (use 30s, 2m...)`);
  return Number(m[1]) * { ms: 0.001, s: 1, m: 60, h: 3600 }[m[2]];
}

const RAMPA = __ENV.RAMPA || '10s';
const DURACAO = __ENV.DURACAO || '2m';

// [{nome, vus, duracao}] a partir de ETAPAS, ou null fora do modo escada
function lerEtapas() {
  if (!__ENV.ETAPAS) return null;
  return __ENV.ETAPAS.split(',').map((txt) => {
    const [nome, vus, duracao] = txt.trim().split(':');
    if (!nome || !(Number(vus) > 0) || !duracao) throw new Error(`etapa inválida: "${txt}" (use nome:usuarios:duracao)`);
    segundos(duracao); // valida
    return { nome, vus: Number(vus), duracao };
  });
}

const ETAPAS = lerEtapas();

export function opcoes(vusPadrao) {
  const base = {
    summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
    noConnectionReuse: __ENV.NOVA_CONEXAO === '1',
  };
  if (ETAPAS) {
    return {
      ...base,
      stages: ETAPAS.flatMap((e) => [
        { duration: RAMPA, target: e.vus },
        { duration: e.duracao, target: e.vus },
      ]),
    };
  }
  const vus = Number(__ENV.VUS || vusPadrao);
  return {
    ...base,
    stages: [
      { duration: RAMPA, target: vus },
      { duration: DURACAO, target: vus },
    ],
  };
}

export function resumo(data) {
  const fim = Date.now() / 1000;
  const m = data.metrics;
  const vus = ETAPAS ? Math.max(...ETAPAS.map((e) => e.vus)) : Number(__ENV.VUS);
  const inicio = fim - data.state.testRunDurationMs / 1000;
  const execucao = {
    app: __ENV.APP,
    cenario: __ENV.CENARIO,
    nivel: __ENV.NIVEL,
    vus,
    rampa_s: segundos(RAMPA),
    duracao_s: ETAPAS ? ETAPAS.reduce((s, e) => s + segundos(RAMPA) + segundos(e.duracao), 0) : segundos(DURACAO),
    inicio_epoch: inicio,
    fim_epoch: fim,
    nova_conexao: __ENV.NOVA_CONEXAO === '1',
    metricas: m,
  };
  if (ETAPAS) {
    // linha do tempo das etapas, em epoch: [inicio, fim) inclui a rampa; patamar_epoch marca o fim da rampa
    let t = inicio;
    execucao.etapas = ETAPAS.map((e) => {
      const etapa = { nome: e.nome, vus: e.vus, inicio_epoch: t, patamar_epoch: t + segundos(RAMPA) };
      t = etapa.patamar_epoch + segundos(e.duracao);
      etapa.fim_epoch = t;
      return etapa;
    });
  }

  const lat = m.http_req_duration.values;
  const chk = m.checks ? m.checks.values : { passes: 0, fails: 0 };
  const falhas = (100 * chk.fails) / Math.max(1, chk.passes + chk.fails);
  const linha = `  ${__ENV.NIVEL || '-'} (${ETAPAS ? 'até ' : ''}${vus} VUs): ${m.http_reqs.values.rate.toFixed(1)} req/s, ` +
    `p50 ${lat.med.toFixed(0)} ms, p95 ${lat['p(95)'].toFixed(0)} ms, falhas ${falhas.toFixed(1)}%\n`;

  const saida = { stdout: linha };
  if (__ENV.SAIDA) saida[__ENV.SAIDA] = JSON.stringify(execucao, null, 2);
  return saida;
}
