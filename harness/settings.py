"""Paths and policy tables for the collaboration harness."""
import json
import os
import re
import sys
from pathlib import Path

HARNESS = Path(__file__).resolve().parent
PLAYGROUND = HARNESS.parent
MISC_SCRIPTS = PLAYGROUND / "misc_scripts"
HOME = Path.home()
CONFIG = PLAYGROUND / "collab.local.json"
config_path = Path(os.environ.get("COLLAB_CONFIG") or CONFIG)
config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}


def configured_path(name, default):
    value = config.get(name)
    if value is None:
        return default
    return (config_path.resolve().parent / Path(value).expanduser()).resolve()


legacy_repo = PLAYGROUND.parent / "hl2-rs"
REPO = configured_path("repo", legacy_repo if (legacy_repo / ".git").exists() else PLAYGROUND)
HL2_WORKSPACE = REPO.name == "hl2-rs" and REPO != PLAYGROUND
ROOT = configured_path("workspace", REPO.parent if HL2_WORKSPACE else REPO)
COLLAB = Path(os.environ.get("COLLAB_DIR") or PLAYGROUND / "collab-logs")
STATE_DIR = COLLAB / ".state"
RULES = COLLAB / "RULES.md"
CLI = HARNESS / "collab.py"
WATCHER = PLAYGROUND / "collab_watch.sh"
HOOK_BACKUPS = PLAYGROUND / "local" / "hook-backups"
# macOS volumes here are case-insensitive: paths compare case-folded.
CASE_FOLD = sys.platform == "darwin"

AGENTS = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"}
DEFAULT_LEAD = "claude"
# An agent whose hooks have not fired for this long, and that never announced its end, is gone.
STALE_SECONDS = 45 * 60
LOCK_TIMEOUT = 8.0

# Sessions working here are in scope; elsewhere only the protected-path checks apply.
SCOPE_ROOTS = [ROOT, REPO, PLAYGROUND]
if HL2_WORKSPACE:
    SCOPE_ROOTS.append(HOME / ".codex" / "worktrees")
# Files under these need a claim (rule 3.1); artifacts and build output do not.
CLAIM_ROOTS = [REPO, PLAYGROUND]
if HL2_WORKSPACE:
    CLAIM_ROOTS.append(ROOT / "HL2Wiki")
CLAIM_EXEMPT = [REPO / "artifacts", REPO / "target", REPO / ".git", PLAYGROUND / ".git"]
# Shared scratch files any agent may take while nobody holds them.
SHARED_SCRATCH = [MISC_SCRIPTS / name for name in ("runner.sh", "runner.py")] if HL2_WORKSPACE else []

# Only the lead changes the harness, the hook configuration and what can redefine commands.
HARNESS_FILES = [
    HARNESS,
    WATCHER,
    CONFIG,
    HOOK_BACKUPS,
    REPO / ".git" / "hooks",
    REPO / ".git" / "config",
    REPO / ".git" / "config.worktree",
    REPO / ".git" / "worktrees",
    REPO / ".git" / "info",
    HOME / ".gitconfig",
    HOME / ".config" / "git",
    HOME / ".claude" / "settings.json",
    HOME / ".claude" / "settings.local.json",
    HOME / ".codex" / "hooks.json",
    HOME / ".codex" / "config.toml",
    HOME / ".codex" / "rules",
    HOME / ".codex" / "requirements.toml",
    HOME / ".gemini" / "config" / "hooks.json",
    HOME / ".gemini" / "config" / "plugins",
    HOME / ".zshrc", HOME / ".zshenv", HOME / ".zprofile", HOME / ".bashrc", HOME / ".bash_profile",
    HOME / ".profile", HOME / ".zlogin", HOME / ".zlogout", HOME / ".bash_login", HOME / ".bash_logout",
]
if HL2_WORKSPACE:
    HARNESS_FILES.append(MISC_SCRIPTS / "validate.sh")
HARNESS_NAMES = {".claude/settings.json", ".claude/settings.local.json", ".codex/hooks.json",
                 ".codex/config.toml", ".agents/hooks.json", ".agent/hooks.json", "_agents/hooks.json"}
# Nobody writes these (workspace AGENTS.md: the owned game is read-only; installation.json is Stan's).
READ_ONLY = [
    HOME / "Library/Application Support/Steam/steamapps/common/Half-Life 2",
    HOME / "Library/Application Support/CrossOver/Bottles/Steam/drive_c/Program Files (x86)/Steam/steamapps/common/Half-Life 2",
    HOME / "Library/Application Support/hl2-rs/installation.json",
] if HL2_WORKSPACE else []

# A command, or a script it runs (followed two levels deep), is a build or measurement when it
# mentions one of these outside comments and docstrings (rule 3.2).
SLOT_MARKERS = re.compile(
    r"\bcargo\b|build-bevy|launch-bevy|replays\.py|scripts\.checks\.replays|bin/hl2-bevy\b|"
    r"target/(?:release|debug)/hl2|scripts/checks/(?:validate|check_windows|all)\.sh|\bcheck_windows\.sh")
SLOT_PROGRAMS = {"cargo", "cargo-clippy", "cargo-fmt", "rustc", "cross", "hl2-bevy", "hl2rs", "hl2-app"}
REPLAY_PROCESS = re.compile(r"python[\d.]*\s.*(?:\breplays\.py\b|scripts\.checks\.replays)")
# Programs whose arguments are data, not commands (their args are never searched for builds).
DATA_PROGRAMS = {"cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ag", "ls", "wc",
                 "echo", "printf", "which", "whereis", "type", "file", "stat", "diff", "cmp", "jq", "sort",
                 "uniq", "cut", "tr", "basename", "dirname", "realpath", "readlink", "md5", "shasum",
                 "pgrep", "ps", "git", "gh", "sed", "awk", "fd", "find", "tree", "du", "df", "open",
                 "command", "builtin", "hash", "otool", "nm", "strings", "codesign", "lipo", "xxd",
                 "hexdump", "lsof", "vmmap", "leaks", "heap", "sample", "spctl", "mdls", "xattr", "log"}
# Variables an agent never sets or clears: they decide who is acting.
IDENTITY_VARS = re.compile(r"^(COLLAB_AGENT|COLLAB_CONFIG|COLLAB_DIR|OWNER|CLAUDECODE|CLAUDE_CODE_\w+|CODEX_\w+|ANTIGRAVITY\w*|AGY_\w+)$")
# git settings an agent may give with -c / GIT_CONFIG_*; everything else can run programs or
# bypass hooks.
GIT_SAFE_CONFIG = ("color.", "advice.", "core.quotepath", "user.name", "user.email", "log.", "format.pretty",
                   "diff.renames", "status.", "init.defaultbranch", "safe.directory")
# Terms that never appear in a collab entry (workspace AGENTS.md, Legal).
FORBIDDEN_TERMS = ["hl2-decompiled", "work/hl2-decompiled"]
# Commits touching only these need no validation stamp (hl2-rs AGENTS.md: docs need doc checks).
DOC_SUFFIXES = (".md",)
DOC_NAMES = {".gitignore"}
KINDS = ("CLAIM", "STATUS", "FINDINGS", "DONE", "COMMIT", "HANDOFF", "QUESTION", "ACK")
