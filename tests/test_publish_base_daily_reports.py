import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash") or not shutil.which("git"),
                    reason="publisher requires Bash and Git")
@pytest.mark.parametrize("v3_times_out", [False, True])
def test_base_publisher_rebuilds_reports_and_keeps_new_pregame_inputs_after_push_race(tmp_path, v3_times_out):
    project = Path(__file__).resolve().parents[1]
    remote, history, other = (tmp_path / name for name in ("remote.git", "history", "other"))
    v3 = Path("forecasts/opportunity_rate_v3_shadow.sqlite.gz")
    markets = Path("forecasts/espn_game_lines.json")
    weather = Path("forecasts/nfl_pregame_weather.json")

    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", "-b", "historical-data", str(history))
    git(history, "remote", "add", "origin", str(remote))
    for key, value in (("user.name", "Fixture"), ("user.email", "fixture@example.invalid")):
        git(history, "config", key, value)
    (history / "forecasts").mkdir()
    (history / v3).write_bytes(gzip.compress(b"morning"))
    git(history, "add", ".")
    git(history, "commit", "-m", "Base archive")
    git(history, "push", "origin", "historical-data")
    git(tmp_path, "clone", "-b", "historical-data", str(remote), str(other))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = bin_dir / "python"
    python.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r'''
        import gzip
        import json
        import os
        from pathlib import Path
        import subprocess
        import sys

        args = sys.argv[1:]
        module = args[1]

        def option(flag):
            return Path(args[args.index(flag) + 1])

        v3 = Path("forecasts/opportunity_rate_v3_shadow.sqlite.gz")
        markets = Path("forecasts/espn_game_lines.json")
        shared = Path(os.environ["FIXTURE_ROOT"])
        if module.endswith("collect_espn_game_lines"):
            output = option("--root") / markets
            prev = json.loads(output.read_text()) if output.exists() else {}
            if "--merge-from" in args:
                new = json.loads((option("--merge-from") / markets).read_text())
            else:
                with (shared / "calls").open("a") as f:
                    f.write("capture\n")
                new = {"fresh_quote": 2}
            output.parent.mkdir(exist_ok=True)
            output.write_text(json.dumps({**prev, **new}))
        elif module.endswith("run_opportunity_rate_v3_shadow"):
            archive = option("--archive")
            archive.write_bytes(archive.read_bytes() + b"+daily")
            if os.environ["FIXTURE_V3_TIMEOUT"] == "1":
                raise SystemExit(124)  # bounded stage failed after partial scratch write
        elif module.endswith("export_daily_reports"):
            root, league = option("--root"), str(option("--league"))
            reader = gzip.decompress((root / v3).read_bytes()).decode()
            odds = json.loads((root / markets).read_text())
            output = root / "reports" / f"today_{league}.md"
            output.parent.mkdir(exist_ok=True)
            assert ("--archive-nfl-weather" in args) == (league == "nfl")
            if league == "nfl":
                (root / "forecasts/nfl_pregame_weather.json").write_text('{"adjustment": -3}')
            output.write_text(f"{reader}; {odds}")
            # Simulate another pregame publisher landing after the first render
            # started, but before the base publisher attempts to push.
            marker = shared / "raced"
            if not marker.exists():
                marker.touch()
                other = shared / "other"
                (other / v3).write_bytes(gzip.compress(b"morning+v3-pregame"))
                (other / markets).write_text(json.dumps({"previous_quote": 1}))
                for cmd in (["add", "."], ["-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-m", "Pregame arrived"],
                    ["push", "origin", "historical-data"]):
                    subprocess.run(["git", *cmd], cwd=other, check=True)
        else:
            raise AssertionError(module)
    '''))
    python.chmod(0o755)
    sleeper = bin_dir / "sleep"
    sleeper.write_text("#!/bin/sh\nexit 0\n")
    sleeper.chmod(0o755)
    env = {**os.environ, "FIXTURE_ROOT": str(tmp_path), "FIXTURE_V3_TIMEOUT": str(int(v3_times_out)), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    subprocess.run(["bash", "scripts/publish_base_daily_reports.sh", str(history), "1", "2026-12-10"],
                   cwd=project, env=env, check=True, capture_output=True, text=True, timeout=20)
    assert (tmp_path / "calls").read_text().splitlines() == ["capture"]
    assert json.loads((history / markets).read_text()) == {"previous_quote": 1, "fresh_quote": 2}
    for sport in ("nba", "nfl"):
        report = git(history, "show", f"HEAD:reports/today_{sport}.md")
        assert ("morning+v3-pregame+daily" if not v3_times_out else "morning+v3-pregame;") in report
        assert "'previous_quote': 1" in report and "'fresh_quote': 2" in report
    assert json.loads(git(history, "show", f"HEAD:{weather}")) == {"adjustment": -3}
    assert gzip.decompress((history / v3).read_bytes()) == (b"morning+v3-pregame" if v3_times_out else b"morning+v3-pregame+daily")
    assert git(history, "status", "--porcelain") == ""
