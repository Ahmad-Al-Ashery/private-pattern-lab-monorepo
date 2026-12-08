"""Render remote/job.yaml.tpl for one run (values are validated and JSON-quoted)."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from string import Template

TEMPLATE = Path(__file__).resolve().parents[1] / "remote" / "job.yaml.tpl"
_NAME = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def seconds(text: str) -> int:
    m = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", str(text))
    if not m:
        raise ValueError(f"bad duration {text!r} (use e.g. 3h, 90m, 3600)")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def render(*, run_id: str, namespace: str, node: str, uid: int, gid: int, image: str, cpu: str,
           memory: str, timeout: str, run_dir: str, customer: str, expected_rows: int,
           priority_class: str = "") -> str:
    job_name = f"discovery-{run_id}".lower()
    for label, v in (("job name", job_name), ("namespace", namespace), ("run id", run_id.lower())):
        if not _NAME.match(v) or len(v) > 63:
            raise ValueError(f"bad {label}: {v!r}")
    if priority_class and not _NAME.match(priority_class):
        raise ValueError(f"bad priority class {priority_class!r}")
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?|[0-9]+m", cpu):
        raise ValueError(f"bad JOB_CPU {cpu!r}")
    if not re.fullmatch(r"[0-9]+(Ki|Mi|Gi|Ti|K|M|G|T)?", memory):
        raise ValueError(f"bad JOB_MEMORY {memory!r}")
    cpu_int = max(1, math.floor(float(cpu[:-1]) / 1000 if cpu.endswith("m") else float(cpu)))
    priority = f"      priorityClassName: {json.dumps(priority_class)}\n" if priority_class else ""
    j = json.dumps
    return Template(TEMPLATE.read_text()).substitute(
        job_name=j(job_name),
        namespace=j(namespace),
        run_label=j(run_id.lower()),
        deadline=seconds(timeout),
        node=j(node),
        priority=priority,
        uid=int(uid),
        gid=int(gid),
        image=j(image),
        customer=j(customer),
        expected_rows=j(str(int(expected_rows))),
        cpu_int=j(str(cpu_int)),
        cpu=j(cpu),
        memory=j(memory),
        run_dir=j(run_dir),
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="discovery.job")
    for a in ("run-id", "namespace", "node", "image", "cpu", "memory", "timeout", "run-dir", "customer"):
        p.add_argument(f"--{a}", required=True)
    p.add_argument("--uid", type=int, required=True)
    p.add_argument("--gid", type=int, required=True)
    p.add_argument("--expected-rows", type=int, required=True)
    p.add_argument("--priority-class", default="")
    a = p.parse_args(argv)
    sys.stdout.write(render(
        run_id=a.run_id, namespace=a.namespace, node=a.node, uid=a.uid, gid=a.gid, image=a.image,
        cpu=a.cpu, memory=a.memory, timeout=a.timeout, run_dir=a.run_dir, customer=a.customer,
        expected_rows=a.expected_rows, priority_class=a.priority_class,
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
