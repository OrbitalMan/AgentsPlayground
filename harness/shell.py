"""Splits a shell command line into simple commands the policy can judge.

A small bash lexer: quotes ('', "", $'', $""), escapes, comments, operators only when unquoted,
redirects with fd numbers, heredocs and here-strings, $(...), backticks, <(...) and >(...),
variables. On top of it, simple commands with their env prefixes, redirects, stdin source and
`cd` tracking, with wrappers (env, timeout, xargs, nohup, ...) unwrapped and inline scripts
(bash -c, eval, find -exec, env -S, watch, ...) parsed in turn. What cannot be known statically
(a program held in a variable, a shell reading a pipe) is flagged `opaque`; the policy advises against
gated work it cannot see.
"""
import os
import re
from dataclasses import dataclass, field

KEYWORDS = {"then", "do", "else", "elif", "fi", "done", "if", "while", "until", "for", "in",
            "case", "esac", "function", "time", "!", "{", "}", "[[", "]]", "coproc", "select"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "tcsh", "csh"}
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
OPS = ["&>>", "&>", ">>", ">|", ">&", "<<<", "<<-", "<<", "<&", "<>", "&&", "||", "|&", ";;&",
       ";;", ";&", ">", "<", "|", ";", "&", "(", ")"]
REDIRS = {"&>>", "&>", ">>", ">|", ">&", "<<<", "<<-", "<<", "<&", "<>", ">", "<"}
MAX_SEGMENTS = 300


class Unparsed(Exception):
    pass


@dataclass
class Token:
    text: str
    kind: str = "word"          # word | op | redir
    quoted: bool = False
    dynamic: bool = False       # holds $var, $(...) or `...`
    braces: bool = False        # unquoted {a,b} or {x..y}
    glob: bool = False          # unquoted * ? [
    body: str = None            # heredoc body
    body_quoted: bool = False


@dataclass
class Segment:
    argv: list
    dynamic: list = field(default_factory=list)
    braces: list = field(default_factory=list)
    globs: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    unset: list = field(default_factory=list)
    env_cleared: bool = False
    cwd: str = ""
    cwd_known: bool = True
    writes: list = field(default_factory=list)
    reads: list = field(default_factory=list)
    stdin: str = None            # heredoc or here-string text
    stdin_kind: str = None       # heredoc | herestring | file | pipe
    piped_from: object = None    # the Segment before `|`
    args_from_stdin: bool = False
    opaque: str = ""
    nested: bool = False

    @property
    def prog(self):
        return os.path.basename(self.argv[0]) if self.argv else ""


# Lexer ----------------------------------------------------------------------------------------

def balanced(text, start):
    """Index after the `)` that closes text[start-1]'s `(`, and the inner text."""
    depth, i, n = 1, start, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise Unparsed("unclosed quote in substitution")
            i = j + 1
            continue
        if c == '"':
            i = skip_dquote(text, i + 1)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1, text[start:i]
        i += 1
    raise Unparsed("unclosed substitution")


def skip_dquote(text, i):
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == '"':
            return i + 1
        if c == "$" and text.startswith("$(", i):
            i, _ = balanced(text, i + 2)
            continue
        i += 1
    raise Unparsed('unclosed "')


def backtick(text, i):
    out, n = [], len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            out.append(text[i + 1])
            i += 2
            continue
        if c == "`":
            return i + 1, "".join(out)
        out.append(c)
        i += 1
    raise Unparsed("unclosed backtick")


ANSI = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
        "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}


def ansi_c(text, i):
    out, n = [], len(text)
    while i < n:
        c = text[i]
        if c == "'":
            return i + 1, "".join(out)
        if c == "\\" and i + 1 < n:
            e = text[i + 1]
            if e in ANSI:
                out.append(ANSI[e])
                i += 2
            elif e == "x":
                m = re.match(r"[0-9a-fA-F]{1,2}", text[i + 2:])
                out.append(chr(int(m.group(0), 16)) if m else "x")
                i += 2 + (len(m.group(0)) if m else 0)
            elif e in "01234567":
                m = re.match(r"[0-7]{1,3}", text[i + 1:])
                out.append(chr(int(m.group(0), 8)))
                i += 1 + len(m.group(0))
            else:
                out.append("\\" + e)
                i += 2
            continue
        out.append(c)
        i += 1
    raise Unparsed("unclosed $'")


