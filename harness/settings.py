"""Paths, board resolution, and policy tables for the collaboration harness."""
import contextlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

HARNESS = Path(__file__).resolve().parent
PLAYGROUND = HARNESS.parent
MISC_SCRIPTS = PLAYGROUND / "misc_scripts"
HOME = Path.home()
CONFIG = PLAYGROUND / "collab.local.json"
CLI = HARNESS / "collab.py"
WATCHER = PLAYGROUND / "collab_watch.sh"
HOOK_BACKUPS = PLAYGROUND / "local" / "hook-backups"
# macOS volumes here are case-insensitive: paths compare case-folded.
CASE_FOLD = sys.platform == "darwin"


def path_key(path):
    """A path as the file system identifies it: resolved, and case-folded where names ignore case."""
    key = os.path.realpath(str(path))
    return key.casefold() if CASE_FOLD else key


# Hook adapters are a subset of the participants that can use the CLI.
AGENTS = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"}
PLATFORMS = {**AGENTS, "opencode": "OpenCode"}
DEFAULT_LEAD = "claude"
DEFAULT_WORKFLOW = "default"
# An agent whose hooks have not fired for this long, and that never announced its end, is gone.
STALE_SECONDS = 45 * 60
LOCK_TIMEOUT = 8.0

PARTICIPANT_RE = re.compile(rf"(?P<platform>{'|'.join(PLATFORMS)})(?:-(?P<tag>[a-z0-9]{{1,20}}))?")
WORKFLOW_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
BOARD_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def valid_agent(agent):
    return isinstance(agent, str) and PARTICIPANT_RE.fullmatch(agent) is not None


def platform_of(agent):
    match = PARTICIPANT_RE.fullmatch(agent or "")
    return match.group("platform") if match else None


def display_name(agent):
    match = PARTICIPANT_RE.fullmatch(agent or "")
    if not match:
        return agent
    base = PLATFORMS[match.group("platform")]
    tag = match.group("tag")
    return f"{base}-{tag}" if tag else base


def valid_workflow(name):
    return bool(isinstance(name, str) and WORKFLOW_RE.fullmatch(name))


def valid_board(name):
    return bool(isinstance(name, str) and BOARD_RE.fullmatch(name))


def normalize_board_name(name):
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", str(name).lower()).strip("._-")
    return cleaned[:64] or "default"


@dataclass(frozen=True)
class Board:
    name: str
    repo: Path
    workspace: Path
    collab: Path
    state_dir: Path
    rules: Path
    workflows_dir: Path
    hl2_workspace: bool
    common_dir: Path | None = None


def _config_file():
    return Path(os.environ.get("COLLAB_CONFIG") or CONFIG)


def _load_config(cfg_path):
    return json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}


def _configured_path(cfg_path, value, default):
    if value is None:
        return default
    return (cfg_path.resolve().parent / Path(value).expanduser()).resolve()


def _git_common_dir(path):
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=path,
            # Git hooks inherit repository-local variables from the triggering worktree.
            # Resolve each registered checkout from its own directory.
            env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
            capture_output=True,
            text=True,
            timeout=3,
        )
        if out.returncode == 0 and out.stdout.strip():
            return Path(os.path.realpath(out.stdout.strip()))
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _make_board(name, repo, workspace, collab_root):
    if not valid_board(name):
        raise ValueError(f"invalid board name: {name!r}")
    hl2_ws = repo.name == "hl2-rs" and repo != PLAYGROUND
    collab = collab_root / name
    return Board(
        name=name,
        repo=repo,
        workspace=workspace,
        collab=collab,
        state_dir=collab / ".state",
        rules=collab / "RULES.md",
        workflows_dir=collab / "workflows",
        hl2_workspace=hl2_ws,
        common_dir=_git_common_dir(repo) if repo.exists() else None,
    )


