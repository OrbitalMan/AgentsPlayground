"""What the rules say about file writes and shell commands (git, gh, builds, kills, the harness).

Judgement over the state; the caller holds the state lock and passes the state in. Nothing here
refuses a call: each reason is advice that says which rule it applies and, where there is one, the
command that fixes it.
"""
import ast
import glob
import io
import os
import re
import shlex
import subprocess
import tokenize

import settings
import shell
import state as st

CLI = f"python3 {settings.CLI}"


def canon(path):
    path = os.path.realpath(os.path.expanduser(str(path)))
    if path.startswith("/System/Volumes/Data/"):
        path = path[len("/System/Volumes/Data"):]
    return path.casefold() if settings.CASE_FOLD else path


def under(path, root):
    path, root = canon(path), canon(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def short(path):
    return st.short(path)


def lead_name(state):
    return state["lead"] or "nobody"


def run(argv, cwd=None):
    try:
        result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


# Files ----------------------------------------------------------------------------------------

def is_harness(path):
    if any(under(path, h) for h in settings.HARNESS_FILES):
        return True
    folded = canon(path)
    return any(folded.endswith("/" + (n.casefold() if settings.CASE_FOLD else n)) for n in settings.HARNESS_NAMES)


def protected(path):
    """'read-only', 'harness', 'collab' or None: the classes every session respects anywhere."""
    if any(under(path, ro) for ro in settings.READ_ONLY):
        return "read-only"
    if is_harness(path):
        return "harness"
    if under(path, settings.COLLAB_ROOT) or under(path, settings.COLLAB):
        return "collab"
    return None


def check_write(state, agent, path, auto=True):
    """None when `agent` may write `path` now, else the reason. Claims an unclaimed file for the
    lead (rule 3.1: the lead assigns scopes, so its own writes need no ceremony)."""
    if path == "__dynamic__":
        return "a write target here is a variable or substitution; write to a literal path"
    kind = protected(path)
    if kind == "read-only":
        return "the installed game and installation.json are read-only (workspace AGENTS.md)"
    if kind == "harness":
        if state["lead"] != agent:
            return f"only the lead ({lead_name(state)}) changes the collab harness and hook configuration ({short(path)})"
        return None
    if kind == "collab":
        return check_collab_write(state, agent, path)
    _, board = settings.checkout_for(path)
    if board is not None and board.name != settings.BOARD:
        return f"{short(path)} belongs to board {board.name}; work from that board's checkout"
    path = settings.claim_path(path)
    if not any(under(path, root) for root in settings.CLAIM_ROOTS) or any(
            under(path, ex) for ex in settings.CLAIM_EXEMPT):
        return None
    owner = st.claim_owner(state, path)
    if owner == agent:
        return None
    if owner:
        return (f"{short(path)} is claimed by {owner} (rule 3.1, one writer per file); ask the lead "
                f"({lead_name(state)}) to reassign it")
    inside = [c for c, holder in state["claims"].items() if holder != agent and c.startswith(canon(path) + "/")]
    if inside:
        return f"{short(path)} holds files claimed by others ({', '.join(short(c) for c in inside[:3])}); name your files"
    if any(under(path, s) for s in settings.SHARED_SCRATCH) or state["lead"] == agent:
        if auto:
            state["claims"][canon(path)] = agent
        return None
    if state["lead"] is None:
        return f"{short(path)} is unassigned and there is no lead: take the lead first (AGENT={agent} ACTION=lead OP=take {CLI})"
    return (f"{short(path)} is not assigned to you (rule 3.1). Draft the change in your log, or ask the "
            f"lead to assign it: AGENT={state['lead']} ACTION=claim TO={agent} PATHS={short(path)} {CLI}")


def _owned_collab_artifact(rel, agent):
    parts = rel.split("/")
    if len(parts) >= 4 and parts[0] == "workflows" and settings.valid_workflow(parts[1]) and parts[2] == "artifacts":
        if parts[3] == agent:
            return True
    name = parts[-1] if (len(parts) == 3 and parts[0] == "workflows" and settings.valid_workflow(parts[1])) else rel
    if "/" not in name and name.startswith(agent + "-"):
        # Allow `<agent>-evidence.log`, but block `<platform>-<tag>-...` belonging to a sibling.
        if settings.platform_of(agent) == agent:
            rest = name[len(agent) + 1:]
            if re.match(r"^[a-z0-9]{1,20}-", rest):
                return False
        return True
    return False


def check_collab_write(state, agent, path):
    if not under(path, settings.COLLAB):
        return f"cannot write outside the active board's collab directory ({short(path)})"
    if canon(path) == canon(settings.RULES):
        return None if state["lead"] == agent else f"only the lead ({lead_name(state)}) edits RULES.md (rule 2.1)"
    rel = os.path.relpath(canon(path), canon(settings.COLLAB)).replace(os.sep, "/")
    if rel.startswith(".state") or rel == ".":
        return f"the collab state changes only through the CLI: AGENT={agent} ACTION=status {CLI}"
    if st.LOG_NAME.match(os.path.basename(rel)):
        return (f"collab logs are appended only by the CLI (rule 2.1): AGENT={agent} ACTION=post "
                f"KIND=STATUS SUBJECT='...' {CLI} <<'EOF' (body) EOF")
    if _owned_collab_artifact(rel, agent):
        return None
    return f"your artifacts in the collab folder live under workflows/<wf>/artifacts/{agent}/ or start with '{agent}-' (rule 2.1); {rel} is not yours"


# Shell ----------------------------------------------------------------------------------------

SENSITIVE = re.compile(r"\bgit\b|\bgh\b|cargo|rustc|kill|hl2|bevy|python|perl|ruby|node|osascript|"
                       r"collab-logs|agent-collab|AgentsPlayground|\.claude|\.codex|\.gemini|Half-Life|OWNER|COLLAB|"
                       r"launch|replays|validate|>|\btee\b|\bsed\b|\bcp\b|\bmv\b|\brm\b|\bln\b", re.I)


class Context:
    """One shell call: the state, the agent, notes for the agent and per-call caches."""

    def __init__(self, state, agent, command, in_scope):
        self.state, self.agent, self.command, self.in_scope = state, agent, command, in_scope
        self.notes, self.cache, self.links = [], {}, {}
        self.heads = {}  # commit heads to record once the whole call is judged

    def cached(self, key, compute):
        if key not in self.cache:
            self.cache[key] = compute()
        return self.cache[key]


def judge_shell(state, agent, command, cwd, notes, in_scope=True, heads=None):
    """The rules this command touches, as advice; the call runs either way. heads: the outer
    call's pending commit heads, when this judges a nested command (a git `!` alias); only the
    outermost call records them."""
    ctx = Context(state, agent, command, in_scope)
    if heads is not None:
        ctx.heads = heads
    try:
        segments = shell.parse(command, cwd)
    except shell.Unparsed as error:
        if in_scope or mentions_protected(command):
            return [f"the collab hook cannot read this command ({error}); write it as plain commands"]
        return []
    if not in_scope:
        in_scope = any(segment_in_scope(s) for s in segments) or mentions_protected(command)
        ctx.in_scope = in_scope
    reasons = []
    for segment in segments:
        reasons += judge_segment(ctx, segment)
    gated = [g for g in (gated_segment(ctx, s) for s in segments) if g]
    if gated and in_scope:
        reasons += judge_slot(ctx, gated, segments)
    if heads is None and ctx.heads:
        # Advised calls run too, so their commits are recorded for the announcement reminder.
        state["heads"].setdefault(agent, {}).update(ctx.heads)
    notes += ctx.notes
    return list(dict.fromkeys(reasons))


def reaches_scope(command, cwd):
    """Whether a command run outside the scope roots acts on them or names a protected path."""
    if mentions_protected(command):
        return True
    try:
        return any(segment_in_scope(s) for s in shell.parse(command, cwd))
    except shell.Unparsed:
        return False


def segment_in_scope(seg):
    paths = [seg.cwd] + seg.writes + seg.reads + [shell.resolve(a, seg.cwd) for a in seg.argv[1:] if "/" in a]
    return any(p != "__dynamic__" and any(under(p, r) for r in settings.SCOPE_ROOTS) for p in paths)


def mentions_protected(command):
    expanded = os.path.expandvars(re.sub(r"(^|[\s=:'\"])~(?=/|\s|$)", r"\1" + str(settings.HOME), command))
    lowered = expanded.casefold()
    roots = [settings.ROOT, settings.HOME / ".claude", settings.HOME / ".codex", settings.HOME / ".gemini",
             settings.HOME / ".gitconfig", "half-life 2", "installation.json", "hl2-bevy"]
    return any(str(r).casefold() in lowered for r in roots)


def judge_segment(ctx, seg):
    reasons = []
    if seg.opaque and ctx.in_scope:
        reasons.append(f"the collab hook cannot see what runs here ({seg.opaque}); write the command out plainly")
    reasons += identity_vars(seg)
    for target in seg.writes + write_targets(ctx, seg):
        for path in expand_path(target, seg):
            path = ctx.links.get(canon(path), path)
            reason = check_write(ctx.state, ctx.agent, path)
            if reason:
                reasons.append(reason)
    if not seg.argv:
        if ctx.in_scope and any(n.startswith("GIT_") or n in ("HOME", "XDG_CONFIG_HOME") for n in seg.env):
            reasons.append("agents never set GIT_* or HOME here: they change what git runs and which hooks apply")
        return reasons
    prog = seg.prog
    if ctx.in_scope:
        reasons += fail_closed(seg)
    if prog == "git":
        reasons += judge_git(ctx, seg)
    elif prog == "gh":
        reasons += judge_gh(seg)
    elif prog in ("pkill", "killall", "kill", "osascript"):
        reasons += judge_kill(ctx, seg)
    elif prog.startswith("python"):
        reasons += judge_python(ctx, seg)
    elif prog in ("perl", "ruby", "node", "awk", "gawk", "nawk", "php", "lua", "Rscript", "deno", "bun"):
        reasons += judge_inline_program(seg)
    elif prog in ("export", "declare", "typeset", "unset", "readonly", "local"):
        names = [a.split("=", 1)[0] for a in seg.argv[1:] if not a.startswith("-")]
        if any(settings.IDENTITY_VARS.match(n) for n in names):
            reasons.append("agents never set or clear the identity variables (COLLAB_AGENT, CLAUDECODE, CODEX_*, OWNER)")
        if ctx.in_scope and any(n.startswith("GIT_") or n in ("HOME", "XDG_CONFIG_HOME") for n in names):
            reasons.append("agents never export GIT_* or HOME here: they change what git runs and which hooks apply")
    if prog in shell.SHELLS or prog in ("source", ".") or prog.startswith("python") or "/" in seg.argv[0]:
        reasons += judge_harness_script(ctx, seg, script_of(seg))
    return reasons


def fail_closed(seg):
    """Constructs an honest agent never needs and the checker cannot follow."""
    prog, args = seg.prog, seg.argv[1:]
    if prog == "set" and any(a in ("-a", "-o") or (a.startswith("-") and "a" in a[1:]) for a in args) and (
            "-a" in args or "allexport" in args or any(re.match(r"^-[A-Za-z]*a", a) for a in args)):
        return ["set -a / set -o allexport is not used here (it exports every later assignment)"]
    if prog == "hash" and "-p" in args:
        return ["hash -p renames commands; not used here"]
    if seg.args_from_stdin and (prog in ("git", "gh", "kill", "pkill", "killall", "rm", "mv", "cp", "tee", "sed")
                                or prog in shell.SHELLS or prog.startswith("python")):
        return [f"xargs feeding {prog}: the checker cannot see its arguments; give them literally"]
    if prog == "gh":
        first = next((k for k, a in enumerate(seg.argv[1:], 1) if not a.startswith("-")), None)
        if first and (seg.dynamic[first] or seg.braces[first] or seg.globs[first]):
            return ["the gh subcommand is a variable, brace or glob; write it out"]
    return []


def identity_vars(seg):
    names = list(seg.env) + seg.unset
    if seg.env_cleared or any(settings.IDENTITY_VARS.match(n) for n in names):
        return ["agents never set, clear or reset the identity variables (COLLAB_AGENT, CLAUDECODE, CODEX_*, OWNER, env -i)"]
    return []


def judge_python(ctx, seg):
    args = seg.argv[1:]
    inline = any(re.match(r"^-[A-Za-z]*c", a) for a in args if not a.startswith("--"))
    script = shell.script_arg(seg.argv)
    module = shell.python_module(seg.argv)
    if inline or script in ("-", "/dev/stdin") or (script or "").startswith("/dev/fd/"):
        return ["no inline Python (workspace AGENTS.md): write a script in AgentsPlayground/misc_scripts/ and run it"]
    if not script and not module and seg.stdin_kind in ("pipe", "herestring", "heredoc"):
        return ["no inline Python (workspace AGENTS.md): write a script in AgentsPlayground/misc_scripts/ and run it"]
    return []


def judge_inline_program(seg):
    """perl -e, awk '...', node -e: fine for reading text; not for writing files or running commands."""
    args = seg.argv[1:]
    programs = []
    if seg.prog in ("awk", "gawk", "nawk"):
        plain = [a for a in args if not a.startswith("-")]
        programs = plain[:1] if not any(a == "-f" for a in args) else []
    else:
        programs = [args[i + 1] for i, a in enumerate(args[:-1]) if re.match(r"^-[A-Za-z]*[eE]$", a)]
        if seg.prog == "perl" and any(re.match(r"^-[^-]*i", a) for a in args):
            return []  # judged as an in-place edit by write_targets
    risky = re.compile(r"\bsystem\b|\bexec\b|\bopen\b|\bunlink\b|\brename\b|`|\|\s*\"|>\s*\"|>>|"
                       r"child_process|writeFile|File\.write|IO\.write|print\s*>|printf[^;]*>")
    if any(risky.search(p) for p in programs):
        return [f"inline {seg.prog} that writes files or runs commands: put it in a script in AgentsPlayground/misc_scripts/"]
    return []


def script_of(seg):
    if not seg.argv:
        return None
    prog = seg.prog
    script = None
    if prog in ("source", "."):
        script = seg.argv[1] if len(seg.argv) > 1 else None
    elif prog in shell.SHELLS or prog.startswith("python"):
        script = shell.script_arg(seg.argv)
        if not script and prog.startswith("python"):
            module = shell.python_module(seg.argv)
            if module:
                return module_file(module, seg)
        if not script and seg.stdin_kind == "file" and seg.reads:
            return seg.reads[0]
    elif "/" in seg.argv[0] or seg.argv[0].endswith((".sh", ".py")):
        script = seg.argv[0]
    return shell.resolve(script, seg.cwd) if script else None


def module_file(module, seg):
    rel = module.replace(".", "/")
    roots = [seg.cwd] + [p for p in seg.env.get("PYTHONPATH", "").split(":") if p]
    for root in roots:
        for candidate in (rel + ".py", rel + "/__main__.py", rel + "/__init__.py"):
            path = shell.resolve(candidate, shell.resolve(root, seg.cwd))
            if os.path.isfile(path):
                return path
    return None


def judge_harness_script(ctx, seg, script):
    if re.search(r"\bOWNER=", ctx.command):
        return ["OWNER is for Stan's own terminal"]
    if not script:
        return []
    if canon(script) in (canon(settings.CLI), canon(settings.WATCHER)):
        requested = seg.env.get("BOARD") or os.environ.get("BOARD")
        target = settings.resolve_board(cwd=seg.cwd)
        if (requested or target.name) != settings.BOARD:
            return [f"run collaboration commands on the active board ({settings.BOARD})"]
    if canon(script) == canon(settings.CLI):
        if seg.env.get("AGENT") != ctx.agent:
            return [f"run the collab CLI as yourself: AGENT={ctx.agent} ACTION=... {CLI}"]
        return []
    if canon(script) == canon(settings.WATCHER):
        if seg.env.get("AGENT") != ctx.agent:
            return [f"run your own watcher: AGENT={ctx.agent} bash {settings.WATCHER}"]
        return []
    if canon(script) == canon(settings.HARNESS / "stamp.py"):
        if settings.HL2_WORKSPACE:
            return ["validation stamps come only from AgentsPlayground/misc_scripts/validate.sh"]
        _, board = settings.checkout_for(seg.cwd)
        return [] if board and board.name == settings.BOARD else ["validate from the active board's checkout"]
    if under(script, settings.HARNESS) and not os.path.basename(script).startswith("test_"):
        if ctx.state["lead"] != ctx.agent:
            return [f"only the lead runs the collab harness scripts directly; use the CLI ({CLI})"]
    return []


def write_targets(ctx, seg):
    """Files a simple command writes or deletes, from its arguments."""
    prog, args = seg.prog, seg.argv[1:]
    plain = [a for a, d in zip(args, seg.dynamic[1:]) if not a.startswith("-") or a == "-"]
    if any(seg.dynamic[1:]) and prog in ("tee", "cp", "mv", "rm", "touch", "ln", "install", "rsync", "dd", "truncate"):
        return ["__dynamic__"]
    out = []
    if prog == "tee":
        out = plain
    elif prog in ("sed", "gsed"):
        out = sed_targets(args)
    elif prog == "perl" and any(re.match(r"^-[^-]*i", a) for a in args):
        out = perl_files(args)
    elif prog in ("cp", "install", "rsync", "ditto", "ln", "mv"):
        out = copy_targets(ctx, seg, prog, args)
    elif prog in ("rm", "rmdir", "unlink", "touch", "mkdir", "truncate", "shred", "trash", "srm"):
        out = plain
        ancestors = [shell.resolve(p, seg.cwd) for p in plain if os.path.isdir(shell.resolve(p, seg.cwd))]
        out += [hit for d in ancestors for hit in covered(ctx, d)]
    elif prog in ("chmod", "chflags", "chown", "xattr"):
        out = [a for a in args if os.path.exists(shell.resolve(a, seg.cwd))]
    elif prog in ("flock", "lockf"):
        out = plain[:1]
    elif prog == "dd":
        out = [a[3:] for a in args if a.startswith("of=")]
    elif prog in ("curl", "wget"):
        out = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-o", "-O", "--output", "--output-document")]
        out += [a.split("=", 1)[1] for a in args if a.startswith(("--output=", "--output-document="))]
    elif prog == "sort":
        out = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-o"] + [a[9:] for a in args if a.startswith("--output=")]
    elif prog == "find":
        out = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-fprint", "-fprint0", "-fprintf", "-fls")]
        if "-delete" in args:
            out += [a for a in plain[:1]]
    elif prog in ("patch",):
        out = patch_targets(seg, plain)
    elif prog in ("apply_patch", "applypatch"):
        out = [p for p in patch_header_paths(seg.stdin or " ".join(args))]
    elif prog in ("tar", "bsdtar") and any(re.match(r"^-?[A-Za-z]*x", a) for a in args if not a.startswith("--")):
        target = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-C", "--directory")), ".")
        out = [target]
    elif prog in ("unzip",):
        target = next((args[i + 1] for i, a in enumerate(args[:-1]) if a == "-d"), ".")
        out = [target]
    return [shell.resolve(p, seg.cwd) for p in out if p]


def sed_targets(args):
    in_place = any(a.startswith("--in-place") or re.match(r"^-[^-]*[iI]", a) for a in args)
    files, scripts, i = [], [], 0
    explicit = any(a in ("-e", "-f") or a.startswith("--expression") for a in args)
    while i < len(args):
        a = args[i]
        if a in ("-e", "-f", "--expression", "--file"):
            if a in ("-e", "--expression") and i + 1 < len(args):
                scripts.append(args[i + 1])
            i += 2
            continue
        if a == "-i" and i + 1 < len(args) and (args[i + 1] == "" or args[i + 1].startswith(".")):
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        if not explicit and not scripts:
            scripts.append(a)
        else:
            files.append(a)
        i += 1
    out = files if in_place else []
    for script in scripts:
        out += re.findall(r"(?:^|[;\n}])\s*[wW]\s+(\S+)", script)
        out += [m[1] for m in re.findall(r"s(.)(?:(?!\1).)*\1(?:(?!\1).)*\1[gpiIme0-9]*w\s*(\S+)", script)]
    return [p for p in out if isinstance(p, str)]


def perl_files(args):
    files, i, code_seen = [], 0, False
    while i < len(args):
        a = args[i]
        if re.match(r"^-[A-Za-z]*[eE]$", a):
            i += 2
            code_seen = True
            continue
        if a.startswith("-"):
            i += 1
            continue
        if not code_seen:
            code_seen = True
        else:
            files.append(a)
        i += 1
    return files


def copy_targets(ctx, seg, prog, args):
    plain = [a for a in args if not a.startswith("-")]
    target_dir = next((a.split("=", 1)[1] for a in args if a.startswith("--target-directory=")), None)
    if target_dir:
        args = ["-t", target_dir] + [a for a in args if not a.startswith("--target-directory=")]
        plain = [a for a in args if not a.startswith("-")]
    if "-t" in args and args.index("-t") + 1 < len(args):
        dest = args[args.index("-t") + 1]
        sources = [p for p in plain if p != dest]
    else:
        if not plain:
            return []
        dest, sources = plain[-1], plain[:-1]
    out = []
    dest_path = shell.resolve(dest, seg.cwd)
    if os.path.isdir(dest_path) or dest.endswith("/"):
        out += [os.path.join(dest, os.path.basename(s.rstrip("/"))) for s in sources] or [dest]
    else:
        out.append(dest)
    if prog == "mv":
        out += sources
        out += [hit for s in sources if os.path.isdir(shell.resolve(s, seg.cwd)) for hit in covered(ctx, shell.resolve(s, seg.cwd))]
    if prog == "ln":
        for source in sources or ([plain[0]] if plain else []):
            source_path = shell.resolve(source, seg.cwd)
            ctx.links[canon(dest_path)] = source_path
            out.append(source_path)  # a link to a file is a way to write it
    return out


def covered(ctx, folder):
    """Protected paths and other agents' claims inside `folder` (deleting or moving the folder writes them)."""
    roots = [settings.COLLAB_ROOT, settings.COLLAB, settings.HARNESS, settings.CONFIG, settings.HOOK_BACKUPS] + \
        list(settings.READ_ONLY) + [settings.REPO / ".git" / "hooks"]
    hits = [str(r) for r in roots if under(r, folder) and canon(r) != canon(folder)]
    hits += [c for c, holder in ctx.state["claims"].items() if holder != ctx.agent and under(c, folder) and canon(c) != canon(folder)]
    return hits


def patch_targets(seg, plain):
    args = seg.argv[1:]
    given = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-i"] + [a.split("=", 1)[1] for a in args if a.startswith("--input=")]
    if given:
        try:
            with open(shell.resolve(given[0], seg.cwd), errors="replace") as handle:
                return diff_paths(handle.read(1024 * 1024)) or ["__dynamic__"]
        except OSError:
            return ["__dynamic__"]
    if plain:
        return plain[:1]
    text = ""
    if seg.stdin_kind in ("heredoc", "herestring"):
        text = seg.stdin or ""
    elif seg.reads:
        try:
            with open(seg.reads[0], errors="replace") as handle:
                text = handle.read(1024 * 1024)
        except OSError:
            return ["__dynamic__"]
    paths = diff_paths(text)
    return paths or ["__dynamic__"]


def diff_paths(text):
    out = []
    for m in re.finditer(r"^(?:\+\+\+|---) (?:[ab]/)?(\S+)", text, re.M):
        if m.group(1) != "/dev/null":
            out.append(m.group(1))
    return list(dict.fromkeys(out))


PATCH_HEADER = re.compile(r"^\*\*\*\s*(?:Update|Add|Delete)\s+File:\s*(.+?)\s*$|^\*\*\*\s*Move\s+to:\s*(.+?)\s*$",
                          re.M | re.I)


def patch_header_paths(text):
    return [p.strip() for pair in PATCH_HEADER.findall(text or "") for p in pair if p.strip()]


def expand_path(target, seg):
    if target == "__dynamic__":
        return [target]
    out = []
    for path in shell.expand_braces(target):
        if any(ch in path for ch in "*?["):
            out += glob.glob(path) or [path]
        else:
            out.append(path)
    return out


# Kills ----------------------------------------------------------------------------------------

def judge_kill(ctx, seg):
    prog, args = seg.prog, seg.argv[1:]
    text = ctx.command
    hit = re.compile(r"hl2-bevy|hl2rs|\bbevy\b", re.I)
    if prog == "osascript":
        joined = " ".join(args)
        if re.search(r"\b(quit|kill)\b", joined, re.I) and hit.search(joined):
            return ["never stop Stan's running game (rule 3.2)"]
        return []
    if any(hit.search(a) for a in args):
        return ["never stop Stan's running game (rule 3.2)"]
    if prog == "pkill":
        pattern_args = [a for a in args if not re.match(r"^-(\d+|SIG\w+|[A-Z]+)$", a) and a not in ("-signal",)]
        matched = run(["pgrep", "-l"] + pattern_args) or ""
        if hit.search(matched):
            return ["that pattern matches the running game; never stop Stan's running game (rule 3.2)"]
        return []
    if prog == "killall":
        regex = "-m" in args
        names = [a for a in args if not a.startswith("-")]
        procs = run(["ps", "-axo", "comm="]) or ""
        for comm in procs.splitlines():
            base = os.path.basename(comm.strip())
            for name in names:
                try:
                    match = re.search(name, base) if regex else base == name
                except re.error:
                    match = False
                if match and hit.search(base):
                    return ["that name matches the running game; never stop Stan's running game (rule 3.2)"]
        return []
    if prog == "kill" and args[:1] in (["-0"], ["-s"]) and (args[:1] == ["-0"] or args[1:2] == ["0"]):
        return []
    pids = [a for a in args if a.isdigit()]
    for pid in pids:
        comm = run(["ps", "-o", "comm=", "-p", pid])
        if comm and hit.search(comm):
            return [f"process {pid} is the game ({os.path.basename(comm)}); never stop Stan's running game (rule 3.2)"]
    indirect = any(seg.dynamic[1:]) or seg.args_from_stdin or not pids or any(a.startswith("%") for a in args)
    if indirect and re.search(r"hl2-bevy|\bbevy\b|\bpgrep\b|\bpidof\b|\blsof\b", text, re.I):
        return ["kill with process ids from a lookup: give the ids literally, and never the game's (rule 3.2)"]
    return []


# Git ------------------------------------------------------------------------------------------

GIT_BUILTINS = set("""add am annotate apply archive bisect blame branch bundle cat-file check-attr
check-ignore check-mailmap checkout checkout-index cherry cherry-pick citool clean clone commit
commit-graph commit-tree config count-objects credential describe diff diff-files diff-index
diff-tree difftool fast-export fast-import fetch fetch-pack filter-branch fmt-merge-msg
for-each-ref for-each-repo format-patch fsck gc get-tar-commit-id grep gui hash-object help
index-pack init instaweb interpret-trailers log ls-files ls-remote ls-tree mailinfo mailsplit
maintenance merge merge-base merge-file merge-index merge-tree mergetool mktag mktree multi-pack-index
mv name-rev notes pack-objects pack-redundant pack-refs patch-id prune prune-packed pull push
range-diff read-tree rebase receive-pack reflog remote repack replace request-pull rerere reset
restore rev-list rev-parse revert rm send-email send-pack shortlog show show-branch show-index
show-ref sparse-checkout stash status stripspace submodule subtree switch symbolic-ref tag
unpack-file unpack-objects update-index update-ref update-server-info upload-archive upload-pack
var verify-commit verify-pack verify-tag version whatchanged worktree write-tree lfs""".split())
COMMITTING = {"commit", "merge", "cherry-pick", "revert", "am", "rebase", "pull"}


def long_opt(arg, full, minimum=4):
    """True when `arg` is `full` or a prefix git would accept for it (`--no-verif`)."""
    if not arg.startswith("--"):
        return False
    name = arg.split("=", 1)[0]
    return name == full or (len(name) >= minimum and full.startswith(name))


def any_long(args, *fulls):
    return any(long_opt(a, f) for a in args for f in fulls)


def safe_git_key(key):
    key = key.casefold()
    return any(key == s or (s.endswith(".") and key.startswith(s)) for s in settings.GIT_SAFE_CONFIG)


def judge_git(ctx, seg, depth=0):
    args, gcwd, reasons, git_dir = seg.argv[1:], seg.cwd, [], seg.env.get("GIT_DIR")
    for name in seg.env:
        if name.startswith("GIT_CONFIG") or name in ("HOME", "XDG_CONFIG_HOME", "GIT_EXEC_PATH", "PREFIX"):
            reasons.append(f"git with {name} set can change hooks, aliases and programs; agents don't set it here")
    i, globals_ = 0, []
    while i < len(args):
        a = args[i]
        if a == "-C" and i + 1 < len(args):
            gcwd = shell.resolve(args[i + 1], gcwd)
            i += 2
        elif a == "-c" and i + 1 < len(args):
            key = args[i + 1].split("=", 1)[0]
            if not safe_git_key(key):
                reasons.append(f"git -c {key} can run programs or skip hooks; agents use only harmless -c settings")
            globals_ += [a, args[i + 1]]
            i += 2
        elif a.startswith("--config-env"):
            reasons.append("git --config-env can set hooks and aliases; agents don't use it")
            i += 1 if "=" in a else 2
        elif a.split("=", 1)[0] in ("--git-dir", "--work-tree", "--namespace", "--super-prefix", "--exec-path"):
            value = a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else "")
            if a.startswith("--git-dir"):
                git_dir = value
            if a.startswith("--exec-path") and ("=" in a or i + 1 < len(args)):
                reasons.append("git --exec-path swaps the git programs; agents don't use it")
            i += 1 if ("=" in a or a == "--exec-path") else 2
        elif a.startswith("-"):
            i += 1
        else:
            break
    sub, rest = (args[i], args[i + 1:]) if i < len(args) else (None, [])
    if sub is None:
        return reasons
    in_scope = ctx.in_scope or any(under(p, r) for p in (gcwd, git_dir or gcwd) for r in settings.SCOPE_ROOTS)
    if in_scope and (sub in ("push", "send-pack", "http-push") or sub.startswith("remote-") or (sub == "subtree" and "push" in rest)):
        return reasons + rule_push(ctx, rest, gcwd, True, globals_)
    if in_scope:
        reasons += git_exec_channels(seg, sub, rest)
    word = slice(1 + i, 2 + i)
    if True in (seg.dynamic[word] + seg.braces[word] + seg.globs[word]):
        return reasons + ["the git subcommand is a variable, brace or glob; write it out"] if ctx.in_scope else reasons
    repo = git_repo(ctx, gcwd, git_dir, seg.cwd_known)
    if repo is None:
        return reasons
    shared = repo == "shared"
    _, board = settings.checkout_for(shell.resolve(git_dir, gcwd) if git_dir else gcwd)
    if board is not None and board.name != settings.BOARD and sub not in GIT_READ:
        return reasons + [f"git {sub} targets board {board.name}; work from that board's checkout"]
    if sub not in GIT_BUILTINS and depth < 3:
        alias = ctx.cached(("alias", gcwd, sub), lambda: run(["git", "config", "--get", f"alias.{sub}"],
                                                             cwd=existing_dir(gcwd)))
        if alias:
            if alias.startswith("!"):
                return reasons + judge_shell(ctx.state, ctx.agent, alias[1:] + " " + " ".join(shlex.quote(r) for r in rest),
                                             gcwd, ctx.notes, ctx.in_scope, heads=ctx.heads)
            try:
                expanded = shlex.split(alias)
            except ValueError:
                return reasons + [f"git alias {sub} could not be read"]
            inner = shell.Segment(argv=["git", *globals_, *expanded, *rest], cwd=gcwd,
                                  dynamic=[False] * (1 + len(globals_) + len(expanded) + len(rest)))
            return reasons + judge_git(ctx, inner, depth + 1)
    for k, a in enumerate(rest):
        target = a.split("=", 1)[1] if a.startswith("--output=") else (
            rest[k + 1] if a in ("--output", "-o") and sub in ("diff", "format-patch", "log", "show") and k + 1 < len(rest) else None)
        if target:
            reason = check_write(ctx.state, ctx.agent, shell.resolve(target, gcwd))
            if reason:
                reasons.append(reason)
    if any_long(rest, "--no-verify") or (sub in ("merge", "am", "commit") and "n" in short_flags(rest, "mFcCtSsX")
                                        and sub == "commit"):
        reasons.append(f"git {sub} --no-verify skips the hooks (rule 4.1)")
    if shared and ctx.state["lead"] != ctx.agent and sub not in HELPER_GIT and sub in GIT_BUILTINS:
        reasons.append(f"git {sub} in the shared checkout is the lead's (rule 1.1); helpers use their own worktree (rule 4.4)")
    rule = GIT_RULES.get(sub)
    if rule:
        reasons += rule(ctx, rest, gcwd, shared, globals_)
    if sub in COMMITTING and not reasons:
        top = run(["git", "rev-parse", "--show-toplevel"], cwd=existing_dir(gcwd))
        head = run(["git", "rev-parse", "HEAD"], cwd=existing_dir(gcwd))
        if top and head:
            ctx.heads[top] = head
    return reasons