def dquote(text, i, subs):
    out, dyn, n = [], False, len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            if text[i + 1] in '$`"\\':
                out.append(text[i + 1])
                i += 2
            elif text[i + 1] == "\n":
                i += 2
            else:
                out.append(c)
                i += 1
            continue
        if c == '"':
            return i + 1, "".join(out), dyn
        if c == "$" and text.startswith("$(", i) and not text.startswith("$((", i):
            i, inner = balanced(text, i + 2)
            subs.append(inner)
            out.append("__subst__")
            dyn = True
            continue
        if c == "`":
            i, inner = backtick(text, i + 1)
            subs.append(inner)
            out.append("__subst__")
            dyn = True
            continue
        if c == "$" and i + 1 < n and (text[i + 1].isalnum() or text[i + 1] in "_{?@*#!$-("):
            dyn = True
        out.append(c)
        i += 1
    raise Unparsed('unclosed "')


def match_op(text, i):
    for op in OPS:
        if text.startswith(op, i):
            return op
    return None


def lex(text):
    if "\x00" in text:
        raise Unparsed("a NUL byte in the command")
    tokens, subs, pending = [], [], []
    i, n = 0, len(text)
    cur = None

    def word():
        nonlocal cur
        if cur is None:
            cur = {"t": [], "q": False, "d": False, "u": [], "g": False}
        return cur

    def flush():
        nonlocal cur
        if cur is not None:
            unq = "".join(cur["u"])
            braces = "{" in unq and "}" in unq and ("," in unq or ".." in "".join(cur["t"]))
            tokens.append(Token("".join(cur["t"]), "word", cur["q"], cur["d"], braces, cur["g"]))
        cur = None

    while i < n:
        c = text[i]
        if c == "\\":
            if i + 1 < n and text[i + 1] == "\n":
                i += 2
                continue
            w = word()
            w["q"] = True
            if i + 1 < n:
                w["t"].append(text[i + 1])
            i += 2
            continue
        if c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise Unparsed("unclosed '")
            w = word()
            w["q"] = True
            w["t"].append(text[i + 1:j])
            i = j + 1
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "'":
            i, decoded = ansi_c(text, i + 2)
            w = word()
            w["q"] = True
            w["t"].append(decoded)
            continue
        if c == '"' or (c == "$" and i + 1 < n and text[i + 1] == '"'):
            i, s, dyn = dquote(text, i + 1 if c == '"' else i + 2, subs)
            w = word()
            w["q"] = True
            w["d"] = w["d"] or dyn
            w["t"].append(s)
            continue
        if c == "$" and text.startswith("$((", i):
            i, inner = balanced(text, i + 2)
            if "$(" in inner or "`" in inner:
                raise Unparsed("a substitution inside $((...))")
            w = word()
            w["d"] = True
            w["t"].append("__arith__")
            continue
        if c == "$" and text.startswith("$(", i):
            i, inner = balanced(text, i + 2)
            subs.append(inner)
            w = word()
            w["d"] = True
            w["t"].append("__subst__")
            continue
        if c == "`":
            i, inner = backtick(text, i + 1)
            subs.append(inner)
            w = word()
            w["d"] = True
            w["t"].append("__subst__")
            continue
        if c == "$" and i + 1 < n and (text[i + 1].isalnum() or text[i + 1] in "_{?@*#!$-"):
            w = word()
            w["d"] = True
            if text[i + 1] == "{":
                j = text.find("}", i + 2)
                j = n if j < 0 else j + 1
                if "$(" in text[i:j] or "`" in text[i:j] or "<(" in text[i:j]:
                    raise Unparsed("a substitution inside ${...}")
            else:
                m = re.match(r"[A-Za-z_][A-Za-z0-9_]*|.", text[i + 1:])
                j = i + 1 + len(m.group(0))
            w["t"].append(text[i:j])
            i = j
            continue
        if c in "<>" and cur is None and i + 1 < n and text[i + 1] == "(":
            i, inner = balanced(text, i + 2)
            subs.append(inner)
            tokens.append(Token("__subst__", "word", dynamic=True))
            continue
        if c in " \t\r":
            flush()
            i += 1
            continue
        if c == "\n":
            flush()
            tokens.append(Token(";", "op"))
            i += 1
            if pending:
                i = read_heredocs(text, i, pending, subs)
            continue
        if c == "#" and cur is None:
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        op = match_op(text, i)
        if op:
            if op in REDIRS and cur is not None and not cur["q"] and "".join(cur["t"]).isdigit():
                cur = None  # the fd number of `2>file`
            else:
                flush()
            token = Token(op, "redir" if op in REDIRS else "op")
            tokens.append(token)
            i += len(op)
            if op in ("<<", "<<-"):
                while i < n and text[i] in " \t":
                    i += 1
                start = i
                while i < n and text[i] not in " \t\n;&|<>()":
                    i += 1
                raw = text[start:i]
                token.body_quoted = any(q in raw for q in "'\"\\")
                pending.append((token, re.sub(r"['\"\\]", "", raw), op == "<<-"))
            continue
        w = word()
        if c in "{},":
            w["u"].append(c)
        if c in "*?[":
            w["g"] = True
        w["t"].append(c)
        i += 1
    flush()
    if pending:
        read_heredocs(text, n, pending, subs)
    return tokens, subs