def _load_registry():
    cfg_path = _config_file()
    cfg = _load_config(cfg_path)
    collab_root = Path(os.environ.get("COLLAB_DIR") or PLAYGROUND / "collab-logs").resolve()
    boards = {}
    if isinstance(cfg.get("boards"), dict) and cfg["boards"]:
        for name, entry in cfg["boards"].items():
            if not isinstance(entry, dict) or not valid_board(name) or "repo" not in entry:
                raise ValueError(f"board {name!r} needs a valid name and a repo path")
            repo = _configured_path(cfg_path, entry.get("repo"), PLAYGROUND)
            hl2_ws = repo.name == "hl2-rs" and repo != PLAYGROUND
            ws = _configured_path(cfg_path, entry.get("workspace"), repo.parent if hl2_ws else repo)
            boards[name] = _make_board(name, repo, ws, collab_root)
        default_name = cfg.get("default_board") or next(iter(boards))
        if default_name not in boards:
            raise ValueError(f"default board {default_name!r} is not registered")
    else:
        legacy_repo = PLAYGROUND.parent / "hl2-rs"
        default_repo = legacy_repo if (legacy_repo / ".git").exists() else PLAYGROUND
        repo = _configured_path(cfg_path, cfg.get("repo"), default_repo)
        hl2_ws = repo.name == "hl2-rs" and repo != PLAYGROUND
        ws = _configured_path(cfg_path, cfg.get("workspace"), repo.parent if hl2_ws else repo)
        name = cfg.get("board") or normalize_board_name(repo.name)
        boards[name] = _make_board(name, repo, ws, collab_root)
        default_name = name
    locations = [path_key(board.common_dir or board.repo) for board in boards.values()]
    if len(locations) != len(set(locations)):
        raise ValueError("register each Git repository under only one board")
    return cfg_path, cfg, collab_root, boards, default_name


config_path, config, COLLAB_ROOT, BOARDS, DEFAULT_BOARD = _load_registry()
HOST_DIR = COLLAB_ROOT / ".host"

# Module-level active board state (mutated via select_board / board_scope).
BOARD = DEFAULT_BOARD
REPO = BOARDS[BOARD].repo
ROOT = BOARDS[BOARD].workspace
COLLAB = BOARDS[BOARD].collab
STATE_DIR = BOARDS[BOARD].state_dir
RULES = BOARDS[BOARD].rules
WORKFLOWS_DIR = BOARDS[BOARD].workflows_dir
HL2_WORKSPACE = BOARDS[BOARD].hl2_workspace

SCOPE_ROOTS = []
CLAIM_ROOTS = []
CLAIM_EXEMPT = []
SHARED_SCRATCH = []
HARNESS_FILES = []
READ_ONLY = []


