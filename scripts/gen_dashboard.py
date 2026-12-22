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
    decimals: int | None = None,
) -> dict[str, Any]:
    defaults: dict[str, Any] = {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 8}}
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "id": _id(),
        "type": "timeseries",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": targets,
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom"},
            "tooltip": {"mode": "multi"},
        },
    }


def stat(
    title: str,
    expr: str,
    x: int,
    y: int,
    unit: str = "short",
    w: int = 4,
    decimals: int = 1,
    description: str = "",
) -> dict[str, Any]:
    return {
        "id": _id(),
        "type": "stat",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": 4},
        "targets": [target(expr)],
        "fieldConfig": {
            "defaults": {"unit": unit, "decimals": decimals, "noValue": "No traffic"},
            "overrides": [],
        },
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


# The time each point looks back over: the "Look back" menu on the dashboard. Four
# minutes holds enough samples even when Grafana Cloud scrapes once a minute.
WINDOW = "$window"
RATE = f"[{WINDOW}]"


def grown(metric: str) -> str:
    """How much a counter grew in the window, counting its first sample too.

    A labelled counter does not exist until its first event, so Prometheus first sees
    it at 5, not 0, and rate()/increase() report no growth. On a quiet gateway that
    hides most of the traffic. A series that was not there one window ago is new, so
    its whole value is growth; older series use increase(), which handles restarts.
    (Side effect: a gateway that was already busy shows one spike when scraping starts.)
    """
    return f"(({metric} unless {metric} offset {WINDOW}) or increase({metric}{RATE}))"


def quantile(q: float, metric: str, by: str = "le") -> str:
    # ">= 0" drops the NaN of an empty window, so tiles keep the last real value
    return f"histogram_quantile({q}, sum by ({by}) ({grown(metric)})) >= 0"


def share(part: str, whole: str) -> str:
    """part / whole over the window. No part yet means 0 %, no traffic means no value."""
    all_of_it = f"sum({grown(whole)})"
    return f"(sum({grown(part)}) or 0 * {all_of_it}) / ({all_of_it} > 0)"


def total(metric: str) -> str:
    """Count since the gateway started. Shows 0 before the first event, but only while
    the gateway is being scraped (the gauge always exists), never when it is down."""
    return f"sum({metric}) or 0 * sum(aegis_inflight_streams)"


PER_WINDOW = "Each point counts the events in the look-back window before it."
SINCE_START = "Counted since the gateway last started."
totals = [
    stat("Requests", total("aegis_request_seconds_count"), 0, 0, decimals=0),
    stat(
        "From the cache",
        total('aegis_request_seconds_count{cache=~"HIT.*"}'),
        4,
        0,
        decimals=0,
    ),
    stat(
        "Over a limit",
        total("aegis_ratelimit_rejections_total"),
        8,
        0,
        decimals=0,
    ),
    stat("Failed", total('aegis_request_seconds_count{status=~"5.."}'), 12, 0, decimals=0),
    stat("Backup tried", total("aegis_failovers_total"), 16, 0, decimals=0),
    stat("Data masked", total("aegis_pii_masks_total"), 20, 0, decimals=0),
]
for p in totals:
    p["description"] = SINCE_START

panels = [
    # row 1: current numbers
    stat(
        "Requests / s",
        f"sum(rate(aegis_request_seconds_count{RATE}))",
        0,
        0,
        "reqps",
        decimals=2,
    ),
    stat(
        "Success rate",
        share('aegis_request_seconds_count{status=~"2.."}', "aegis_request_seconds_count"),
        4,
        0,
        "percentunit",
        decimals=2,
    ),
    stat(
        "Cache hit rate",
        share(
            'aegis_cache_results_total{result=~"HIT.*"}',
            'aegis_cache_results_total{result!="BYPASS"}',
        ),
        8,
        0,
        "percentunit",
    ),
    stat(
        "p99 overhead",
        quantile(0.99, "aegis_overhead_seconds_bucket"),
        12,
        0,
        "s",
        decimals=1,
    ),
    stat("Event loop lag (max)", "max(aegis_event_loop_lag_seconds)", 16, 0, "s", decimals=1),
    stat("Inflight streams", "sum(aegis_inflight_streams)", 20, 0, "short", decimals=0),
    # row 2: latency
    timeseries(
        "Request latency p50 / p95 / p99",
        [
            target(quantile(q, "aegis_request_seconds_bucket"), f"p{int(q * 100)}")
            for q in (0.5, 0.95, 0.99)
        ],
        0,
        4,
        unit="s",
    ),
    timeseries(
        "Time to first token p95 by provider",
        [
            target(quantile(0.95, "aegis_ttft_seconds_bucket", "le, provider"), "{{provider}}"),
        ],
        12,
        4,
        unit="s",
    ),
    # row 3: traffic
    timeseries(
        "Requests by status",
        [
            target(f"sum by (status) ({grown('aegis_request_seconds_count')})", "{{status}}"),
        ],
        0,
        12,
        decimals=0,
        description=PER_WINDOW,
    ),
    timeseries(
        "Requests by provider",
        [
            target(f"sum by (provider) ({grown('aegis_request_seconds_count')})", "{{provider}}"),
        ],
        12,
        12,
        decimals=0,
        description=PER_WINDOW,
    ),
    # row 4: resilience
    breaker_panel(0, 20),
    timeseries(
        "Upstream failures and failovers",
        [
            target(
                f"sum by (provider, kind) ({grown('aegis_upstream_failures_total')})",
                "{{provider}} {{kind}}",
            ),
            target(f"sum by (to) ({grown('aegis_failovers_total')})", "failover to {{to}}"),
        ],
        12,
        20,
        decimals=0,
        description=PER_WINDOW,
    ),
    # row 5: cache + limits
    timeseries(
        "Cache results",
        [
            target(f"sum by (result) ({grown('aegis_cache_results_total')})", "{{result}}"),
            target(
                f"sum by (reason) ({grown('aegis_embed_skips_total')})",
                "embed skipped: {{reason}}",
            ),
            target(
                f"sum by (reason) ({grown('aegis_cache_recheck_rejections_total')})",
                "re-check rejected: {{reason}}",
            ),
        ],
        0,
        28,
        decimals=0,
        description=PER_WINDOW,
    ),
    timeseries(
        "Rate-limit rejections and PII masks",
        [
            target(
                f"sum by (reason) ({grown('aegis_ratelimit_rejections_total')})",
                "rejected: {{reason}}",
            ),
            target(f"sum by (type) ({grown('aegis_pii_masks_total')})", "masked: {{type}}"),
        ],
        12,
        28,
        decimals=0,
        description=PER_WINDOW,
    ),
    # row 6: internals
    timeseries(
        "Gateway overhead p50 / p99",
        [
            target(quantile(0.5, "aegis_overhead_seconds_bucket"), "p50"),
            target(quantile(0.99, "aegis_overhead_seconds_bucket"), "p99"),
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
        "Redis errors and lost usage events",
        [
            target(f"sum by (component) ({grown('aegis_redis_errors_total')})", "{{component}}"),
            target(f"sum({grown('aegis_usage_emit_failures_total')})", "usage events lost"),
        ],
        12,
        44,
        decimals=0,
        description=PER_WINDOW,
    ),
]

for p in panels:
    p["gridPos"]["y"] += 4  # below the totals row
panels = totals + panels

dashboard = {
    "uid": "aegis-overview",
    "title": "AegisLLM gateway",
    "tags": ["aegis", "llm-gateway"],
    "timezone": "browser",
    "schemaVersion": 39,
    "version": 1,
    "refresh": "30s",
    "time": {"from": "now-1h", "to": "now"},
    "templating": {
        "list": [
            {
                "name": "ds",
                "label": "Data source",
                "type": "datasource",
                "query": "prometheus",
                "hide": 0,
            },
            {
                "name": "window",
                "label": "Look back",
                "type": "custom",
                "query": "1m,4m,15m,1h",
                "current": {"text": "4m", "value": "4m", "selected": True},
                "options": [
                    {"text": w, "value": w, "selected": w == "4m"}
                    for w in ("1m", "4m", "15m", "1h")
                ],
                "hide": 0,
            },
        ]
    },
    "panels": panels,
}

if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(dashboard, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(panels)} panels)")
