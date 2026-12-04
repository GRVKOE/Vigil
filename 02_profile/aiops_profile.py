#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
环境画像：一份 profile.yaml 决定"这套系统盯哪个命名空间、哪些工作负载"。

设计原则：
  · **单一来源**：命名空间、工作负载、阈值、后端地址只在这里定义，
    工具 / 动作 / 判据 / 看板都从它读，不再各自写死；
  · **文件缺失也不崩**：没有 profile.yaml 时退回内置默认（就是现在这套 aiops-v2）；
  · **环境变量可覆盖**：AIOPS_NS 仍然生效（老脚本不用改）。

用法：
    import profile as P
    P.ns()                 # "aiops-v2"
    P.app("frontend")      # "ai-infer"
    P.role("frontend")     # "infer"
    P.apps()               # ("ai-infer", "ai-backend")
    P.role_sel("frontend") # 'role="infer"'
    P.threshold("p99_ms")  # 400.0
    P.backend("es")        # "http://192.168.2.136:9200"
"""
from __future__ import annotations

import os
import pathlib
import threading

ROOT = pathlib.Path(__file__).resolve().parent

try:                                  # 有 pyyaml 就用它（节点上是 5.4.1）
    import yaml
except Exception:                     # 没有就只认 JSON
    yaml = None

DEFAULTS = {
    "namespace": "aiops-v2",
    "workloads": {
        "frontend": {"app": "ai-infer", "role": "infer",
                     "service": "ai-infer-nodeport"},
        "backend": {"app": "ai-backend", "role": "backend",
                    "service": "ai-backend"},
    },
    "metrics": {
        "prefix": "aiops2_",          # v2 应用；v1 是 aiinfer_
        # 选择器风格："role" = 用 role="infer"；"pod" = 用 pod=~"ai-infer-.*"
        "selector": "role",
    },
    "thresholds": {"p99_ms": 400, "p50_ms": 100, "queue_depth": 20},
    "backends": {"prometheus": "http://192.168.2.128:30090",
                 "es": "http://192.168.2.136:9200",
                 "es_index": "k8s-logs-*"},
}

_LOCK = threading.Lock()
_CACHE: dict = {"data": None, "path": None}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def path() -> pathlib.Path:
    return pathlib.Path(os.environ.get("AIOPS2_PROFILE") or (ROOT / "profile.yaml"))


def load() -> dict:
    """读 profile（带缓存）。文件不存在就用默认值。"""
    with _LOCK:
        if _CACHE["data"] is not None:
            return _CACHE["data"]
        data = {k: (dict(v) if isinstance(v, dict) else v)
                for k, v in DEFAULTS.items()}
        # 深拷贝一层，避免修改默认值
        data["workloads"] = {k: dict(v) for k, v in DEFAULTS["workloads"].items()}
        data["thresholds"] = dict(DEFAULTS["thresholds"])
        data["backends"] = dict(DEFAULTS["backends"])

        f = path()
        if f.exists():
            try:
                text = f.read_text(encoding="utf-8")
                raw = (yaml.safe_load(text) if yaml else None)
                if raw is None and not yaml:
                    import json
                    raw = json.loads(text)
                if isinstance(raw, dict):
                    data = _merge(data, raw)
            except Exception as e:
                import sys
                print("[profile] 读取 %s 失败，用默认值：%s" % (f, e), file=sys.stderr)

        # 环境变量覆盖（老脚本继续可用）
        if os.environ.get("AIOPS_NS"):
            data["namespace"] = os.environ["AIOPS_NS"]
        backends = data.get("backends") or {}
        if os.environ.get("ES_URL"):
            backends["es"] = os.environ["ES_URL"]
        if os.environ.get("ES_INDEX"):
            backends["es_index"] = os.environ["ES_INDEX"]
        if os.environ.get("PROM_URL"):
            backends["prometheus"] = os.environ["PROM_URL"]
        data["backends"] = backends
        _CACHE["data"] = data
        _CACHE["path"] = str(f)
        return data


def reload() -> dict:
    with _LOCK:
        _CACHE["data"] = None
    return load()


def ns() -> str:
    return str(load().get("namespace") or DEFAULTS["namespace"])


def workloads() -> dict:
    return load().get("workloads") or DEFAULTS["workloads"]


def wl(key: str) -> dict:
    return dict(workloads().get(key) or {})


def app(key: str) -> str:
    """key = frontend / backend → 应用名"""
    d = wl(key)
    return d.get("app") or DEFAULTS["workloads"].get(key, {}).get("app", key)


def role(key: str) -> str:
    d = wl(key)
    return d.get("role") or DEFAULTS["workloads"].get(key, {}).get("role", key)


def service(key: str) -> str:
    d = wl(key)
    return d.get("service") or app(key)


def apps() -> tuple:
    """所有工作负载的应用名（原 actions.ROLES 的替代）"""
    return tuple(w.get("app") for w in workloads().values() if w.get("app"))


def roles() -> dict:
    """{app: role}，给判据/提示词用"""
    return {w.get("app"): w.get("role")
            for w in workloads().values() if w.get("app")}


def role_sel(key: str) -> str:
    """PromQL 里的 role 选择器，如 role="infer" """
    return 'role="%s"' % role(key)


def metric_prefix() -> str:
    """指标前缀：环境变量优先，其次 profile，最后默认 aiops2_"""
    env = os.environ.get("METRIC_PREFIX")
    if env:
        return env
    return (load().get("metrics") or {}).get("prefix") or "aiops2_"


def metric_sel(key: str) -> str:
    """工作负载在 PromQL 里的选择器片段。

    · 默认用 role="infer"（v2 应用埋了 role 标签）；
    · v1 应用没有 role 标签，只能在 profile 里写 metric_sel: 'pod=~"ai-infer-.*"'；
    · 也支持在 workload 里用 role_sel 覆盖。
    """
    d = wl(key)
    if d.get("metric_sel"):
        return str(d["metric_sel"])
    style = (load().get("metrics") or {}).get("selector") or "role"
    if style == "pod":
        return 'pod=~"%s-.*"' % app(key)
    return role_sel(key)


def threshold(name: str, default=None):
    v = (load().get("thresholds") or {}).get(name)
    return default if v is None else v


def backend(name: str) -> str:
    return (load().get("backends") or {}).get(name) or ""


def summary() -> dict:
    d = load()
    return {"path": _CACHE["path"] or str(path()),
            "metrics": load().get("metrics"),
            "namespace": ns(),
            "workloads": d.get("workloads"),
            "thresholds": d.get("thresholds"),
            "backends": d.get("backends")}


if __name__ == "__main__":
    import json
    print(json.dumps(summary(), ensure_ascii=False, indent=2))