def read_heredocs(text, i, pending, subs):
    lines = text[i:].split("\n")
    used = 0
    for token, delim, strip in pending:
        body = []
        while used < len(lines):
            line = lines[used]
            used += 1
            if (line.lstrip("\t") if strip else line) == delim:
                break
            body.append(line)
        token.body = "\n".join(body)
        if not token.body_quoted:
            scan_unquoted_body(token.body, subs)
    pending.clear()
    consumed = sum(len(line) + 1 for line in lines[:used])
    return min(len(text), i + consumed)


def scan_unquoted_body(body, subs):
    i = 0
    while i < len(body):
        if body.startswith("$(", i) and not body.startswith("$((", i):
            try:
                i, inner = balanced(body, i + 2)
            except Unparsed:
                return
            subs.append(inner)
        elif body[i] == "`":
            try:
                i, inner = backtick(body, i + 1)
            except Unparsed:
                return
            subs.append(inner)
        else:
            i += 1


# Simple commands ------------------------------------------------------------------------------

def resolve(path, cwd):
    path = os.path.expanduser(path)
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path))


def parse(command, cwd, depth=0, _count=None):
    """All simple commands in `command`, nested scripts included (flat list)."""
    count = _count if _count is not None else [0]
    if depth > 6:
        raise Unparsed("nested too deeply")
    tokens, subs = lex(command)
    segments = []
    for inner in subs:
        for seg in parse(inner, cwd, depth + 1, count):
            seg.nested = True
            segments.append(seg)
    state = {"cwd": cwd, "known": True}
    previous, piped = None, False
    group = []
    for token in tokens + [Token(";", "op")]:
        if token.kind == "op":
            seg = build(group, state) if group else None
            if seg is not None:
                if piped:
                    seg.piped_from = previous
                    if seg.stdin_kind is None:
                        seg.stdin_kind = "pipe"
                segments += expand(seg, depth, count)
            previous = seg
            piped = token.text in ("|", "|&")
            group = []
        else:
            group.append(token)
        if len(segments) > MAX_SEGMENTS:
            raise Unparsed("too many commands in one call")
    count[0] += len(segments)
    if count[0] > MAX_SEGMENTS:
        raise Unparsed("too many commands in one call")
    return segments


KNOWN_ENV = ("HOME", "TMPDIR", "USER", "LOGNAME")
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def known_value(text, variables):
    """`text` with $NAME / ${NAME} replaced when every name is known (assigned earlier in this
    command line, or HOME/TMPDIR/USER); None otherwise."""
    if "__subst__" in text or "__arith__" in text:
        return None
    missing = []

    def value(match):
        name = match.group(1) or match.group(2)
        if name in variables:
            return variables[name]
        if name in KNOWN_ENV and name in os.environ:
            return os.environ[name]
        missing.append(name)
        return ""
    out = VARIABLE.sub(value, text)
    if missing or "$" in out:
        return None
    return out


def settle(token, state):
    if token.kind == "word" and token.dynamic:
        resolved = known_value(token.text, state.setdefault("vars", {}))
        if resolved is not None:
            token.text, token.dynamic = resolved, False


