from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("http_status,expected_exit", [("200", 0), ("503", 1)])
def test_smoke_runner_health_path_and_failure_exit(tmp_path: Path, http_status: str, expected_exit: int) -> None:
    root = Path(__file__).resolve().parents[1]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text("""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ['CURL_CALLS'], 'a') as f:
    f.write(json.dumps(args) + '\\n')
if 'DELETE' in args:
    print('{}')
elif 'POST' in args:
    print(json.dumps({'session_id': 'test', 'status': 'initializing', 'preview_url': 'http://test.localtest.me'}))
    print('201')
elif any('/api/sessions/test' in arg for arg in args):
    print(json.dumps({'status': 'running', 'instances': [{'preview_url': 'http://test.localtest.me'}]}))
else:
    print(os.environ['PREVIEW_STATUS'])
""")
    curl.chmod(0o755)
    corpus = tmp_path / "corpus.yml"
    corpus.write_text("""entries:
  - repo: example/api
    branch: main
    tier: A
    stack: python
    expected_port: null
    expected_health_path: /openapi.json
    timeout_seconds: 10
""")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "CORPUS_FILE": str(corpus), "CORPUS_PY": sys.executable, "COMPAT_RESULTS_DIR": str(tmp_path),
           "BRANCHBOX_ADMIN_KEY": "test-key", "RUN_LABEL": "test",
           "CURL_CALLS": str(tmp_path / "calls"), "PREVIEW_STATUS": http_status}
    result = subprocess.run(["bash", str(root / "scripts/run-compat-corpus.sh")],
                            env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == expected_exit, result.stdout + result.stderr
    report = json.loads((tmp_path / "compat-test.json").read_text())
    assert report["total"] == 1
    assert report["entries"][0]["expected_port"] is None
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    assert any("http://127.0.0.1/openapi.json" in call for call in calls)
    assert any("DELETE" in call for call in calls)
