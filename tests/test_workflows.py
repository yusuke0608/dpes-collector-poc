"""監視ワークフロー（uptime.yml / keepalive.yml）の検査。

実行: python3 -m pytest -q tests/   （PyYAML・jq・bash が必要。ネットワークには出ない）

- 静的検査: 公開リポジトリとしての安全条件（権限・きっかけ・Secret の扱い・目印ファイルの場所）。
- 動作検査: keepalive.yml の run スクリプトをそのまま取り出し、偽の gh コマンドで実行して分岐を確かめる。
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"
KEEPALIVE = WF_DIR / "keepalive.yml"
UPTIME = WF_DIR / "uptime.yml"
MARKER_FILE = ROOT / ".github" / "keepalive.txt"
REPO = "owner/repo"
MARKER = ".github/keepalive.txt"

# 偽の gh: 呼び出しを記録し、"METHOD path" ごとに用意した応答を順番に返す（最後の応答は繰り返す）。
STUB_GH = r'''
import json, os, sys
args = sys.argv[1:]
log = os.environ["STUB_LOG"]
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\n")
with open(os.environ["STUB_CFG"], encoding="utf-8") as f:
    routes = json.load(f)
if not args or args[0] != "api":
    sys.stderr.write("stub: unexpected call %r\n" % (args,))
    sys.exit(99)
rest = args[1:]
method = "GET"
if rest[:2] == ["-X", "PUT"]:
    method, rest = "PUT", rest[2:]
key = method + " " + rest[0]
seq = routes.get(key)
if seq is None:
    sys.stderr.write("stub: no route for %s\n" % key)
    sys.exit(99)
counts_path = log + ".counts"
counts = {}
if os.path.exists(counts_path):
    with open(counts_path, encoding="utf-8") as f:
        counts = json.load(f)
i = counts.get(key, 0)
counts[key] = i + 1
with open(counts_path, "w", encoding="utf-8") as f:
    json.dump(counts, f)
resp = seq[min(i, len(seq) - 1)]
sys.stdout.write(resp.get("stdout", ""))
sys.stderr.write(resp.get("stderr", ""))
sys.exit(resp.get("code", 0))
'''


def load(path: Path) -> dict:
    """ワークフロー YAML を読む。"""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def triggers(wf: dict) -> dict:
    """`on:` を返す（PyYAML は YAML 1.1 のため `on` キーを True として読む）。"""
    return wf.get("on", wf.get(True))


def ok(stdout: str = "") -> dict:
    return {"stdout": stdout, "code": 0}


def http_error(status: int, message: str) -> dict:
    """gh api が HTTP エラーの時の振る舞い（本文は標準出力、要約は標準エラー、終了コード1）。"""
    return {
        "stdout": json.dumps({"message": message, "status": str(status)}),
        "stderr": f"gh: {message} (HTTP {status})\n",
        "code": 1,
    }


def iso_days_ago(days: float, plus_seconds: int = 0) -> str:
    t = datetime.now(timezone.utc) - timedelta(days=days) + timedelta(seconds=plus_seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def run_job_step(tmp_path: Path, job: str, routes: dict) -> tuple[subprocess.CompletedProcess, list]:
    """keepalive.yml の指定ジョブの run を、GitHub と同じ bash オプションで偽 gh を使って実行する。"""
    step = load(KEEPALIVE)["jobs"][job]["steps"][0]
    assert step.get("shell") == "bash"
    script = tmp_path / "step.sh"
    script.write_text(step["run"], encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text("#!" + sys.executable + "\n" + STUB_GH, encoding="utf-8")
    gh.chmod(0o755)
    cfg = tmp_path / "routes.json"
    cfg.write_text(json.dumps(routes), encoding="utf-8")
    log = tmp_path / "calls.jsonl"

    env = {k: str(v) for k, v in step["env"].items() if "${{" not in str(v)}
    env.update(
        GH_TOKEN="dummy-token-for-test",
        REPO=REPO,
        PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
        HOME=str(tmp_path),
        STUB_CFG=str(cfg),
        STUB_LOG=str(log),
        LANG=os.environ.get("LANG", "en_US.UTF-8"),
    )
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    calls = []
    if log.exists():
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return proc, calls


def put_calls(calls: list) -> list:
    return [c for c in calls if c[1:3] == ["-X", "PUT"]]


def field(call: list, name: str) -> str | None:
    """gh api の `-f name=value` の値を取り出す。"""
    for i, a in enumerate(call):
        if a == "-f" and i + 1 < len(call) and call[i + 1].startswith(name + "="):
            return call[i + 1][len(name) + 1 :]
    return None


def utc_dates_around_now() -> set[str]:
    now = datetime.now(timezone.utc)
    return {now.strftime("%Y-%m-%d"), (now + timedelta(minutes=1)).strftime("%Y-%m-%d")}


# ---------------------------------------------------------------- 静的検査: keepalive.yml


def test_keepalive_triggers_only_schedule_and_manual():
    wf = load(KEEPALIVE)
    assert set(triggers(wf)) == {"schedule", "workflow_dispatch"}
    assert triggers(wf)["workflow_dispatch"] in ({}, None)  # 入力なし（外部から値を注入できない）


def test_keepalive_permissions_are_minimal_per_job():
    wf = load(KEEPALIVE)
    assert wf["permissions"] == {}
    assert wf["jobs"]["enable"]["permissions"] == {"actions": "write"}
    assert wf["jobs"]["activity"]["permissions"] == {"contents": "write"}
    assert set(wf["jobs"]) == {"enable", "activity"}


def test_keepalive_uses_no_secrets_and_no_external_actions():
    text = KEEPALIVE.read_text(encoding="utf-8")
    assert "secrets." not in text
    assert "set -x" not in text
    wf = load(KEEPALIVE)
    for job in wf["jobs"].values():
        for step in job["steps"]:
            assert "uses" not in step, "外部 action を使わない（公開リポジトリのサプライチェーン対策）"
            assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
            assert "${{" not in step["run"], "式は env 経由で渡す（スクリプトへ直接展開しない）"


def test_keepalive_scripts_brace_variables_before_non_ascii():
    # `$last（` のように変数名の直後に全角文字が続くと、ロケールによっては変数名の一部と解釈されて
    # set -u で落ちる（macOS の bash で実際に再現）。全角文字の前の変数は ${name} で囲む。
    wf = load(KEEPALIVE)
    for job in wf["jobs"].values():
        for step in job["steps"]:
            bad = re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]", step["run"])
            assert bad == [], bad


def test_keepalive_targets_existing_workflows_including_itself():
    names = load(KEEPALIVE)["jobs"]["enable"]["steps"][0]["env"]["WORKFLOWS"].split()
    assert "uptime.yml" in names and "keepalive.yml" in names
    for n in names:
        assert (WF_DIR / n).is_file(), n


def test_marker_lives_outside_workflows_dir_and_exists():
    marker = load(KEEPALIVE)["jobs"]["activity"]["steps"][0]["env"]["MARKER"]
    assert marker == MARKER
    assert not marker.startswith(".github/workflows/")  # GITHUB_TOKEN はワークフローファイルを書けない
    assert (ROOT / marker).is_file()


def test_quiet_days_leaves_several_chances_before_60_days():
    wf = load(KEEPALIVE)
    quiet = int(wf["jobs"]["activity"]["steps"][0]["env"]["QUIET_DAYS"])
    crons = [s["cron"] for s in triggers(wf)["schedule"]]
    assert len(crons) == 1
    dows = sorted(int(d) for d in crons[0].split()[4].split(","))
    gaps = [(b - a) for a, b in zip(dows, dows[1:])] + [dows[0] + 7 - dows[-1]]
    max_gap = max(gaps)
    # 基準日を過ぎてから60日目までに、少なくとも3回は実行の機会がある。
    assert quiet + 3 * max_gap < 60, (quiet, max_gap)
    # 頻繁すぎるコミットにしない（毎回コミットしない設計の確認）。
    assert quiet >= 30


def test_keepalive_has_concurrency_guard():
    wf = load(KEEPALIVE)
    assert wf["concurrency"]["group"] == "keepalive"
    assert wf["concurrency"]["cancel-in-progress"] is False


# ---------------------------------------------------------------- 静的検査: uptime.yml（Secret の扱い）


def test_uptime_secret_hygiene():
    wf = load(UPTIME)
    assert wf["permissions"] == {}
    # PR / フォークから動くきっかけが無い = 公開リポジトリでも Secret に届かない。
    assert set(triggers(wf)) == {"schedule", "workflow_dispatch"}
    for job in wf["jobs"].values():
        for step in job["steps"]:
            run = step.get("run", "")
            assert "secrets." not in run, "Secret は env 経由でだけ渡す"
            assert "set -x" not in run, "コマンドの展開表示で Secret を出さない"
            for k, v in (step.get("env") or {}).items():
                if "secrets." in str(v):
                    assert k == "RESEND_API_KEY"
                    assert str(v).strip() == "${{ secrets.RESEND_API_KEY }}"


def test_uptime_schedule_unchanged():
    wf = load(UPTIME)
    assert [s["cron"] for s in triggers(wf)["schedule"]] == ["*/10 * * * *"]


# ---------------------------------------------------------------- 動作検査: enable ジョブ


def wf_routes(states: dict, put: dict | None = None) -> dict:
    """states: {"uptime.yml": [state_before, state_after], ...}"""
    routes = {}
    for name, seq in states.items():
        routes[f"GET repos/{REPO}/actions/workflows/{name}"] = [
            s if isinstance(s, dict) else ok(s + "\n") for s in seq
        ]
        routes[f"PUT repos/{REPO}/actions/workflows/{name}/enable"] = [(put or {}).get(name, ok())]
    return routes


def enable_puts(calls: list) -> list[str]:
    return [c[3] for c in put_calls(calls)]


def test_enable_refreshes_active_workflows(tmp_path):
    proc, calls = run_job_step(
        tmp_path,
        "enable",
        wf_routes({"uptime.yml": ["active", "active"], "keepalive.yml": ["active", "active"]}),
    )
    assert proc.returncode == 0, proc.stderr
    assert enable_puts(calls) == [
        f"repos/{REPO}/actions/workflows/uptime.yml/enable",
        f"repos/{REPO}/actions/workflows/keepalive.yml/enable",
    ]
    assert "uptime.yml: active -> active" in proc.stdout
    assert "::error::" not in proc.stdout


def test_enable_revives_workflow_stopped_for_inactivity(tmp_path):
    proc, calls = run_job_step(
        tmp_path,
        "enable",
        wf_routes(
            {"uptime.yml": ["disabled_inactivity", "active"], "keepalive.yml": ["active", "active"]}
        ),
    )
    assert proc.returncode == 0, proc.stderr
    assert f"repos/{REPO}/actions/workflows/uptime.yml/enable" in enable_puts(calls)
    assert "uptime.yml: disabled_inactivity -> active" in proc.stdout


def test_enable_respects_manual_disable(tmp_path):
    proc, calls = run_job_step(
        tmp_path,
        "enable",
        wf_routes({"uptime.yml": ["disabled_manually"], "keepalive.yml": ["active", "active"]}),
    )
    assert proc.returncode == 0, proc.stderr
    assert enable_puts(calls) == [f"repos/{REPO}/actions/workflows/keepalive.yml/enable"]
    assert "::warning::uptime.yml" in proc.stdout


def test_enable_fails_when_still_disabled_but_processes_the_rest(tmp_path):
    proc, calls = run_job_step(
        tmp_path,
        "enable",
        wf_routes(
            {
                "uptime.yml": ["disabled_inactivity", "disabled_inactivity"],
                "keepalive.yml": ["active", "active"],
            }
        ),
    )
    assert proc.returncode == 1
    assert "::error::uptime.yml" in proc.stdout
    assert f"repos/{REPO}/actions/workflows/keepalive.yml/enable" in enable_puts(calls)


def test_enable_fails_on_unexpected_state_without_calling_enable(tmp_path):
    proc, calls = run_job_step(
        tmp_path,
        "enable",
        wf_routes({"uptime.yml": ["disabled_fork"], "keepalive.yml": ["active", "active"]}),
    )
    assert proc.returncode == 1
    assert "::error::uptime.yml" in proc.stdout
    assert enable_puts(calls) == [f"repos/{REPO}/actions/workflows/keepalive.yml/enable"]


def test_enable_api_failure_is_reported_and_rest_continue(tmp_path):
    routes = wf_routes(
        {"uptime.yml": ["active", "active"], "keepalive.yml": ["active", "active"]},
        put={"uptime.yml": http_error(403, "Resource not accessible by integration")},
    )
    proc, calls = run_job_step(tmp_path, "enable", routes)
    assert proc.returncode == 1
    assert "::error::uptime.yml" in proc.stdout
    assert f"repos/{REPO}/actions/workflows/keepalive.yml/enable" in enable_puts(calls)
    assert "dummy-token-for-test" not in proc.stdout + proc.stderr


def test_enable_state_lookup_failure_is_reported_and_rest_continue(tmp_path):
    routes = wf_routes(
        {
            "uptime.yml": [http_error(500, "Server Error")],
            "keepalive.yml": ["active", "active"],
        }
    )
    proc, calls = run_job_step(tmp_path, "enable", routes)
    assert proc.returncode == 1
    assert "::error::uptime.yml" in proc.stdout
    assert enable_puts(calls) == [f"repos/{REPO}/actions/workflows/keepalive.yml/enable"]


# ---------------------------------------------------------------- 動作検査: activity ジョブ


def activity_routes(last_commit: str, marker=None, put=None, branch: str = "main") -> dict:
    return {
        f"GET repos/{REPO}": [ok(branch + "\n")],
        f"GET repos/{REPO}/commits/{branch}": [ok(last_commit + "\n")],
        f"GET repos/{REPO}/contents/{MARKER}?ref={branch}": [marker or ok("oldsha123\n")],
        f"PUT repos/{REPO}/contents/{MARKER}": [put or ok("newsha456\n")],
    }


def decoded_marker(call: list) -> str:
    return base64.b64decode(field(call, "content")).decode("utf-8")


def test_activity_does_nothing_when_recent(tmp_path):
    proc, calls = run_job_step(tmp_path, "activity", activity_routes(iso_days_ago(10)))
    assert proc.returncode == 0, proc.stderr
    assert put_calls(calls) == []
    assert not any("contents/" in c[1] for c in calls)
    assert "コミットしません" in proc.stdout


def quiet_days() -> int:
    return int(load(KEEPALIVE)["jobs"]["activity"]["steps"][0]["env"]["QUIET_DAYS"])


def test_activity_boundary_just_under_threshold_does_not_commit(tmp_path):
    q = quiet_days()
    proc, calls = run_job_step(tmp_path, "activity", activity_routes(iso_days_ago(q, +120)))
    assert proc.returncode == 0, proc.stderr
    assert put_calls(calls) == []
    assert f"{q - 1}日前" in proc.stdout


def test_activity_commits_at_threshold_updating_existing_marker(tmp_path):
    q = quiet_days()
    proc, calls = run_job_step(tmp_path, "activity", activity_routes(iso_days_ago(q, -120)))
    assert proc.returncode == 0, proc.stderr
    puts = put_calls(calls)
    assert len(puts) == 1
    call = puts[0]
    assert call[3] == f"repos/{REPO}/contents/{MARKER}"
    assert field(call, "sha") == "oldsha123"
    assert field(call, "branch") == "main"
    assert field(call, "message").startswith("chore(keepalive): ")
    body = decoded_marker(call)
    last = body.rstrip("\n").splitlines()[-1]
    assert last.split(": ", 1)[1] in utc_dates_around_now()
    assert "newsha456" in proc.stdout


def test_activity_creates_marker_when_missing(tmp_path):
    routes = activity_routes(iso_days_ago(55), marker=http_error(404, "Not Found"))
    proc, calls = run_job_step(tmp_path, "activity", routes)
    assert proc.returncode == 0, proc.stderr
    puts = put_calls(calls)
    assert len(puts) == 1
    assert field(puts[0], "sha") is None
    assert "新規作成" in proc.stdout


def test_activity_stops_on_other_marker_lookup_errors(tmp_path):
    routes = activity_routes(iso_days_ago(55), marker=http_error(500, "Server Error"))
    proc, calls = run_job_step(tmp_path, "activity", routes)
    assert proc.returncode != 0
    assert put_calls(calls) == []
    assert "HTTP 500" in proc.stderr


def test_activity_fails_when_commit_api_fails(tmp_path):
    routes = activity_routes(iso_days_ago(55), put=http_error(409, "Conflict"))
    proc, calls = run_job_step(tmp_path, "activity", routes)
    assert proc.returncode != 0
    assert len(put_calls(calls)) == 1
    assert "コミットしました" not in proc.stdout
    assert "dummy-token-for-test" not in proc.stdout + proc.stderr


def test_activity_fails_loudly_on_unparseable_date(tmp_path):
    proc, calls = run_job_step(tmp_path, "activity", activity_routes("not-a-date"))
    assert proc.returncode != 0
    assert put_calls(calls) == []


def test_activity_fails_loudly_on_null_date(tmp_path):
    proc, calls = run_job_step(tmp_path, "activity", activity_routes("null"))
    assert proc.returncode != 0
    assert put_calls(calls) == []


def test_activity_uses_actual_default_branch(tmp_path):
    routes = activity_routes(iso_days_ago(45), branch="master")
    proc, calls = run_job_step(tmp_path, "activity", routes)
    assert proc.returncode == 0, proc.stderr
    puts = put_calls(calls)
    assert len(puts) == 1
    assert field(puts[0], "branch") == "master"


def test_committed_marker_matches_what_the_workflow_writes(tmp_path):
    proc, calls = run_job_step(tmp_path, "activity", activity_routes(iso_days_ago(50)))
    assert proc.returncode == 0, proc.stderr
    generated = decoded_marker(put_calls(calls)[0]).splitlines()
    committed = MARKER_FILE.read_text(encoding="utf-8").splitlines()
    assert generated[:-1] == committed[:-1]  # 説明行は同じ
    assert re.fullmatch(r"last-activity: \d{4}-\d{2}-\d{2}", committed[-1])
    assert re.fullmatch(r"last-activity: \d{4}-\d{2}-\d{2}", generated[-1])


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