def build(group, state):
    env, words, writes, reads = {}, [], [], []
    stdin, stdin_kind = None, None
    for token in group:
        settle(token, state)
    i = 0
    while i < len(group):
        token = group[i]
        if token.kind == "redir":
            op = token.text
            if op in ("<<", "<<-"):
                stdin, stdin_kind = token.body or "", "heredoc"
                i += 1
                continue
            target = group[i + 1] if i + 1 < len(group) and group[i + 1].kind == "word" else None
            i += 2 if target else 1
            if target is None:
                continue
            if op == "<<<":
                stdin, stdin_kind = target.text, "herestring"
            elif op in ("<", "<>"):
                reads.append(resolve(target.text, state["cwd"]))
                if op == "<>":
                    writes.append(resolve(target.text, state["cwd"]))
                stdin_kind = stdin_kind or "file"
            elif op in ("<&", ">&") and (target.text.isdigit() or target.text == "-"):
                continue
            elif target.dynamic or not state["known"]:
                writes.append("__dynamic__")
            else:
                writes.append(resolve(target.text, state["cwd"]))
            continue
        if not words and ASSIGN.match(token.text):
            name, value = token.text.split("=", 1)
            env[name.rstrip("+")] = value
        elif not words and token.text in KEYWORDS and not token.quoted:
            pass
        else:
            words.append(token)
        i += 1
    seg = Segment(argv=[t.text for t in words], dynamic=[t.dynamic for t in words],
                  braces=[t.braces for t in words], globs=[t.glob for t in words], env=env, cwd=state["cwd"], cwd_known=state["known"],
                  writes=writes, reads=reads, stdin=stdin, stdin_kind=stdin_kind)
    if not seg.argv:
        dynamic_values = [t for t in group if t.kind == "word" and t.dynamic]
        if not dynamic_values:
            state.setdefault("vars", {}).update(env)  # NAME=value; later words can use it
        else:
            for name in env:
                state.setdefault("vars", {}).pop(name, None)
        return seg if (writes or env) else None
    strip_wrappers(seg)
    if not seg.argv:
        return seg if (writes or env or seg.unset) else None
    track_cd(seg, state)
    return seg


def track_cd(seg, state):
    if seg.prog not in ("cd", "pushd", "popd"):
        return
    pairs = list(zip(seg.argv[1:], seg.dynamic[1:]))
    while pairs and pairs[0][0].startswith("-") and pairs[0][0] != "-":
        done = pairs[0][0] == "--"
        pairs = pairs[1:]
        if done:
            break
    if seg.prog == "popd" or (pairs and (pairs[0][0] == "-" or pairs[0][1])):
        state["known"] = False
    elif pairs:
        state["cwd"] = resolve(pairs[0][0], state["cwd"])
    else:
        state["cwd"] = os.path.expanduser("~")


def drop(seg, count):
    seg.argv = seg.argv[count:]
    seg.dynamic = seg.dynamic[count:]
    seg.braces = seg.braces[count:]
    seg.globs = seg.globs[count:]


def skip_options(seg, with_value, start=1):
    """Index of the first non-option argument, skipping options in `with_value` and their values."""
    i = start
    while i < len(seg.argv):
        a = seg.argv[i]
        if a == "--":
            return i + 1
        if not a.startswith("-") or a == "-":
            return i
        name = a.split("=", 1)[0]
        i += 2 if (name in with_value and "=" not in a) else 1
    return i


WRAPPER_VALUES = {
    "exec": {"-a"}, "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T"},
    "doas": {"-u", "-C"}, "caffeinate": {"-t", "-w"}, "stdbuf": {"-i", "-o", "-e"},
    "ionice": {"-c", "-n", "-p"}, "taskpolicy": {"-c", "-t", "-l", "-p", "-g"}, "arch": {"-arch"},
    "nohup": set(), "chronic": set(), "unbuffer": set(), "time": set(),
}


