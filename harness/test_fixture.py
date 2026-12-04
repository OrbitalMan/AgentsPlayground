"""Create a disposable HL2-shaped workspace for the policy regression suite."""
import json
import os
import subprocess
import tempfile
from pathlib import Path


def workspace():
    # A test started by a desktop agent is still an isolated simulated environment.
    for key in list(os.environ):
        if key in {"CODEX_THREAD_ID", "CODEX_TOOL_CALL_ID", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "COLLAB_AGENT", "COLLAB_SESSION",
                   "COLLAB_OPENCODE_SESSION", "BOARD", "WORKFLOW"} or key.startswith(("ANTIGRAVITY", "AGY_")):
            os.environ.pop(key)
    fixture = tempfile.TemporaryDirectory(prefix="collab-test-")
    root = Path(fixture.name).resolve()
    playground = root / "AgentsPlayground"
    playground.mkdir()
    playground.joinpath("harness").symlink_to(Path(__file__).resolve().parent, target_is_directory=True)
    misc = playground / "misc_scripts"
    misc.mkdir()
    misc.joinpath("validate.sh").write_text("bash scripts/checks/validate.sh\n")
    repo = root / "hl2-rs"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    scripts = repo / "scripts" / "checks"
    scripts.mkdir(parents=True)
    repo.joinpath("launch-bevy.sh").write_text("cargo run\n")
    repo.joinpath("scripts", "build-bevy.sh").write_text("cargo build\n")
    scripts.joinpath("validate.sh").write_text("cargo test\n")
    scripts.joinpath("replays.py").write_text("import subprocess\nsubprocess.run(['cargo', 'build'])\n")
    repo.joinpath(".git", "hooks", "pre-commit").write_text("#!/bin/sh\n")
    config = root / "config.json"
    config.write_text(json.dumps({"board": "hl2-rs", "repo": "hl2-rs", "workspace": "."}))
    collab_root = root / "collab-logs"
    board_dir = collab_root / "hl2-rs"
    board_dir.mkdir(parents=True)
    os.environ["COLLAB_CONFIG"] = str(config)
    os.environ["COLLAB_DIR"] = str(collab_root)
    return fixture, str(board_dir)
