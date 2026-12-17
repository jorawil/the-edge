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
@pytest.mark.parametrize("v4_fails", [False, True])
def test_publisher_pairs_v3_and_v4_before_rendering_nba_report(tmp_path, v4_fails):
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
    for path, raw in ((v3, b"v3-before"), (v4, b"v4-before"), (lineups, b"lineup-1")):
        (history / path).write_bytes(gzip.compress(raw))
    (history / report).write_text("Last complete NBA report")
    (history / scorecard).write_text("Last scorecard from daily grading")
    git(history, "add", ".")
    git(history, "commit", "-m", "Base archives")
    git(history, "push", "origin", "historical-data")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = bin_dir / "python"
    python.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r'''
        import gzip
        import os
        from pathlib import Path
        import sys

        args = sys.argv[1:]
        module = args[1]

        def option(flag):
            return Path(args[args.index(flag) + 1])

        if module.endswith("collect_espn_game_lines"):
            pass
        elif module.endswith("run_opportunity_rate_v3_pregame_shadow"):
            assert option("--lineups").read_bytes() == b"lineup-1"
            option("--archive").write_bytes(b"v3-fresh")
        elif module.endswith("run_opportunity_rate_v4_shadow"):
            assert "--skip-grade" in args
            assert option("--v3-archive").read_bytes() == b"v3-fresh"
            assert option("--lineups").read_bytes() == b"lineup-1"
            option("--archive").write_bytes(b"v4-fresh")
            if os.environ.get("FIXTURE_V4_FAILS") == "1":
                raise SystemExit(1)  # even a partial v4 write must never be committed
        elif module.endswith("refresh_nba_fair_lines"):
            assert option("--lineups").read_bytes() == b"lineup-1"
            option("--archive").write_bytes(b"fair-fresh")
        elif module.endswith("run_opportunity_rate_v5_shadow"):
            assert option("--v4-archive").read_bytes() == b"v4-fresh"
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
                assert raw == [b"v3-fresh", b"v4-before"], raw
                rendered = "Fresh v3; v4 refresh failed; showing saved matches only"
            else:
                assert raw == [b"v3-fresh", b"v4-fresh"], raw
                assert gzip.decompress(v5.read_bytes()) == b"v5-fresh"
                rendered = "Fresh v2 vs v4 gaps"
            (root / "reports" / "today_nba.md").write_text(rendered)
        else:
            raise AssertionError(module)
    '''))
    python.chmod(0o755)
    env = {**os.environ, "FIXTURE_V4_FAILS": str(int(v4_fails)),
           "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    output = subprocess.run(
        ["bash", "scripts/publish_nba_pregame.sh", str(history), "2026-12-10"],
        cwd=project, env=env, check=True, capture_output=True, text=True, timeout=20,
    )
    assert git(history, "rev-list", "--count", "historical-data").strip() == "2"
    assert git(history, "rev-parse", "historical-data") == git(history, "rev-parse", "origin/historical-data")
    changed = set(git(history, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines())
    assert gzip.decompress((history / v3).read_bytes()) == b"v3-fresh"
    if v4_fails:
        assert "NBA v4 failed" in output.stdout
        assert changed == {str(v3), str(fair), str(report)}
        assert gzip.decompress((history / v4).read_bytes()) == b"v4-before"
        assert (history / report).read_text() == "Fresh v3; v4 refresh failed; showing saved matches only"
    else:
        assert changed == {str(v3), str(v4), str(v5), str(fair), str(report)}
        assert gzip.decompress((history / v4).read_bytes()) == b"v4-fresh"
        assert (history / report).read_text() == "Fresh v2 vs v4 gaps"
    assert (history / scorecard).read_text() == "Last scorecard from daily grading"
