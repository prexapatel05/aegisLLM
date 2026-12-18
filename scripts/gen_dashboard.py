"""Generates deploy/grafana/dashboards/aegis.json (dashboard as code).

Edit the panel list here, then run:  uv run python scripts/gen_dashboard.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parents[1] / "deploy" / "grafana" / "dashboards" / "aegis.json"
# A datasource variable, so the same JSON works with the local Prometheus and when
# imported into Grafana Cloud (whose Prometheus datasource has another uid).
DS = {"type": "prometheus", "uid": "${ds}"}

_next_id = 0


def _id() -> int:
    global _next_id
    _next_id += 1
    return _next_id


def target(expr: str, legend: str = "") -> dict[str, Any]:
    return {
        "datasource": DS,
        "expr": expr,
        "legendFormat": legend,
        "refId": chr(64 + _id() % 26 or 1),
    }


def timeseries(
    title: str,
    targets: list[dict[str, Any]],
    x: int,
    y: int,
    w: int = 12,
    h: int = 8,
    unit: str = "short",
    description: str = "",
) -> dict[str, Any]:
    return {
        "id": _id(),
        "type": "timeseries",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": targets,
        "fieldConfig": {
            "defaults": {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 8}},
            "overrides": [],
        },
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom"},
            "tooltip": {"mode": "multi"},
        },
    }


def stat(
    title: str, expr: str, x: int, y: int, unit: str = "short", w: int = 4, decimals: int = 1
) -> dict[str, Any]:
    return {
        "id": _id(),
        "type": "stat",
        "title": title,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": 4},
        "targets": [target(expr)],
        "fieldConfig": {"defaults": {"unit": unit, "decimals": decimals}, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"]},
            "colorMode": "value",
            "graphMode": "area",
        },
    }


def breaker_panel(x: int, y: int) -> dict[str, Any]:
    return {
        "id": _id(),
        "type": "state-timeline",
        "title": "Circuit breaker state",
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": 12, "h": 8},
        "targets": [target("max by (provider) (aegis_breaker_state)", "{{provider}}")],
        "fieldConfig": {
            "defaults": {
                "mappings": [
                    {
                        "type": "value",
                        "options": {
                            "0": {"text": "CLOSED", "color": "green"},
                            "1": {"text": "HALF_OPEN", "color": "yellow"},
                            "2": {"text": "OPEN", "color": "red"},
                        },
                    }
                ],
                "thresholds": {"mode": "absolute", "steps": [{"color": "green", "value": None}]},
            },
            "overrides": [],
        },
        "options": {"showValue": "auto", "mergeValues": True},
    }


# $__rate_interval adapts to the scrape interval (5 s locally, 1 min on Grafana Cloud)
RATE = "[$__rate_interval]"
panels = [
    # row 1: headline numbers
    stat("Requests / s", f"sum(rate(aegis_request_seconds_count{RATE}))", 0, 0, "reqps"),
    stat(
        "Success rate",
        f'sum(rate(aegis_request_seconds_count{{status=~"2.."}}{RATE})) / '
        f"sum(rate(aegis_request_seconds_count{RATE}))",
        4,
        0,
        "percentunit",
        decimals=2,
    ),
    stat(
        "Cache hit rate",
        f'sum(rate(aegis_cache_results_total{{result=~"HIT.*"}}{RATE})) / '
        f'sum(rate(aegis_cache_results_total{{result!="BYPASS"}}{RATE}))',
        8,
        0,
        "percentunit",
    ),
    stat(
        "p99 overhead",
        f"histogram_quantile(0.99, sum by (le) (rate(aegis_overhead_seconds_bucket{RATE})))",
        12,
        0,
        "s",
        decimals=4,
    ),
    stat("Event loop lag (max)", "max(aegis_event_loop_lag_seconds)", 16, 0, "s", decimals=4),
    stat("Inflight streams", "sum(aegis_inflight_streams)", 20, 0, "short", decimals=0),
    # row 2: latency
    timeseries(
        "Request latency p50 / p95 / p99",
        [
            target(
                f"histogram_quantile({q}, sum by (le) (rate(aegis_request_seconds_bucket{RATE})))",
                f"p{int(q * 100)}",
            )
            for q in (0.5, 0.95, 0.99)
        ],
        0,
        4,
        unit="s",
    ),
    timeseries(
        "Time to first token p95 by provider",
        [
            target(
                "histogram_quantile(0.95, sum by (le, provider) "
                f"(rate(aegis_ttft_seconds_bucket{RATE})))",
                "{{provider}}",
            ),
        ],
        12,
        4,
        unit="s",
    ),
    # row 3: traffic
    timeseries(
        "Requests / s by status",
        [
            target(f"sum by (status) (rate(aegis_request_seconds_count{RATE}))", "{{status}}"),
        ],
        0,
        12,
        unit="reqps",
    ),
    timeseries(
        "Requests / s by provider",
        [
            target(f"sum by (provider) (rate(aegis_request_seconds_count{RATE}))", "{{provider}}"),
        ],
        12,
        12,
        unit="reqps",
    ),
    # row 4: resilience
    breaker_panel(0, 20),
    timeseries(
        "Upstream failures and failovers",
        [
            target(
                f"sum by (provider, kind) (rate(aegis_upstream_failures_total{RATE}))",
                "{{provider}} {{kind}}",
            ),
            target(f"sum by (to) (rate(aegis_failovers_total{RATE}))", "failover to {{to}}"),
        ],
        12,
        20,
        unit="ops",
    ),
    # row 5: cache + limits
    timeseries(
        "Cache results",
        [
            target(f"sum by (result) (rate(aegis_cache_results_total{RATE}))", "{{result}}"),
            target(
                f"sum by (reason) (rate(aegis_embed_skips_total{RATE}))",
                "embed skipped: {{reason}}",
            ),
            target(
                f"sum by (reason) (rate(aegis_cache_recheck_rejections_total{RATE}))",
                "re-check rejected: {{reason}}",
            ),
        ],
        0,
        28,
        unit="ops",
    ),
    timeseries(
        "Rate-limit rejections and PII masks",
        [
            target(
                f"sum by (reason) (rate(aegis_ratelimit_rejections_total{RATE}))",
                "rejected: {{reason}}",
            ),
            target(f"sum by (type) (rate(aegis_pii_masks_total{RATE}))", "masked: {{type}}"),
        ],
        12,
        28,
        unit="ops",
    ),
    # row 6: internals
    timeseries(
        "Gateway overhead p50 / p99",
        [
            target(
                f"histogram_quantile(0.5, sum by (le) (rate(aegis_overhead_seconds_bucket{RATE})))",
                "p50",
            ),
            target(
                "histogram_quantile(0.99, sum by (le) "
                f"(rate(aegis_overhead_seconds_bucket{RATE})))",
                "p99",
            ),
        ],
        0,
        36,
        unit="s",
        description="Gateway time not spent waiting on the upstream",
    ),
    timeseries(
        "Event loop lag per replica",
        [
            target("aegis_event_loop_lag_seconds", "{{instance}}"),
        ],
        12,
        36,
        unit="s",
        description="Near 0 = nothing is blocking the event loop",
    ),
    timeseries(
        "Usage worker",
        [
            target(f"rate(aegis_worker_events_written_total{RATE})", "written / s"),
            target("aegis_worker_pending_events", "pending"),
            target("aegis_worker_stream_lag", "not yet delivered"),
            target(f"sum(rate(aegis_worker_events_dlq_total{RATE}))", "DLQ / s"),
        ],
        0,
        44,
        unit="short",
    ),
    timeseries(
        "Redis errors / lost usage events",
        [
            target(f"sum by (component) (rate(aegis_redis_errors_total{RATE}))", "{{component}}"),
            target(f"rate(aegis_usage_emit_failures_total{RATE})", "usage events lost"),
        ],
        12,
        44,
        unit="ops",
    ),
]

dashboard = {
    "uid": "aegis-overview",
    "title": "AegisLLM gateway",
    "tags": ["aegis", "llm-gateway"],
    "timezone": "browser",
    "schemaVersion": 39,
    "version": 1,
    "refresh": "5s",
    "time": {"from": "now-15m", "to": "now"},
    "templating": {
        "list": [
            {
                "name": "ds",
                "label": "Data source",
                "type": "datasource",
                "query": "prometheus",
                "hide": 0,
            }
        ]
    },
    "panels": panels,
}

if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(dashboard, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(panels)} panels)")
