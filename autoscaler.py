"""Autoscaler da API Flask baseado em métricas do Prometheus.

Este script corre fora dos contentores e implementa um mecanismo simples de
"horizontal pod autoscaling":

- A cada CHECK_INTERVAL_SECONDS faz queries à API HTTP do Prometheus
    (PROMETHEUS_URL) para recolher quatro métricas agregadas sobre o serviço:

    - CPU_QUERY: utilização agregada de CPU dos contentores "api" (via cAdvisor).
    - REQUEST_RATE_QUERY: taxa total de pedidos/segundo na aplicação
        (app_requests_total).
    - ERROR_RATE_QUERY: taxa de respostas 5xx/segundo
        (app_requests_status_total com status 5xx).
    - LATENCY_P95_QUERY: latência P95 dos pedidos em segundos
        (histograma app_request_duration_seconds_bucket).

- A lógica de decisão é:

    - SCALE UP se houver sinais de carga elevada:
        - CPU acima de CPU_SCALE_UP_THRESHOLD OU
        - taxa de pedidos acima de LOAD_SCALE_UP_THRESHOLD OU
        - latência P95 acima de LATENCY_SCALE_UP_THRESHOLD.

    - SCALE DOWN se o sistema estiver "folgado":
        - CPU abaixo de CPU_SCALE_DOWN_THRESHOLD (ou sem dado de CPU) E
        - taxa de pedidos abaixo de LOAD_SCALE_DOWN_THRESHOLD E
        - latência P95 abaixo de LATENCY_SCALE_DOWN_THRESHOLD E
        - taxa de erros abaixo de ERROR_RATE_MAX_FOR_SCALE_DOWN.

- Quando decide escalar, o script ajusta o número de réplicas entre MIN_REPLICAS
    e MAX_REPLICAS, invocando o Docker Compose via
    "docker compose up -d --scale api=N" no diretório do projeto.

Isto permite demonstrar um autoscaling "caseiro" controlado por métricas reais
da aplicação e da infraestrutura, sem recorrer a Kubernetes.
"""

import subprocess
import time
import requests

PROMETHEUS_URL = "http://localhost:9090/api/v1/query"

# =============================
#  Prometheus queries
# =============================

# CPU agregada do serviço api (via cAdvisor). A expressão é genérica e tenta apanhar
# qualquer container cujo nome contenha "api".
CPU_QUERY = (
    'sum(rate(container_cpu_usage_seconds_total'
    '{container=~".*api.*"}[30s]))'
)

# Taxa total de pedidos/segundo na aplicação.
REQUEST_RATE_QUERY = "sum(rate(app_requests_total[30s]))"

# Taxa de erros 5xx/segundo.
ERROR_RATE_QUERY = (
    'sum(rate(app_requests_status_total{status=~"5.."}[30s]))'
)

# Latência P95 (segundos) dos pedidos.
LATENCY_P95_QUERY = (
    'histogram_quantile(0.95, '
    'sum by (le) (rate(app_request_duration_seconds_bucket[30s])))'
)


# =============================
#  Parâmetros de autoscaling
# =============================

MIN_REPLICAS = 1
MAX_REPLICAS = 6

# Thresholds de subida/descida baseados em várias métricas.
CPU_SCALE_UP_THRESHOLD = 0.5    # ~50% de um core.
CPU_SCALE_DOWN_THRESHOLD = 0.15 # ~15%

LOAD_SCALE_UP_THRESHOLD = 2.0   # > 2 requests/segundo -> scale up
LOAD_SCALE_DOWN_THRESHOLD = 0.3 # < 0.3 requests/segundo -> scale down

LATENCY_SCALE_UP_THRESHOLD = 0.4   # P95 > 0.4s -> scale up
LATENCY_SCALE_DOWN_THRESHOLD = 0.15 # P95 < 0.15s ajuda a permitir scale down

ERROR_RATE_MAX_FOR_SCALE_DOWN = 0.1  # se erros > 0.1 req/s, não faz scale down

CHECK_INTERVAL_SECONDS = 10
PROJECT_DIR = "/home/joaofaria"