def strip_wrappers(seg):
    for _ in range(16):
        if not seg.argv:
            return
        prog = seg.prog
        if prog in KEYWORDS:
            drop(seg, 1)
        elif prog == "env":
            strip_env(seg)
        elif prog in ("timeout", "gtimeout"):
            drop(seg, skip_options(seg, {"-s", "--signal", "-k", "--kill-after"}) + 1)
        elif prog == "nice":
            drop(seg, skip_options(seg, {"-n", "--adjustment"}))
        elif prog in WRAPPER_VALUES:
            drop(seg, skip_options(seg, WRAPPER_VALUES[prog]))
        elif prog in ("command", "builtin"):
            if len(seg.argv) > 1 and seg.argv[1] in ("-v", "-V"):
                return  # a lookup; runs nothing
            drop(seg, skip_options(seg, set()))
        elif prog == "xcrun":
            i = skip_options(seg, {"--sdk", "-sdk", "--toolchain", "-toolchain", "--log"})
            if any(a in ("--find", "-f", "--show-sdk-path", "--show-sdk-version") for a in seg.argv[1:i]):
                return
            drop(seg, i)
        elif prog == "script":
            drop(seg, skip_options(seg, {"-F", "-t", "-T"}) + 1)
        elif prog == "flock":
            i = skip_options(seg, {"-w", "--timeout", "-E", "--conflict-exit-code", "-c", "--command"})
            inline = [seg.argv[j + 1] for j in range(1, i) if seg.argv[j] in ("-c", "--command") and j + 1 < len(seg.argv)]
            if inline:
                replace(seg, ["sh", "-c", inline[0]])
                return
            drop(seg, i + 1)
        elif prog == "xargs":
            values = {"-I", "-i", "-n", "-P", "-L", "-l", "-s", "-E", "-e", "-d", "-a", "--max-args",
                      "--max-procs", "--max-lines", "--max-chars", "--eof", "--delimiter", "--arg-file",
                      "--replace", "--process-slot-var"}
            drop(seg, skip_options(seg, values))
            seg.args_from_stdin = True
        elif prog in ("uv", "pipx", "poetry", "pdm", "rye") and len(seg.argv) > 1 and seg.argv[1] == "run":
            drop(seg, skip_options(seg, {"--with", "--python", "-p", "--project", "--directory", "--spec"}, 2))
        elif prog == "rustup" and len(seg.argv) > 2 and seg.argv[1] == "run":
            drop(seg, skip_options(seg, set(), 2) + 1)
        elif prog == "watch":
            i = skip_options(seg, {"-n", "--interval", "-q", "--equexit"})
            replace(seg, ["sh", "-c", " ".join(seg.argv[i:])])
            return
        elif re.match(r"^git-[a-z-]+$", prog) and prog not in ("git-lfs", "git-filter-repo"):
            replace(seg, ["git", prog[4:]] + seg.argv[1:], dynamic=[False] + seg.dynamic)
            return
        else:
            return


def strip_env(seg):
    i = 1
    while i < len(seg.argv):
        a = seg.argv[i]
        if a in ("-i", "-", "--ignore-environment"):
            seg.env_cleared = True
        elif a in ("-u", "--unset") and i + 1 < len(seg.argv):
            seg.unset.append(seg.argv[i + 1])
            i += 1
        elif a.startswith("--unset="):
            seg.unset.append(a.split("=", 1)[1])
        elif a in ("-S", "--split-string") or a.startswith("--split-string="):
            value = a.split("=", 1)[1] if "=" in a else (seg.argv[i + 1] if i + 1 < len(seg.argv) else "")
            words = [t.text for t in lex(value)[0] if t.kind == "word"]
            rest = seg.argv[i + (1 if "=" in a else 2):]
            replace(seg, words + rest)
            strip_wrappers(seg)
            return
        elif a in ("-C", "--chdir") and i + 1 < len(seg.argv):
            seg.cwd = resolve(seg.argv[i + 1], seg.cwd)
            i += 1
        elif a == "-P" and i + 1 < len(seg.argv):
            i += 1
        elif ASSIGN.match(a):
            name, value = a.split("=", 1)
            seg.env[name] = value
        elif not a.startswith("-"):
            break
        i += 1
    drop(seg, i)


def replace(seg, argv, dynamic=None):
    seg.argv = argv
    seg.dynamic = dynamic if dynamic is not None else [False] * len(argv)
    seg.braces = [False] * len(argv)
    seg.globs = [False] * len(argv)


def expand(seg, depth, count):
    out = [seg]
    if not seg.argv:
        return out
    if (seg.dynamic and seg.dynamic[0]) or (seg.braces and seg.braces[0]) or (seg.globs and seg.globs[0]) \
            or seg.argv[0].startswith("="):
        seg.opaque = "the program name is a variable, substitution, brace or glob"
    prog, argv = seg.prog, seg.argv
    if prog in SHELLS or prog in ("source", "."):
        script = shell_inline(argv) if prog in SHELLS else None
        script_word = script_arg(argv) if prog in SHELLS else (argv[1] if len(argv) > 1 else None)
        if script_word is not None and script_word in argv:
            k = argv.index(script_word)
            if seg.dynamic[k] or script_word == "__subst__":
                seg.opaque = "a shell runs a generated script"
        if script is not None:
            k = argv.index(script) if script in argv else -1
            if (k >= 0 and seg.dynamic[k]) or "__subst__" in script:
                seg.opaque = "a shell runs a generated script"
            if script.lstrip().startswith("-") or script == "--":
                seg.opaque = "sh -c followed by an option"
            out += parse(script, seg.cwd, depth + 1, count)
            return out
        if prog in ("source", "."):
            return out
        elif not script_arg(argv):
            if seg.stdin_kind in ("heredoc", "herestring"):
                if "__subst__" in (seg.stdin or "") and seg.stdin_kind == "herestring":
                    seg.opaque = "a shell runs a generated script"
                out += parse(seg.stdin or "", seg.cwd, depth + 1, count)
            elif seg.stdin_kind == "pipe":
                feeder = seg.piped_from
                literal = feeder is not None and feeder.prog in ("echo", "printf") and not any(feeder.dynamic[1:]) \
                    and not any("%" in a or re.search(r"\\[^n]", a) for a in feeder.argv[1:])
                if literal:
                    text = " ".join(a for a in feeder.argv[1:] if not a.startswith("-"))
                    out += parse(text.replace("\\n", "\n"), seg.cwd, depth + 1, count)
                else:
                    seg.opaque = "a shell reads its commands from a pipe"
    elif prog == "eval":
        if any(seg.dynamic[1:]):
            seg.opaque = "eval of a variable or a substitution"
        out += parse(" ".join(argv[1:]), seg.cwd, depth + 1, count)
    elif prog in ("find", "fd"):
        out += find_exec(seg, depth, count)
    elif prog in ("hyperfine", "tmux", "screen", "osascript", "parallel"):
        out += nested_strings(seg, depth, count)
    return out


