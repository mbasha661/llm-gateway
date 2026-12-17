#!/usr/bin/env python3
"""Static checks for the provisioned Grafana dashboard.

    python3 scripts/check_dashboard.py

What it proves: the dashboard JSON parses, its panels are structurally sound,
and every PromQL expression in it uses only the metric names and labels that
gateway/metrics.py actually declares. That last check is the one that matters:
a dashboard over invented metric names renders empty panels and nobody notices.

It also checks that the scrape config, the Grafana provisioning files and the
compose file parse, and that the compose mounts point at files in this repo.
PyYAML is needed for the YAML part; without it that section reports SKIP.

What it does not prove: that Grafana renders the dashboard. Nothing here runs
Grafana. See deploy/README.md for what was and was not verified.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DASHBOARD = os.path.join(ROOT, "deploy/grafana/dashboards/llm-gateway.json")
METRICS_SRC = os.path.join(ROOT, "gateway/metrics.py")
COMPOSE = os.path.join(ROOT, "deploy/docker-compose.yml")
YAML_FILES = [
    "deploy/prometheus.yml",
    "deploy/grafana/provisioning/datasources/prometheus.yml",
    "deploy/grafana/provisioning/dashboards/llm-gateway.yml",
    "deploy/docker-compose.yml",
]

# PromQL functions, aggregators and keywords: never metric names.
PROMQL_WORDS = {
    "sum", "min", "max", "avg", "count", "group", "stddev", "stdvar", "topk",
    "bottomk", "quantile", "count_values", "rate", "irate", "increase", "delta",
    "idelta", "deriv", "predict_linear", "histogram_quantile", "clamp_min",
    "clamp_max", "clamp", "abs", "ceil", "floor", "round", "exp", "ln", "log2",
    "log10", "sqrt", "scalar", "vector", "time", "timestamp", "absent",
    "absent_over_time", "avg_over_time", "sum_over_time", "min_over_time",
    "max_over_time", "count_over_time", "last_over_time", "changes", "resets",
    "label_replace", "label_join", "sort", "sort_desc", "sort_by_label",
    "by", "without", "on", "ignoring", "group_left", "group_right", "offset",
    "bool", "and", "or", "unless", "le", "inf", "nan",
}

# Metrics Prometheus adds itself; their labels are Prometheus's, not the gateway's.
FOREIGN_METRICS = {"up": {"job", "instance"}}

ALLOWED_PANEL_TYPES = {"stat", "timeseries", "table", "row", "text", "gauge", "bargauge", "heatmap"}

IDENT = re.compile(r"(?<![A-Za-z0-9_.:])([A-Za-z_:][A-Za-z0-9_:]*)")
MATCHER = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(=~|!~|!=|=)")
LEGEND = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

problems: list[str] = []


def fail(msg: str) -> None:
    problems.append(msg)


def load_declared_metrics(path: str) -> dict[str, set[str]]:
    """Metric name -> declared label names, read out of gateway/metrics.py."""
    tree = ast.parse(open(path, encoding="utf-8").read())
    declared: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = getattr(func, "id", getattr(func, "attr", ""))
        if name not in {"Counter", "Gauge", "Histogram", "Summary"}:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        labels: set[str] = set()
        for kw in node.keywords:
            if kw.arg == "labels" and isinstance(kw.value, (ast.List, ast.Tuple)):
                for elt in kw.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        labels.add(elt.value)
        declared[first.value] = labels
    return declared


def strip_non_metric_text(expr: str) -> tuple[str, set[str]]:
    """Blank out label values, range selectors and by()/without() groups.

    Returns the expr with those parts removed and the set of label names that
    appeared in by()/without() groups.
    """
    group_labels: set[str] = set()
    for m in re.finditer(r"\b(?:by|without)\s*\(([^)]*)\)", expr):
        for part in m.group(1).split(","):
            part = part.strip()
            if part:
                group_labels.add(part)
    cleaned = re.sub(r"\b(?:by|without)\s*\([^)]*\)", " ", expr)
    cleaned = re.sub(r'"(?:[^"\\]|\\.)*"', '""', cleaned)   # label values
    cleaned = re.sub(r"\{[^}]*\}", " ", cleaned)             # label matchers
    cleaned = re.sub(r"\[[^\]]*\]", " ", cleaned)           # range selectors
    return cleaned, group_labels


def metrics_in(expr: str, declared: dict[str, set[str]], where: str) -> set[str]:
    cleaned, group_labels = strip_non_metric_text(expr)
    used: set[str] = set()
    for m in IDENT.finditer(cleaned):
        token = m.group(1)
        if token in PROMQL_WORDS or token in group_labels:
            continue
        if token in declared:
            used.add(token)
            continue
        base = re.sub(r"_(bucket|sum|count|created)$", "", token)
        if base in declared:
            used.add(base)
            continue
        if token in FOREIGN_METRICS:
            continue
        fail(f"{where}: expression names metric '{token}', which gateway/metrics.py does not declare\n"
             f"    expr: {expr}")

    # label matchers, checked against the metric they select on
    for m in re.finditer(r"([A-Za-z_:][A-Za-z0-9_:]*)\s*\{([^}]*)\}", expr):
        metric, body = m.group(1), m.group(2)
        base = re.sub(r"_(bucket|sum|count|created)$", "", metric)
        allowed = declared.get(base) or FOREIGN_METRICS.get(metric)
        if allowed is None:
            continue  # unknown metric already reported above
        for key in MATCHER.findall(body):
            if key[0] not in allowed:
                fail(f"{where}: label '{key[0]}' is not a label of '{metric}' "
                     f"(declared: {sorted(allowed) or 'none'})\n    expr: {expr}")

    # legend placeholders must name a label that exists somewhere in the expression
    available: set[str] = set(group_labels)
    for name in used:
        available |= declared.get(name, set())
    for label in LEGEND.findall(expr):
        if label not in available:
            fail(f"{where}: legend placeholder {{{{{label}}}}} names a label no metric in the "
                 f"expression has (available: {sorted(available)})\n    expr: {expr}")
    return used


def check_dashboard(declared: dict[str, set[str]]) -> set[str]:
    try:
        dash = json.load(open(DASHBOARD, encoding="utf-8"))
    except json.JSONDecodeError as exc:
        fail(f"dashboard JSON does not parse: {exc}")
        return set()

    for key in ("title", "uid", "panels", "schemaVersion", "templating"):
        if key not in dash:
            fail(f"dashboard is missing top-level key '{key}'")
    if dash.get("uid") != "llm-gateway":
        fail(f"dashboard uid is {dash.get('uid')!r}; the compose file and README expect 'llm-gateway'")

    variables = {v.get("name") for v in dash.get("templating", {}).get("list", [])}
    if "datasource" not in variables:
        fail("dashboard has no 'datasource' template variable")

    used_metrics: set[str] = set()
    ids: dict[int, str] = {}
    boxes: list[tuple[str, int, int, int, int]] = []

    for panel in dash.get("panels", []):
        pid = panel.get("id")
        title = panel.get("title", "<untitled>")
        where = f"panel {pid} ({title})"
        if not isinstance(pid, int):
            fail(f"{where}: panel id must be an integer")
            continue
        if pid in ids:
            fail(f"{where}: duplicate panel id {pid}")
        ids[pid] = title
        ptype = panel.get("type")
        if ptype not in ALLOWED_PANEL_TYPES:
            fail(f"{where}: unexpected panel type {ptype!r}")
        gp = panel.get("gridPos") or {}
        x, y, w, h = gp.get("x"), gp.get("y"), gp.get("w"), gp.get("h")
        if None in (x, y, w, h):
            fail(f"{where}: gridPos is incomplete")
        else:
            if x < 0 or y < 0 or w <= 0 or h <= 0:
                fail(f"{where}: gridPos has a negative or zero value: {gp}")
            if x + w > 24:
                fail(f"{where}: gridPos runs past the 24-column grid: {gp}")
            if ptype != "row":
                boxes.append((title, x, y, w, h))
        ds = (panel.get("datasource") or {}).get("uid")
        if ptype != "row" and ds not in ("${datasource}", "prometheus"):
            fail(f"{where}: datasource uid is {ds!r}, expected '${{datasource}}'")

        if ptype == "row":
            continue
        targets = panel.get("targets") or []
        if not targets:
            fail(f"{where}: no targets")
        refs = set()
        for t in targets:
            ref = t.get("refId")
            if not ref:
                fail(f"{where}: target without a refId")
            elif ref in refs:
                fail(f"{where}: duplicate refId {ref!r}")
            refs.add(ref)
            expr = (t.get("expr") or "").strip()
            if not expr:
                fail(f"{where}: empty expression in target {ref!r}")
                continue
            used_metrics |= metrics_in(expr, declared, where)

    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            _, ax, ay, aw, ah = a
            _, bx, by, bw, bh = b
            if ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah:
                fail(f"panels overlap: {a[0]!r} at {a[1:]} and {b[0]!r} at {b[1:]}")
    return used_metrics


def check_yaml() -> None:
    try:
        import yaml
    except ImportError:
        print("SKIP  YAML parse (PyYAML not installed: pip install pyyaml)")
        return

    loaded = {}
    for rel in YAML_FILES:
        path = os.path.join(ROOT, rel)
        try:
            loaded[rel] = yaml.safe_load(open(path, encoding="utf-8"))
            print(f"PASS  {rel} parses")
        except yaml.YAMLError as exc:
            fail(f"{rel} does not parse: {exc}")

    compose = loaded.get("deploy/docker-compose.yml") or {}
    services = compose.get("services") or {}
    for name in ("prometheus", "grafana"):
        if name not in services:
            fail(f"compose has no '{name}' service")
    if "prometheus" in services and "grafana" in services:
        mounts = {}
        for svc, conf in services.items():
            for vol in conf.get("volumes") or []:
                if isinstance(vol, str) and ":" in vol and vol.startswith("."):
                    src, target = vol.split(":")[:2]
                    src_path = os.path.normpath(os.path.join(ROOT, "deploy", src))
                    mounts.setdefault(svc, {})[target] = src_path
                    if not os.path.exists(src_path):
                        fail(f"compose mounts {src} for {svc}, which does not exist")
        prom_conf = services["prometheus"].get("command") or []
        if not any("config.file=/etc/prometheus/prometheus.yml" in str(c) for c in prom_conf):
            fail("prometheus service does not point at /etc/prometheus/prometheus.yml")
        if "/etc/prometheus/prometheus.yml" not in mounts.get("prometheus", {}):
            fail("prometheus service does not mount its config at /etc/prometheus/prometheus.yml")
        if "/var/lib/grafana/dashboards" not in mounts.get("grafana", {}):
            fail("grafana service does not mount a dashboards folder at /var/lib/grafana/dashboards")
        provider = (loaded.get("deploy/grafana/provisioning/dashboards/llm-gateway.yml") or {})
        paths = [p.get("options", {}).get("path")
                 for p in provider.get("providers", []) if isinstance(p, dict)]
        if "/var/lib/grafana/dashboards" not in paths:
            fail(f"dashboard provider path {paths} does not match the compose mount")
        datasources = (loaded.get("deploy/grafana/provisioning/datasources/prometheus.yml") or {})
        urls = [d.get("url") for d in datasources.get("datasources", []) if isinstance(d, dict)]
        if not any(u and u.startswith("http://prometheus:") for u in urls):
            fail(f"Prometheus data source url {urls} does not point at the compose 'prometheus' service")
        scrape = (loaded.get("deploy/prometheus.yml") or {}).get("scrape_configs") or []
        jobs = [j.get("job_name") for j in scrape if isinstance(j, dict)]
        if "llm-gateway" not in jobs:
            fail(f"prometheus.yml has no 'llm-gateway' job (jobs: {jobs}); the dashboard's up{{job=...}} panel needs it")


def main() -> int:
    if not os.path.exists(METRICS_SRC):
        print(f"FAIL  cannot find {METRICS_SRC}", file=sys.stderr)
        return 2
    declared = load_declared_metrics(METRICS_SRC)
    if not declared:
        print("FAIL  no metrics found in gateway/metrics.py", file=sys.stderr)
        return 2

    used = check_dashboard(declared)
    if not problems:
        print(f"PASS  {os.path.relpath(DASHBOARD, ROOT)} parses and its panels are well formed")
        print(f"PASS  every expression uses declared metrics and labels "
              f"({len(used)} of {len(declared)} gateway metrics referenced)")
        missing = sorted(set(declared) - used)
        if missing:
            print(f"NOTE  metrics declared but not on the dashboard: {', '.join(missing)}")
    check_yaml()

    if problems:
        print()
        for p in problems:
            print(f"FAIL  {p}")
        print(f"\n{len(problems)} problem(s)")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
