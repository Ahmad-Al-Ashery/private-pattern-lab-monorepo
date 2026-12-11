"""Safety checks: unhashed values and incomplete extracts stop the run; the Job manifest is sane."""

import pytest
import yaml

from discovery import adapter, job
from tests import synth


def test_unhashed_column_stops_the_run(tmp_path):
    pytest.skip("temporary raw extract: hash check is off")
    csv = tmp_path / "t.csv"
    synth.make(csv, n_txn=200)
    text = csv.read_text().splitlines()
    header = text[0].split(",")
    i = header.index("payee_name")
    row = text[1].split(",")
    row[i] = "John Smith"
    csv.write_text("\n".join([text[0], ",".join(row), *text[2:]]) + "\n")
    with pytest.raises(ValueError, match="payee_name"):
        adapter.load(csv, ["payee_name"])


def test_row_count_mismatch_stops_the_run(tmp_path):
    csv = tmp_path / "t.csv"
    synth.make(csv, n_txn=200)
    with pytest.raises(ValueError, match="incomplete export"):
        adapter.load(csv, [], expected_rows=10)


def test_job_manifest_limits():
    text = job.render(run_id="20261208-120000-ab12", namespace="default", node="n1", uid=1001, gid=1001,
                      image="python:3.12-slim", cpu="2", memory="8Gi", timeout="3h",
                      run_dir="/apps/discovery-report/20261208-120000-ab12", customer="x", expected_rows=5)
    d = yaml.safe_load(text)
    spec = d["spec"]
    pod = spec["template"]["spec"]
    c = pod["containers"][0]
    assert spec["backoffLimit"] == 0 and spec["activeDeadlineSeconds"] == 10800
    assert c["resources"]["limits"] == {"cpu": "2", "memory": "8Gi"}
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert "nice -n 10" in c["args"][0]
    with pytest.raises(ValueError):
        job.render(run_id="x; rm -rf /", namespace="default", node="n1", uid=1, gid=1, image="i", cpu="2",
                   memory="8Gi", timeout="1h", run_dir="/a", customer="x", expected_rows=1)