def query_prometheus(expr: str) -> list[dict]:
    resp = requests.get(PROMETHEUS_URL, params={"query": expr}, timeout=5)
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "success":
        return []
    return data.get("data", {}).get("result", [])


def _get_scalar(expr: str) -> float | None:
    """Executa uma query PromQL e devolve o primeiro valor como float, ou None."""
    results = query_prometheus(expr)
    if not results:
        return None
    try:
        return float(results[0].get("value", [0, "0"])[1])
    except (TypeError, ValueError):
        return None


def get_metrics() -> dict:
    """Devolve um dicionário de métricas de carga atuais.

    keys:
      - cpu: float | None (cores)
      - request_rate: float (req/s)
      - error_rate: float (req/s)
      - latency_p95: float | None (segundos)
    """

    cpu = _get_scalar(CPU_QUERY)
    request_rate = _get_scalar(REQUEST_RATE_QUERY) or 0.0
    error_rate = _get_scalar(ERROR_RATE_QUERY) or 0.0
    latency_p95 = _get_scalar(LATENCY_P95_QUERY)

    metrics = {
        "cpu": cpu,
        "request_rate": request_rate,
        "error_rate": error_rate,
        "latency_p95": latency_p95,
    }
    return metrics


def scale_api(new_replicas: int) -> None:
    new_replicas = max(MIN_REPLICAS, min(MAX_REPLICAS, new_replicas))
    print(f"[autoscaler] Scaling api to {new_replicas} replicas...")
    subprocess.run(
        ["docker", "compose", "up", "-d", "--scale", f"api={new_replicas}"],
        cwd=PROJECT_DIR,
        check=False,
    )


def main() -> None:
    """Loop principal do autoscaler.

    Mantém o número de réplicas atual em "current_replicas" e, de X em X
    segundos, consulta as métricas no Prometheus e decide se deve aumentar ou
    diminuir uma réplica de cada vez, respeitando o período de cooldown entre
    operações de scale.
    """

    print("[autoscaler] Starting autoscaler loop...")
    last_scale_time = 0.0
    cooldown = 20  # segundos mínimos entre operações de scale
    current_replicas = MIN_REPLICAS

    while True:
        try:
            metrics = get_metrics()
            now = time.time()

            cpu = metrics["cpu"]
            request_rate = metrics["request_rate"]
            error_rate = metrics["error_rate"]
            latency_p95 = metrics["latency_p95"]

            print("[autoscaler] "
                  f"cpu={cpu if cpu is not None else 'NA'} cores, "
                  f"request_rate={request_rate:.2f} req/s, "
                  f"error_rate={error_rate:.2f} req/s, "
                f"latency_p95={latency_p95 if latency_p95 is not None else 'NA'} s, "
                f"current_replicas={current_replicas}")

            if now - last_scale_time < cooldown:
                time.sleep(CHECK_INTERVAL_SECONDS)
                continue
            new_replicas = current_replicas

            # ------------------------------
            # Decisão de scale UP
            # ------------------------------
            scale_up = False

            if cpu is not None and cpu > CPU_SCALE_UP_THRESHOLD:
                scale_up = True

            if request_rate > LOAD_SCALE_UP_THRESHOLD:
                scale_up = True

            if latency_p95 is not None and latency_p95 > LATENCY_SCALE_UP_THRESHOLD:
                scale_up = True

            # ------------------------------
            # Decisão de scale DOWN
            # ------------------------------
            scale_down = False

            if (
                (cpu is None or cpu < CPU_SCALE_DOWN_THRESHOLD)
                and request_rate < LOAD_SCALE_DOWN_THRESHOLD
                and (latency_p95 is None or latency_p95 < LATENCY_SCALE_DOWN_THRESHOLD)
                and error_rate < ERROR_RATE_MAX_FOR_SCALE_DOWN
            ):
                scale_down = True

            if scale_up and current_replicas < MAX_REPLICAS:
                new_replicas = current_replicas + 1
            elif scale_down and current_replicas > MIN_REPLICAS:
                new_replicas = current_replicas - 1

            if new_replicas != current_replicas:
                scale_api(new_replicas)
                current_replicas = new_replicas
                last_scale_time = now

        except Exception as e:
            print(f"[autoscaler] Error: {e}")

        time.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