def _base_harness_files(repo, hl2_ws):
    files = [
        HARNESS,
        WATCHER,
        CONFIG,
        HOOK_BACKUPS,
        repo / ".git" / "hooks",
        repo / ".git" / "config",
        repo / ".git" / "config.worktree",
        repo / ".git" / "worktrees",
        repo / ".git" / "info",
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
    if hl2_ws:
        files.append(MISC_SCRIPTS / "validate.sh")
    return files


def select_board(board_or_name):
    global BOARD, REPO, ROOT, COLLAB, STATE_DIR, RULES, WORKFLOWS_DIR, HL2_WORKSPACE
    global SCOPE_ROOTS, CLAIM_ROOTS, CLAIM_EXEMPT, SHARED_SCRATCH, HARNESS_FILES, READ_ONLY
    board = BOARDS[board_or_name] if isinstance(board_or_name, str) else board_or_name
    BOARD = board.name
    REPO = board.repo
    ROOT = board.workspace
    COLLAB = board.collab
    STATE_DIR = board.state_dir
    RULES = board.rules
    WORKFLOWS_DIR = board.workflows_dir
    HL2_WORKSPACE = board.hl2_workspace

    SCOPE_ROOTS = [ROOT, REPO, PLAYGROUND]
    if HL2_WORKSPACE:
        SCOPE_ROOTS.append(HOME / ".codex" / "worktrees")
    CLAIM_ROOTS = [REPO] if len(BOARDS) > 1 else [REPO, PLAYGROUND]
    if len(BOARDS) > 1 and REPO == PLAYGROUND:
        CLAIM_ROOTS = [PLAYGROUND]
    if HL2_WORKSPACE:
        CLAIM_ROOTS.append(ROOT / "HL2Wiki")
        if PLAYGROUND not in CLAIM_ROOTS and len(BOARDS) == 1:
            CLAIM_ROOTS.append(PLAYGROUND)
    CLAIM_EXEMPT = [REPO / "artifacts", REPO / "target", REPO / ".git", PLAYGROUND / ".git"]
    SHARED_SCRATCH = [MISC_SCRIPTS / name for name in ("runner.sh", "runner.py")] if HL2_WORKSPACE else []
    HARNESS_FILES = _base_harness_files(REPO, HL2_WORKSPACE)
    if board.common_dir is not None:
        HARNESS_FILES.extend(board.common_dir / name for name in ("hooks", "config", "worktrees", "info"))
    READ_ONLY = [
        HOME / "Library/Application Support/Steam/steamapps/common/Half-Life 2",
        HOME / "Library/Application Support/CrossOver/Bottles/Steam/drive_c/Program Files (x86)/Steam/steamapps/common/Half-Life 2",
        HOME / "Library/Application Support/hl2-rs/installation.json",
    ] if HL2_WORKSPACE else []
    return board


@contextlib.contextmanager
def board_scope(board_or_name):
    prev = BOARDS.get(BOARD) or _make_board(BOARD, REPO, ROOT, COLLAB_ROOT)
    board = select_board(board_or_name)
    try:
        yield board
    finally:
        select_board(prev)


def checkout_for(path):
    """Return the nearest checkout and its registered board, if any."""
    place = Path(path).expanduser().resolve()
    for checkout in (place, *place.parents):
        marker = checkout / ".git"
        if not marker.exists():
            continue
        common = marker.resolve() if marker.is_dir() else _git_common_dir(checkout)
        key = path_key(common) if common else None
        return checkout, next((board for board in BOARDS.values()
                               if key and board.common_dir and path_key(board.common_dir) == key), None)
    return None, None


def resolve_board(explicit=None, cwd=None, paths=()):
    if explicit:
        if explicit not in BOARDS:
            raise ValueError(f"unknown board {explicit!r}; registered: {', '.join(sorted(BOARDS))}")
        return BOARDS[explicit]
    for path in (cwd, *paths):
        if path:
            _, board = checkout_for(path)
            if board is not None:
                return board
    return BOARDS[DEFAULT_BOARD]


def claim_path(path):
    """Map a linked worktree path to the same claim key as the primary checkout."""
    real = Path(path).expanduser().resolve()
    checkout, board = checkout_for(real)
    if board is not None and board.name == BOARD:
        return board.repo / real.relative_to(checkout)
    return real


def shell_identity():
    """Recognize native session markers, as (platform, session ID). Attribution only: a mismatch
    with the declared AGENT is warned about, never refused."""
    if "COLLAB_OPENCODE_SESSION" in os.environ:
        return "opencode", os.environ["COLLAB_OPENCODE_SESSION"]
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_TOOL_CALL_ID"):
        return "codex", os.environ.get("CODEX_THREAD_ID", "")
    if os.environ.get("CLAUDECODE"):
        # Claude Code sets CLAUDE_CODE_SESSION_ID in Bash and hook subprocesses; it equals the
        # hook payload's session_id, so no hook has to export COLLAB_SESSION first.
        return "claude", os.environ.get("COLLAB_SESSION") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if any(key.startswith(("ANTIGRAVITY", "AGY_")) for key in os.environ):
        return "antigravity", os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or os.environ.get("AGY_CONVERSATION_ID", "")
    if os.environ.get("COLLAB_AGENT") or os.environ.get("COLLAB_SESSION"):
        return platform_of(os.environ.get("COLLAB_AGENT")), ""
    return None


def reload_registry():
    global config_path, config, COLLAB_ROOT, HOST_DIR, BOARDS, DEFAULT_BOARD
    config_path, config, COLLAB_ROOT, BOARDS, DEFAULT_BOARD = _load_registry()
    HOST_DIR = COLLAB_ROOT / ".host"
    select_board(DEFAULT_BOARD)

select_board(DEFAULT_BOARD)

HARNESS_NAMES = {".claude/settings.json", ".claude/settings.local.json", ".codex/hooks.json",
                 ".codex/config.toml", ".agents/hooks.json", ".agent/hooks.json", "_agents/hooks.json"}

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
IDENTITY_VARS = re.compile(r"^(COLLAB_AGENT|COLLAB_SESSION|COLLAB_OPENCODE_SESSION|COLLAB_CONFIG|COLLAB_DIR|OWNER|CLAUDECODE|CLAUDE_CODE_\w+|CODEX_\w+|ANTIGRAVITY\w*|AGY_\w+)$")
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


def with_local_worker_guide(message):
    guide = PLAYGROUND / "local" / "local-worker.md"
    if guide.is_file():
        return f"{message}\nLocal LLM delegation guide: {guide.resolve()}"
    return message
