#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
卡顿哨兵：专门抓"偶发几秒卡住"的现场

背景：这台 2 核机器上偶发过几次「整进程卡住数秒」——
   · /infer 探针偶发 1.3s / 3.4s / 5s / 14.6s
   · 连 /healthz 都超时，kubelet 事件里留了 context deadline exceeded
   · 但 CPU steal=0、IO wait≈0、DNS 实测 0.9ms、网络计数器干净

也就是说：**低频、无法复现、抓不到现场**。

所以就装这个哨兵：每 10 秒打一次本地健康检查，一旦超过阈值，
立刻把当时的现场（负载、CPU 各态、内存、CoreDNS 位置与重启数、Pod 重启数）落盘。
下次抖动就有证据了，不用事后猜。

用法：
    python3 sentinel.py                 # 常驻（默认 10 秒一次）
    python3 sentinel.py --interval 5 --threshold 1000
    python3 sentinel.py --once          # 只测一次
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("AIOPS2_TRIGGER_STATE") or (HERE / "state"))
STALL_FILE = STATE_DIR / "stalls.jsonl"
TARGET = os.environ.get("AIOPS2_SENTINEL_TARGET",
                        "http://192.168.2.128:30089/healthz")
THRESHOLD_MS = int(os.environ.get("AIOPS2_SENTINEL_THRESHOLD", "1000"))


def _now():
    return datetime.now()


def fetch(ms_timeout=15):
    t0 = time.time()
    try:
        with urllib.request.urlopen(TARGET, timeout=ms_timeout) as r:
            r.read()
        return r.status, (time.time() - t0) * 1000
    except Exception as e:
        return 0, (time.time() - t0) * 1000


def _sh(args, timeout=8):
    cmd = list(args)
    kcfg = (os.environ.get("AIOPS2_KUBECONFIG") or "").strip()
    if kcfg and cmd and cmd[0] == "kubectl":
        cmd = ["kubectl", "--kubeconfig", kcfg] + cmd[1:]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (p.stdout or "").strip()
    except Exception:
        return ""


def context():
    """抖动瞬间的现场"""
    ctx = {"ts": _now().isoformat(timespec="seconds")}
    try:
        ctx["loadavg"] = open("/proc/loadavg").read().split()[:3]
    except OSError:
        pass
    vm = _sh(["vmstat", "1", "2"]).splitlines()
    if len(vm) >= 4:
        cols = vm[1].split()
        vals = vm[-1].split()
        ctx["vmstat"] = dict(zip(cols, vals))
    mem = _sh(["free", "-m"]).splitlines()
    if len(mem) > 1:
        ctx["mem_mb"] = mem[1].split()[1:4]
    ctx["coredns"] = _sh(["kubectl", "-n", "kube-system", "get", "pods",
                          "-l", "k8s-app=kube-dns", "--no-headers"])
    ctx["v2_pods"] = _sh(["kubectl", "-n", "aiops-v2", "get", "pods",
                          "--no-headers"])
    return ctx


def record(stall):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with STALL_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(stall, ensure_ascii=False) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int,
                    default=int(os.environ.get("AIOPS2_SENTINEL_INTERVAL", "10")))
    ap.add_argument("--threshold", type=int, default=THRESHOLD_MS)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    print("[%s] 哨兵启动：每 %ds 打一次 %s，超过 %dms 就记现场"
          % (_now().strftime("%H:%M:%S"), args.interval, TARGET, args.threshold),
          flush=True)

    n = slow = 0
    worst = 0.0
    while True:
        n += 1
        code, ms = fetch()
        worst = max(worst, ms)
        tag = ""
        if ms > args.threshold:
            slow += 1
            tag = "  ⚠ 超过阈值，记录现场"
            rec = {"kind": "stall", "http": code, "ms": round(ms, 1)}
            rec.update(context())
            record(rec)
        print("[%s] #%d http=%s %.0fms%s  (累计慢 %d/%d, 最慢 %.0fms)"
              % (_now().strftime("%H:%M:%S"), n, code, ms, tag, slow, n, worst),
              flush=True)
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