def find_exec(seg, depth, count):
    argv, out = seg.argv, []
    name = next((argv[i + 1] for i, a in enumerate(argv[:-1]) if a in ("-name", "-iname")), None)
    for i, token in enumerate(argv):
        if token in ("-exec", "-execdir", "-ok", "-okdir", "-x", "--exec"):
            inner = []
            for t in argv[i + 1:]:
                if t in (";", "+", "\\;"):
                    break
                inner.append(name if (t == "{}" and name and not any(c in name for c in "*?[")) else t)
            if inner:
                out += parse(" ".join(quote(t) for t in inner), seg.cwd, depth + 1, count)
    return out


def nested_strings(seg, depth, count):
    out, argv = [], seg.argv
    if seg.prog == "parallel" and ":::" in argv:
        base = argv[1:argv.index(":::")]
        for value in argv[argv.index(":::") + 1:]:
            out += parse(" ".join(quote(t) for t in base + [value]), seg.cwd, depth + 1, count)
        return out
    if seg.prog == "osascript":
        for i, a in enumerate(argv[:-1]):
            if a == "-e":
                for inner in re.findall(r'do shell script\s+"((?:[^"\\]|\\.)*)"', argv[i + 1]):
                    out += parse(inner.replace('\\"', '"'), seg.cwd, depth + 1, count)
        return out
    for a in argv[1:]:
        if " " in a and not a.startswith("-"):
            out += parse(a, seg.cwd, depth + 1, count)
    return out


def quote(token):
    return "'" + token.replace("'", "'\\''") + "'" if re.search(r"[^\w@%+=:,./-]", token) or not token else token


def shell_inline(argv):
    """The script of `sh -c <script>`, or None."""
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in ("-o", "-O", "+o", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if a == "--":
            return None
        if a.startswith(("-", "+")) and not a.startswith("--") and "c" in a[1:]:
            return argv[i + 1] if i + 1 < len(argv) else ""
        if not a.startswith(("-", "+")):
            return None
        i += 1
    return None


def script_arg(argv):
    """The script file a shell or interpreter runs, if any."""
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in ("-o", "-O", "+o", "+O", "--rcfile", "--init-file", "-W", "-X", "-Q"):
            i += 2
            continue
        if a.startswith("-") and a != "-":
            if re.match(r"^-[A-Za-z]*[cm]", a):
                return None
            i += 1
            continue
        return a
    return None


def python_module(argv):
    """The module of `python -m mod`, or None."""
    for i, a in enumerate(argv[1:], 1):
        m = re.match(r"^-[A-Za-z]*m(.*)$", a)
        if m:
            return m.group(1) or (argv[i + 1] if i + 1 < len(argv) else None)
        if not a.startswith("-"):
            return None
    return None


def expand_braces(text):
    m = re.search(r"\{([^{}]*)\}", text)
    if not m:
        return [text]
    inner = m.group(1)
    if "," in inner:
        options = inner.split(",")
    else:
        r = re.match(r"^(-?\d+)\.\.(-?\d+)$", inner)
        if not r:
            return [text]
        a, b = int(r.group(1)), int(r.group(2))
        step = 1 if b >= a else -1
        options = [str(x) for x in range(a, b + step, step)]
    out = []
    for option in options[:64]:
        out += expand_braces(text[:m.start()] + option + text[m.end():])
    return out[:256]