HELPER_GIT = {"status", "log", "diff", "show", "rev-parse", "ls-files", "blame", "rev-list", "cat-file",
              "describe", "shortlog", "ls-tree", "grep", "for-each-ref", "show-ref", "merge-base", "name-rev",
              "check-ignore", "check-attr", "fetch", "branch", "add", "commit", "rm", "mv", "restore", "stash",
              "worktree", "remote", "config", "reflog", "format-patch", "range-diff", "whatchanged", "var",
              "version", "help", "apply", "tag", "notes", "diff-tree", "diff-index", "diff-files", "ls-remote",
              "count-objects", "fsck", "gc", "maintenance", "verify-commit", "verify-tag", "annotate", "archive"}
EXEC_ENV = {"GIT_PAGER", "PAGER", "GIT_EDITOR", "EDITOR", "VISUAL", "GIT_SEQUENCE_EDITOR", "GIT_EXTERNAL_DIFF",
            "GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS", "SSH_ASKPASS", "GIT_PROXY_COMMAND", "GIT_EXEC_PATH",
            "LESSOPEN", "LESSCLOSE"}


def git_exec_channels(seg, sub, rest):
    """git options and helpers that run a command string the checker would not see."""
    reasons = [f"git with {n} set runs that program; agents don't set it here" for n in seg.env if n in EXEC_ENV]
    flags = {a.split("=", 1)[0] for a in rest}
    risky = {"rebase": ("-x", "--exec"), "difftool": ("-x", "--extcmd", "-t", "--tool"), "mergetool": ("-t", "--tool"),
             "grep": ("-O", "--open-files-in-pager"), "fetch": ("--upload-pack",), "ls-remote": ("--upload-pack", "-u"),
             "clone": ("--upload-pack", "-u", "--template"), "pull": ("--upload-pack",), "archive": ("--exec",),
             "submodule": ("foreach",), "bisect": ("run",), "filter-branch": tuple(), "filter-repo": tuple()}
    if sub in risky:
        names = risky[sub]
        if not names or any(f in flags or any(a.startswith(f) and f.startswith("-") and len(f) == 2 for a in rest) or f in rest
                            for f in names):
            reasons.append(f"git {sub} with a command option runs commands the checker cannot see; run them directly")
    if any(a.startswith("-O") for a in rest) and sub == "grep":
        reasons.append("git grep -O runs a pager command; not used here")
    return list(dict.fromkeys(reasons))


