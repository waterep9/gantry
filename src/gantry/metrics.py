"""Prometheus 文本格式指标（自实现，不引第三方库）。

指标集合刻意保持小而准：工具调用是核心路径，所以只有
``steps_total`` / ``step_latency_ms`` / ``budget_settled_total`` 三条是
按工具打标签的；熔断状态用 gauge 暴露，便于直接写「熔断时长」告警。
分位数由直方图桶内线性插值估算 —— 单进程下够用，且比精确分位数便宜。
"""

from __future__ import annotations

import threading
from typing import Any

BUCKETS = [5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000]


def _labels_key(labels: dict[str, Any] | None) -> tuple[tuple[str, str], ...]:
    if not labels:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in labels.items()))


def _fmt_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{_escape(v)}"' for k, v in labels)
    return "{" + inner + "}"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple], float] = {}
        self._gauges: dict[tuple[str, tuple], float] = {}
        self._hist: dict[tuple[str, tuple], dict[str, Any]] = {}
        self._meta: dict[str, tuple[str, str]] = {}

    # ---------------- 写入 ----------------

    def inc(self, name: str, labels: dict[str, Any] | None = None, value: float = 1.0) -> None:
        key = (name, _labels_key(labels))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + value
            self._meta.setdefault(name, ("counter", "累计计数"))

    def gauge(self, name: str, value: float, labels: dict[str, Any] | None = None) -> None:
        key = (name, _labels_key(labels))
        with self._lock:
            self._gauges[key] = float(value)
            self._meta.setdefault(name, ("gauge", "当前值"))

    def observe(self, name: str, value: float, labels: dict[str, Any] | None = None) -> None:
        key = (name, _labels_key(labels))
        with self._lock:
            series = self._hist.get(key)
            if series is None:
                series = {"count": 0, "sum": 0.0, "buckets": {b: 0 for b in BUCKETS}}
                self._hist[key] = series
            series["count"] += 1
            series["sum"] += float(value)
            for bound in BUCKETS:
                if value <= bound:
                    series["buckets"][bound] += 1
            self._meta.setdefault(name, ("histogram", "分布（毫秒）"))

    # ---------------- 输出 ----------------

    def render(self) -> str:
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            hist = {k: {"count": v["count"], "sum": v["sum"],
                        "buckets": dict(v["buckets"])} for k, v in self._hist.items()}
            meta = dict(self._meta)

        lines: list[str] = []
        by_name: dict[str, list[tuple[str, tuple]]] = {}
        for name, key in counters:
            by_name.setdefault(name, []).append(("counter", key))
        for name, key in gauges:
            by_name.setdefault(name, []).append(("gauge", key))
        for name, key in hist:
            by_name.setdefault(name, []).append(("histogram", key))

        for name in sorted(by_name):
            kind, help_text = meta.get(name, ("counter", ""))
            exported = name if name.endswith(("_total", "_ms", "_seconds")) else name
            lines.append(f"# HELP {exported} {help_text}")
            lines.append(f"# TYPE {exported} {kind}")
            for entry_kind, labels in sorted(by_name[name], key=lambda x: x[1]):
                label_text = _fmt_labels(labels)
                if entry_kind == "counter":
                    lines.append(f"{exported}{label_text} {counters[(name, labels)]:g}")
                elif entry_kind == "gauge":
                    lines.append(f"{exported}{label_text} {gauges[(name, labels)]:g}")
                else:
                    series = hist[(name, labels)]
                    cumulative = 0
                    for bound in BUCKETS:
                        cumulative = series["buckets"][bound]
                        lines.append(f'{exported}_bucket{_with_le(label_text, bound)} {cumulative}')
                    lines.append(f'{exported}_bucket{_with_le(label_text, "+Inf")} {series["count"]}')
                    lines.append(f'{exported}_sum{label_text} {series["sum"]:g}')
                    lines.append(f'{exported}_count{label_text} {series["count"]}')
            lines.append("")
        return "\n".join(lines)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = [{"name": n, "labels": dict(k), "value": v}
                        for (n, k), v in self._counters.items()]
            gauges = [{"name": n, "labels": dict(k), "value": v}
                      for (n, k), v in self._gauges.items()]
            hist = [{"name": n, "labels": dict(k), **self._summary(v)}
                    for (n, k), v in self._hist.items()]
        counters.sort(key=lambda x: (x["name"], str(x["labels"])))
        hist.sort(key=lambda x: (x["name"], str(x["labels"])))
        return {"counters": counters, "gauges": gauges, "histograms": hist}

    @staticmethod
    def _summary(series: dict[str, Any]) -> dict[str, Any]:
        count = series["count"]
        return {
            "count": count,
            "sum": round(series["sum"], 3),
            "avg": round(series["sum"] / count, 3) if count else 0.0,
            "p50": _quantile(series, 0.50),
            "p95": _quantile(series, 0.95),
        }


def _quantile(series: dict[str, Any], q: float) -> float:
    count = series["count"]
    if not count:
        return 0.0
    rank = q * count
    prev_bound = 0
    prev_cumulative = 0
    for bound in BUCKETS:
        cumulative = series["buckets"][bound]
        if cumulative >= rank:
            span = cumulative - prev_cumulative
            if span <= 0:
                return float(bound)
            ratio = (rank - prev_cumulative) / span
            return round(prev_bound + (bound - prev_bound) * ratio, 3)
        prev_bound, prev_cumulative = bound, cumulative
    return float(BUCKETS[-1])


def _with_le(label_text: str, bound: Any) -> str:
    if label_text:
        return label_text[:-1] + f',le="{bound}"}}'
    return f'{{le="{bound}"}}'
