import gzip
import os
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash") or not shutil.which("git"),
                    reason="publisher requires Bash and Git")
@pytest.mark.parametrize("race", ["none", "odds", "lineup", "daily"])
@pytest.mark.parametrize("failure", ["none", "v4", "v3"])
def test_publisher_pairs_v3_and_v4_before_rendering_nba_report(tmp_path, failure, race):
    v3_fails = failure == "v3"
    v4_fails = failure == "v4"
    project = Path(__file__).resolve().parents[1]
    remote, history = (tmp_path / name for name in ("remote.git", "history"))
    v3 = Path("forecasts/opportunity_rate_v3_shadow.sqlite.gz")
    fair = Path("forecasts/game_outcomes.sqlite.gz")
    v5 = Path("forecasts/opportunity_rate_v5_shadow.sqlite.gz")
    v4 = Path("forecasts/opportunity_rate_v4_shadow.sqlite.gz")
    lineups = Path("forecasts/nba_pregame_lineups.sqlite.gz")
    report = Path("reports/today_nba.md")
    scorecard = Path("reports/scorecard.md")

    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", "-b", "historical-data", str(history))
    git(history, "remote", "add", "origin", str(remote))
    git(history, "config", "user.name", "Fixture")
    git(history, "config", "user.email", "fixture@example.invalid")
    (history / "forecasts").mkdir()
    (history / "reports").mkdir()
    (history / "data/nba").mkdir(parents=True)
    (history / "data/nba/games.json").write_text("prior box scores")
    for path, raw in ((v3, b"v3-before"), (v4, b"v4-before"), (lineups, b"lineup-1")):
        (history / path).write_bytes(gzip.compress(raw))
    (history / report).write_text("Last complete NBA report")
    (history / scorecard).write_text("Last scorecard from daily grading")
    git(history, "add", ".")
    git(history, "commit", "-m", "Base archives")
    git(history, "push", "origin", "historical-data")
    competitor = tmp_path / "competitor"
    git(tmp_path, "clone", "-b", "historical-data", str(remote), str(competitor))
    git(competitor, "config", "user.name", "Fixture")
    git(competitor, "config", "user.email", "fixture@example.invalid")
    calls = tmp_path / "calls.txt"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = bin_dir / "python"
    python.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r'''
        import gzip
        import os
        from pathlib import Path
        import sys
        import subprocess

        args = sys.argv[1:]
        module = args[1]

        def option(flag):
            return Path(args[args.index(flag) + 1])

        if module.endswith(("collect_espn_game_lines", "collect_propline_props")):
            pass
        elif module.endswith("run_opportunity_rate_v3_pregame_shadow"):
            with Path(os.environ["FIXTURE_CALLS"]).open("a") as fp:
                fp.write("v3\n")
            assert option("--lineups").read_bytes() in {b"lineup-1", b"lineup-2"}
            previous = option("--archive").read_bytes()
            if previous == b"v3-before+daily-grade":
                assert (option("--data-root") / "nba/games.json").read_text() == "new box scores"
            option("--archive").write_bytes(b"v3-fresh" + (b"+daily-grade" if b"+daily-grade" in previous else b""))
            if os.environ.get("FIXTURE_V3_FAILS") == "1":
                raise SystemExit(124)
        elif module.endswith("run_opportunity_rate_v4_shadow"):
            with Path(os.environ["FIXTURE_CALLS"]).open("a") as fp:
                fp.write("v4\n")
            assert "--skip-grade" in args
            assert option("--v3-archive").read_bytes() in {b"v3-fresh", b"v3-fresh+daily-grade"}
            assert option("--lineups").read_bytes() in {b"lineup-1", b"lineup-2"}
            prior = option("--archive").read_bytes()
            fresh = b"v4-fresh" + (b"+daily-grade" if b"+daily-grade" in prior else b"")
            option("--archive").write_bytes(fresh)
            if os.environ.get("FIXTURE_V4_FAILS") == "1":
                raise SystemExit(1)  # even a partial v4 write must never be committed
        elif module.endswith("refresh_nba_fair_lines"):
            assert option("--lineups").read_bytes() in {b"lineup-1", b"lineup-2"}
            option("--archive").write_bytes(b"fair-fresh")
        elif module.endswith("run_opportunity_rate_v5_shadow"):
            assert option("--v4-archive").read_bytes() in {b"v4-fresh", b"v4-fresh+daily-grade"}
            root = option("--context-root")
            assert gzip.decompress((root / "forecasts/game_outcomes.sqlite.gz").read_bytes()) == b"fair-fresh"
            option("--archive").write_bytes(b"v5-fresh")
        elif module.endswith("export_daily_reports"):
            root = option("--root")
            archives = [root / "forecasts" / f"opportunity_rate_v{v}_shadow.sqlite.gz"
                        for v in (3, 4)]
            raw = [gzip.decompress(a.read_bytes()) for a in archives]
            assert gzip.decompress((root / "forecasts/game_outcomes.sqlite.gz").read_bytes()) == b"fair-fresh"
            v5 = root / "forecasts/opportunity_rate_v5_shadow.sqlite.gz"
            if "--v4-refresh-failed" in args:
                assert not v5.exists()
                v3_status = b"v3-before" if os.environ["FIXTURE_V3_FAILS"] == "1" else b"v3-fresh"
                assert raw in ([v3_status, b"v4-before"], [v3_status + b"+daily-grade", b"v4-before+daily-grade"]), raw
                rendered = "v3/v4 refresh failed; showing saved matches only"
            else:
                assert raw in ([b"v3-fresh", b"v4-fresh"], [b"v3-fresh+daily-grade", b"v4-fresh+daily-grade"]), raw
                assert gzip.decompress(v5.read_bytes()) == b"v5-fresh"
                rendered = "Fresh v2 vs v4 gaps"
            (root / "reports" / "today_nba.md").write_text(rendered)
            other = Path(os.environ["FIXTURE_COMPETITOR"])
            race = os.environ["FIXTURE_RACE"]
            marker = other.parent / "race-done"
            if race != "none" and not marker.exists():
                marker.touch()
                if race == "lineup":
                    target = other / "forecasts/nba_pregame_lineups.sqlite.gz"
                    target.write_bytes(gzip.compress(b"lineup-2"))
                elif race == "daily":
                    target = other / "data/nba/games.json"
                    target.write_text("new box scores")
                    for version in (3, 4):
                        archive = other / "forecasts" / f"opportunity_rate_v{version}_shadow.sqlite.gz"
                        archive.write_bytes(gzip.compress(gzip.decompress(archive.read_bytes()) + b"+daily-grade"))
                    (other / "reports/scorecard.md").write_text("New daily grades")
                else:
                    target = other / "forecasts/espn_game_lines.json"
                    target.write_text("{}")
                def git(*args):
                    subprocess.run(["git", *args], cwd=other, check=True)
                git("add", ".")
                git("commit", "-m", "Competing publish")
                git("push", "origin", "historical-data")
        else:
            raise AssertionError(module)
    '''))
    python.chmod(0o755)
    env = {**os.environ, "FIXTURE_V4_FAILS": str(int(v4_fails)), "FIXTURE_V3_FAILS": str(int(v3_fails)),
           "FIXTURE_RACE": race, "FIXTURE_COMPETITOR": str(competitor), "FIXTURE_CALLS": str(calls),
           "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    output = subprocess.run(
        ["bash", "scripts/publish_nba_pregame.sh", str(history), "2026-12-10"],
        cwd=project, env=env, check=True, capture_output=True, text=True, timeout=20,
    )
    assert git(history, "rev-list", "--count", "historical-data").strip() == ("2" if race == "none" else "3")
    pair_count = 1 if race == "none" or (race == "odds" and failure == "none") else 2
    assert calls.read_text().splitlines() == (["v3"] if v3_fails else ["v3", "v4"]) * pair_count
    assert ("reuse exact v3/v4 pair" in output.stdout) == (race == "odds" and failure == "none")
    assert git(history, "rev-parse", "historical-data") == git(history, "rev-parse", "origin/historical-data")
    changed = set(git(history, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines())
    suffix = b"+daily-grade" if race == "daily" else b""
    assert gzip.decompress((history / v3).read_bytes()) == (b"v3-before" if v3_fails else b"v3-fresh") + suffix
    if v3_fails:
        assert "NBA v3 pregame failed" in output.stdout
        assert changed == {str(fair), str(report)}
        assert gzip.decompress((history / v4).read_bytes()) == b"v4-before" + suffix
    elif v4_fails:
        assert "NBA v4 failed" in output.stdout
        assert changed == {str(v3), str(fair), str(report)}
        assert gzip.decompress((history / v4).read_bytes()) == b"v4-before" + suffix
        assert (history / report).read_text() == "v3/v4 refresh failed; showing saved matches only"
    else:
        assert changed == {str(v3), str(v4), str(v5), str(fair), str(report)}
        assert gzip.decompress((history / v4).read_bytes()) == b"v4-fresh" + suffix
        assert (history / report).read_text() == "Fresh v2 vs v4 gaps"
    assert (history / scorecard).read_text() == ("New daily grades" if race == "daily" else "Last scorecard from daily grading")
    if race == "daily":
        assert (history / "data/nba/games.json").read_text() == "new box scores"
        assert ("model inputs changed; rebuild" in output.stdout) == (failure == "none")