def existing_dir(path):
    while path and not os.path.isdir(path):
        path = os.path.dirname(path)
    return path or None


def git_repo(ctx, gcwd, git_dir, known):
    """'shared' for the shared hl2-rs checkout, 'worktree' for another checkout of it or an unknown
    place in scope, None for other repositories."""
    def compute():
        base = ["git"] + (["--git-dir", shell.resolve(git_dir, gcwd)] if git_dir else [])
        probe = existing_dir(gcwd)
        common = run(base + ["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=probe)
        top = run(base + ["rev-parse", "--show-toplevel"], cwd=probe)
        return common, top
    common, top = ctx.cached(("repo", gcwd, git_dir), compute)
    in_scope = any(under(gcwd, r) for r in settings.SCOPE_ROOTS) or (git_dir and any(
        under(shell.resolve(git_dir, gcwd), r) for r in settings.SCOPE_ROOTS))
    if not known:
        return "shared" if ctx.in_scope else None
    if common is None:
        return "worktree" if in_scope else None
    if canon(common) != canon(settings.BOARDS[settings.BOARD].common_dir or settings.REPO / ".git"):
        return "worktree" if in_scope else None
    return "shared" if top and canon(top) == canon(settings.REPO) else "worktree"


def rule_push(ctx, rest, gcwd, shared, globals_):
    return ["agents never push (Stan's decision, 2026-11-29); Stan pushes himself"]


def rule_subtree(ctx, rest, gcwd, shared, globals_):
    return rule_push(ctx, rest, gcwd, shared, globals_) if "push" in positionals(rest, {"-P", "--prefix", "-m"}) else []


def rule_config(ctx, rest, gcwd, shared, globals_):
    values = {"-f", "--file", "--blob", "-t", "--type", "--default", "--comment", "--value", "--fixed-value"}
    if any(a.split("=", 1)[0] in ("-f", "--file", "--blob") for a in rest) and not reads_config(rest):
        return ["git config --file writes a config file directly; agents don't"]
    if any(a in ("-e", "--edit") for a in rest) or (positionals(rest, values)[:1] == ["edit"]):
        return ["git config --edit opens the config; agents don't change git config"]
    if reads_config(rest):
        return []
    pos = positionals(rest, values)
    if pos and pos[0] in ("set", "unset", "rename-section", "remove-section"):
        pos = pos[1:]
    if len(pos) <= 1 and not any(a in ("--unset", "--unset-all", "--add", "--replace-all") for a in rest):
        return []
    key = pos[0] if pos else ""
    if safe_git_key(key):
        return []
    return [f"git config {key}: agents only set harmless display settings (hooks, aliases, includes and programs are Stan's)"]


def reads_config(rest):
    reading = {"--get", "--get-all", "--get-regexp", "-l", "--list", "--get-urlmatch", "--get-color",
               "--get-colorbool", "--show-origin", "--show-scope", "--name-only"}
    first = next((a for a in rest if not a.startswith("-")), None)
    return any(a.split("=", 1)[0] in reading for a in rest) or first in ("get", "list", "get-color", "get-colorbool")


def short_flags(rest, takes_value):
    out = set()
    for a in rest:
        if a == "--":
            break
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            for ch in a[1:]:
                out.add(ch)
                if ch in takes_value:
                    break
    return out


def positionals(rest, value_flags):
    out, i, after = [], 0, False
    while i < len(rest):
        a = rest[i]
        if after:
            out.append(a)
        elif a == "--":
            after = True
        elif a in value_flags:
            i += 1
        elif not a.startswith("-"):
            out.append(a)
        i += 1
    return out


def split_dashdash(rest, value_flags):
    if "--" not in rest:
        return positionals(rest, value_flags), None
    k = rest.index("--")
    return positionals(rest[:k], value_flags), rest[k + 1:]


COMMIT_VALUES = {"-m", "-F", "-c", "-C", "-t", "--author", "--date", "--cleanup", "--fixup",
                 "--squash", "--trailer", "--message", "--file", "--reuse-message", "--reedit-message",
                 "--template", "-S", "--gpg-sign"}


def rule_commit(ctx, rest, gcwd, shared, globals_):
    reasons = []
    flags = short_flags(rest, "mFcCtS")
    if "n" in flags or any_long(rest, "--no-verify"):
        reasons.append("git commit --no-verify / -n skips the commit hooks (rule 4.1)")
    if "a" in flags or any_long(rest, "--all"):
        reasons.append("git commit -a stages every changed file, other agents' too (rule 4.3); stage your files by name")
    if any_long(rest, "--pathspec-from-file", "--include", "--interactive", "--patch"):
        reasons.append("commit named paths only (no --pathspec-from-file, --include, --interactive)")
    reasons += path_owners(ctx, positionals(rest, COMMIT_VALUES), gcwd, shared)
    return reasons


def rule_add(ctx, rest, gcwd, shared, globals_):
    reasons = []
    flags = short_flags(rest, "")
    if flags & {"A", "u"} or any_long(rest, "--all", "--update", "--no-ignore-removal", "--pathspec-from-file"):
        reasons.append("git add -A / -u / --all stages other agents' files too (rule 4.3); add your files by name")
    specs = positionals(rest, {"--chmod"})
    for spec in specs:
        if spec in (".", "./", "*") or spec.startswith(":") or any(c in spec for c in "*?["):
            reasons.append(f"git add {spec} may stage other agents' files (rule 4.3); add your files by name")
    reasons += path_owners(ctx, [s for s in specs if not (s.startswith(":") or any(c in s for c in "*?["))],
                           gcwd, shared)
    return reasons


def path_owners(ctx, specs, gcwd, shared, tracked=False):
    if not shared:
        return []
    reasons = []
    for spec in specs:
        path = shell.resolve(spec, gcwd)
        targets = files_under(path, tracked) if os.path.isdir(path) else [path]
        for target in targets:
            reason = check_write(ctx.state, ctx.agent, target)
            if reason:
                reasons.append(reason)
                if len(reasons) > 5:
                    return reasons
    return reasons


def files_under(path, tracked):
    files = []
    out = run(["git", "status", "--porcelain", "-z", "--untracked-files=all", "--", path], cwd=settings.REPO)
    files += [str(settings.REPO / e[3:]) for e in (out or "").split("\0") if len(e) > 3]
    if tracked:
        listed = run(["git", "ls-files", "-z", "--", path], cwd=settings.REPO) or ""
        files += [str(settings.REPO / e) for e in listed.split("\0") if e]
    return list(dict.fromkeys(files))


def rule_stash(ctx, rest, gcwd, shared, globals_):
    if not shared:
        return []
    sub = rest[0] if rest and not rest[0].startswith("-") else "push"
    if sub in ("list", "show", "apply", "pop", "branch", "create", "store"):
        return []
    if sub == "clear":
        return ["git stash clear drops every agent's stashes"]
    if sub in ("push", "save") and "--" in rest:
        return path_owners(ctx, rest[rest.index("--") + 1:], gcwd, shared)
    return ["git stash takes every agent's uncommitted changes (rule 3.1); stash named paths: git stash push -- <your files>"]


def rule_reset(ctx, rest, gcwd, shared, globals_):
    if not shared:
        return []
    if any_long(rest, "--hard", "--merge", "--keep"):
        return ["git reset --hard discards other agents' work in the shared checkout (rule 3.1)"]
    before, after = split_dashdash(rest, {"--pathspec-from-file"})
    if after is not None or (before and all(os.path.exists(shell.resolve(p, gcwd)) for p in before)):
        return []  # unstaging paths
    if before and ctx.state["lead"] != ctx.agent:
        return ["moving the branch in the shared checkout is the lead's (rule 1.1)"]
    return []


def rule_checkout(ctx, rest, gcwd, shared, globals_):
    if not shared:
        return []
    values = {"-b", "-B", "--orphan", "--conflict", "--pathspec-from-file"}
    if "f" in short_flags(rest, "bB") or any_long(rest, "--force"):
        return ["git checkout -f discards other agents' uncommitted work in the shared checkout (rule 3.1)"]
    if any(a in ("-b", "-B", "--orphan", "--detach", "-") for a in rest):
        return rule_switch(ctx, rest, gcwd, shared, globals_)
    before, after = split_dashdash(rest, values)
    if after is not None:
        if before:
            return source_overwrite(ctx, after, gcwd)
        return path_owners(ctx, after, gcwd, shared)
    if not before:
        return []
    if os.path.exists(shell.resolve(before[0], gcwd)):
        return path_owners(ctx, before, gcwd, shared)
    if len(before) > 1:
        return source_overwrite(ctx, before[1:], gcwd)
    return rule_switch(ctx, rest, gcwd, shared, globals_)


def source_overwrite(ctx, paths, gcwd):
    if ctx.state["lead"] != ctx.agent:
        return ["restoring files from another revision in the shared checkout is the lead's (rule 1.1)"]
    return path_owners(ctx, paths or ["."], gcwd, True, tracked=True)


def rule_switch(ctx, rest, gcwd, shared, globals_):
    if shared and ctx.state["lead"] != ctx.agent:
        return ["switching branch in the shared checkout changes every agent's files; only the lead does it (rule 4.4: use your own worktree)"]
    return []


def rule_restore(ctx, rest, gcwd, shared, globals_):
    if not shared:
        return []
    staged_only = ("--staged" in rest or "-S" in rest) and not ("--worktree" in rest or "-W" in rest)
    if staged_only:
        return []
    paths = positionals(rest, {"-s", "--source", "--pathspec-from-file"})
    if any(a == "-s" or a.startswith("--source") or re.match(r"^-s.+", a) for a in rest):
        return source_overwrite(ctx, paths, gcwd)
    return path_owners(ctx, paths, gcwd, shared)


def rule_clean(ctx, rest, gcwd, shared, globals_):
    if shared and not ("n" in short_flags(rest, "e") or any_long(rest, "--dry-run")):
        return ["git clean deletes other agents' untracked files in the shared checkout (rule 3.1); use -n to look"]
    return []


def rule_lead_only(ctx, rest, gcwd, shared, globals_):
    if shared and ctx.state["lead"] != ctx.agent:
        return [f"only the lead ({lead_name(ctx.state)}) merges or rewrites the shared checkout (rule 1.1, 4.4)"]
    return []


def rule_symbolic_ref(ctx, rest, gcwd, shared, globals_):
    return rule_lead_only(ctx, rest, gcwd, shared, globals_) if len(positionals(rest, {"-m"})) >= 2 or "-d" in rest else []


def rule_branch(ctx, rest, gcwd, shared, globals_):
    if any(a in ("-f", "-M", "-C", "--force") or any_long([a], "--force") for a in rest):
        return rule_lead_only(ctx, rest, gcwd, shared, globals_)
    return []


def rule_rm_mv(ctx, rest, gcwd, shared, globals_):
    return path_owners(ctx, positionals(rest, {"--pathspec-from-file"}), gcwd, shared, tracked=True)


def rule_apply(ctx, rest, gcwd, shared, globals_):
    if not shared or any(any_long([a], f) for a in rest for f in ("--check", "--stat", "--numstat", "--summary")):
        return []
    files = positionals(rest, {"-p", "--directory", "--exclude", "--include", "-C"})
    paths = []
    for name in files:
        try:
            with open(shell.resolve(name, gcwd), errors="replace") as handle:
                paths += diff_paths(handle.read(1024 * 1024))
        except OSError:
            return rule_lead_only(ctx, rest, gcwd, shared, globals_)
    if not files:
        return rule_lead_only(ctx, rest, gcwd, shared, globals_)
    return path_owners(ctx, paths, gcwd, shared)


GIT_RULES = {"push": rule_push, "send-pack": rule_push, "subtree": rule_subtree, "config": rule_config,
             "commit": rule_commit, "add": rule_add, "stash": rule_stash, "reset": rule_reset,
             "checkout": rule_checkout, "switch": rule_switch, "restore": rule_restore, "clean": rule_clean,
             "merge": rule_lead_only, "rebase": rule_lead_only, "pull": rule_lead_only,
             "cherry-pick": rule_lead_only, "revert": rule_lead_only, "am": rule_lead_only,
             "update-ref": rule_lead_only, "read-tree": rule_lead_only, "checkout-index": rule_lead_only,
             "filter-branch": rule_lead_only, "replace": rule_lead_only, "symbolic-ref": rule_symbolic_ref,
             "branch": rule_branch, "rm": rule_rm_mv, "mv": rule_rm_mv, "apply": rule_apply}


def judge_gh(seg):
    args = seg.argv[1:]
    pos = positionals(args, {"-R", "--repo", "-X", "--method", "-f", "-F", "--field", "--raw-field",
                             "-H", "--header", "--input", "-q", "--jq", "-t", "--template"})
    push = "agents never push or open, merge or sync pull requests (Stan's decision, 2026-11-29)"
    if pos[:2] in (["pr", "create"], ["pr", "new"], ["pr", "merge"], ["repo", "sync"], ["alias", "set"]):
        return [push]
    if pos[:1] == ["api"]:
        method = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-X", "--method")), None)
        method = method or next((a.split("=", 1)[1] for a in args if a.startswith("--method=")), None)
        fields = any(a in ("-f", "-F", "--field", "--raw-field", "--input") for a in args)
        if (method and method.upper() != "GET") or fields:
            return [push]
    return []


# Build slot -----------------------------------------------------------------------------------

_SCRIPT_CACHE = {}


def gated_segment(ctx, seg):
    """A short description when the simple command builds, tests, launches or measures."""
    if not seg.argv:
        return None
    prog = seg.prog
    queries = {"--version", "-V", "--help", "-h", "-vV"}
    if prog in settings.SLOT_PROGRAMS or prog.startswith("cargo-"):
        return None if seg.argv[1:] and all(a in queries for a in seg.argv[1:]) else prog
    if prog in shell.SHELLS and any(a == "-n" for a in seg.argv[1:]):
        return None
    if prog == "open":
        for arg in seg.argv[1:]:
            if arg.startswith("-"):
                continue
            path = shell.resolve(arg, seg.cwd)
            if os.path.basename(arg) in settings.SLOT_PROGRAMS or settings.SLOT_MARKERS.search(arg) or (
                    os.path.isfile(path) and script_gated(path)):
                return f"open {arg}"
        return None
    if prog not in settings.DATA_PROGRAMS:
        for arg in seg.argv[1:]:
            if os.path.basename(arg) in settings.SLOT_PROGRAMS and not arg.startswith("-"):
                return f"{prog} … {arg}"
    script = script_of(seg)
    if script and script_gated(script):
        return short(script)
    return None


def code_text(path, text):
    """The text with comments and docstrings removed, so a mention in prose does not gate."""
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return text
        drop = set()
        for node in [tree] + [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]:
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
                    and isinstance(body[0].value.value, str):
                drop.update(range(body[0].lineno, body[0].end_lineno + 1))
        lines = [l for n, l in enumerate(text.splitlines(), 1) if n not in drop]
        try:
            out = []
            for tok in tokenize.generate_tokens(io.StringIO("\n".join(lines)).readline):
                if tok.type != tokenize.COMMENT:
                    out.append(tok.string)
            return " ".join(out)
        except (tokenize.TokenError, IndentationError):
            return "\n".join(lines)
    return "\n".join(re.sub(r"(^|\s)#.*$", "", l) for l in text.splitlines() if not l.lstrip().startswith("#"))


def script_gated(path, depth=0, seen=None):
    path = os.path.realpath(path)
    if under(path, settings.HARNESS) or canon(path) == canon(settings.WATCHER):
        return False
    if path in _SCRIPT_CACHE:
        return _SCRIPT_CACHE[path]
    seen = seen or set()
    seen.add(path)
    # Opening a FIFO, /dev/stdin or another device would block the hook; only regular files are read.
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", errors="replace") as handle:
            text = code_text(path, handle.read(512 * 1024))
    except OSError:
        return False
    result = bool(settings.SLOT_MARKERS.search(text))
    if not result and depth < 2:
        base = os.path.dirname(path)
        names = set(re.findall(r"[\w./-]+\.(?:sh|py)\b", text))
        names |= {m + ".py" for m in re.findall(r"(?:^|\s)(?:from|import)\s+([A-Za-z_]\w*)", text)}
        for name in names:
            for root in (base, str(settings.MISC_SCRIPTS), str(settings.PLAYGROUND), str(settings.REPO)):
                candidate = os.path.realpath(os.path.join(root, name))
                if candidate not in seen and os.path.isfile(candidate):
                    if script_gated(candidate, depth + 1, seen):
                        result = True
                    break
            if result:
                break
    _SCRIPT_CACHE[path] = result
    return result


def replay_running():
    listing = run(["ps", "-axww", "-o", "args="]) or ""
    return any(settings.REPLAY_PROCESS.match(line.strip()) for line in listing.splitlines())


def judge_slot(ctx, gated, segments):
    state, agent = ctx.state, ctx.agent
    replay = any("replays" in " ".join(s.argv) or "replays" in (script_of(s) or "") for s in segments)
    if replay and replay_running():
        return ["a replay suite is already running; never run two at once (rule 3.2)"]
    with st.host_slot_locked() as host_slot:
        holder_board, holder = host_slot.get("board"), host_slot.get("holder")
        if holder_board == settings.BOARD and holder == agent:
            return []
        if holder and st.slot_holder_alive(state, host_slot):
            where = "" if holder_board == settings.BOARD else f" on {holder_board}"
            return [f"the build slot is held by {holder}{where} (rule 3.2); wait for its 'build released'"]
        if state["lead"] == agent:
            host_slot["board"] = settings.BOARD
            host_slot["holder"] = agent
            stale = f" {holder} ({holder_board}) held it but is gone." if holder else ""
            try:
                st.append(state, agent, "CLAIM", "build slot (automatic)",
                          f"Taken by the collab hook for: `{ctx.command.strip()[:160]}`.{stale} Release it with "
                          f"`AGENT={agent} ACTION=slot OP=release`.")
            except st.Refused:
                pass
            ctx.notes.append("You now hold the build slot (posted automatically); release it when done.")
            return []
    if state["lead"] is None:
        return [f"there is no lead; take it first (AGENT={agent} ACTION=lead OP=take {CLI}), then the slot is yours"]
    return [f"{', '.join(gated)} needs the build slot, which only the lead ({state['lead']}) hands out "
            f"(rule 3.2): ask with a QUESTION entry; the lead runs AGENT={state['lead']} ACTION=slot OP=give TO={agent} {CLI}"]


# While the rules are unacknowledged -----------------------------------------------------------

READ_PROGS = {"cat", "head", "tail", "less", "more", "grep", "rg", "ls", "wc", "date", "pwd", "echo",
              "printf", "true", "file", "stat", "diff", "cmp", "which", "type", "jq", "md5", "shasum",
              "uniq", "cut", "tr", "basename", "dirname", "realpath", "id", "whoami", "uname", "sw_vers",
              "pgrep", "ps", "test", "[", "sleep", "cd"}
GIT_READ = {"status", "log", "diff", "show", "rev-parse", "ls-files", "blame", "rev-list", "cat-file",
            "describe", "shortlog", "ls-tree", "grep", "for-each-ref", "show-ref", "merge-base", "name-rev",
            "check-ignore"}


def read_only_command(command, cwd):
    try:
        segments = shell.parse(command, cwd)
    except shell.Unparsed:
        return False
    for seg in segments:
        if seg.writes or seg.opaque or not seg.argv:
            return False
        script = script_of(seg)
        if script and canon(script) == canon(settings.CLI):
            continue
        if seg.prog == "git":
            sub = next((a for a in seg.argv[1:] if not a.startswith("-")), None)
            if sub not in GIT_READ or any(a.startswith("--output") for a in seg.argv):
                return False
        elif seg.prog == "sed":
            if sed_targets(seg.argv[1:]) or any(a.startswith("--in-place") or re.match(r"^-[^-]*i", a) for a in seg.argv[1:]):
                return False
        elif seg.prog == "find":
            if any(a in ("-exec", "-execdir", "-delete", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls")
                   for a in seg.argv):
                return False
        elif seg.prog not in READ_PROGS:
            return False
    return True
