# pm:owned-file - replaced by `pm update`; delete this line to keep local changes.
"""Claude Code hooks for the delivery lifecycle (stdlib only).

Installed globally and in each repo (`.claude/hooks/pm/`): repo settings load only for sessions started at
the repo root, so the global copy finds the repo from the edited file or the shell command instead.
Folders without a repo `.pm/config.yaml` are left alone.

  pre   Write/Edit: secrets outside ignored `.env*` are blocked; a protected path only warns.
        Shell: agents merge pull requests only once all checks pass and they aren't behind the default
        branch, never push to main, and run deploy commands only within the window `pm ship` opens when
        the owner approves a release. `pm ship` and deploying work only in a session started in that repo
        (`CLAUDE_PROJECT_DIR`), worktrees included; a merge works from any session and is checked against
        the repo it merges in. Pull requests labeled `needs-human:merge` or `hold` are the owner's.
        The same checks apply to MCP merge tools where the hook matches them.
  post  Write/Edit: runs the lint commands from `.pm/config.yaml` on the edited file. The global copy skips a
        file whose repo runs its own `post` hook in this session, so the lint runs once.

For a tool call that the project's own settings already send to the repo's kit copy, the plugin's copy runs
only the `pm ship` and deploy session gate (older kit copies have none), so no other check runs twice. It keeps
the tools that the kit's matcher skips.

Every block ends with `[<rule id> <name> <version>]`: the IDs are listed in `policy/sdlc.yaml`, which also
gives the name and version. Where that file isn't beside the hook (a repo's kit copy), they are `sdlc unknown`.

Shell writes are not covered: the gates guide agents, they don't sandbox them.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "pm")]  # yamlite.py is beside it, or in pm/
import yamlite  # noqa: E402

CONFIG = ".pm/config.yaml"
POLICY_FILES = (HERE / "sdlc.yaml", HERE.parent / "policy" / "sdlc.yaml")  # installed; the source checkout
SHIP_FILE = "pm-ship.json"  # in the git dir; pm/ship.py writes it, a test checks they agree
GH_TIMEOUT_S = 8
LINT_TIMEOUT_S = 60
# The harness runs the tool anyway when a hook times out, so `pre` blocks first; keep this below that timeout.
PRE_DEADLINE_S = 45
# `pre` calls end this long before the deadline, so a hung one reports what it was doing.
DEADLINE_MARGIN_S = 3
MIN_TIMEOUT_S = 0.1
DEADLINE: float | None = None  # monotonic time the `pre` run's calls must end by
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
SHELL_TOOLS = ("Bash", "PowerShell")
MAIN = ("main", "master")
ENV_FILES = ".env*"
CHECKS_OK = ("SUCCESS", "NEUTRAL", "SKIPPED")
# A pull request with one of these labels waits for the owner.
WAIT_LABELS = ("needs-human:merge", "hold")
HOOK_DIR = ".claude/hooks/pm"  # where a repo's kit keeps its own copy of this file
MODE_RXS = {mode: re.compile(r"lifecycle\.py[\x22\x27]?\s+%s\b" % mode) for mode in ("pre", "post")}
EVENTS = {"pre": "PreToolUse", "post": "PostToolUse"}
PLUGIN_MANIFEST = HERE.parent / ".claude-plugin" / "plugin.json"  # beside `hooks/` only in the plugin
TOKEN_RX = re.compile(r"\x22([^\x22]*)\x22|\x27([^\x27]*)\x27|([^\s;&|<>()]+)")
WORD_RX = re.compile(r"(?:\x22[^\x22]*\x22|\x27[^\x27]*\x27|[^\s;&|<>(){}\x22\x27])+|[;&|\n(){}]")
SEPARATORS = tuple(";&|\n(){}")
ASSIGN_RX = re.compile(r"^\$?(?:env:)?(\w+)=(.*)$", re.DOTALL)
VAR_RX = re.compile(r"\$(?:\{(?:env:)?(\w+)\}|(?:env:)?(\w+))")
DURATION_RX = re.compile(r"^(-.*|[\d.]+[smhd]?)$")  # options and times after a wrapper such as `timeout`
WRAPPERS = ("sudo", "env", "command", "exec", "export", "local", "time", "timeout", "nohup",
            "winpty", "then", "do", "else", "if", "!")
SHELLS = ("bash", "sh", "zsh", "pwsh", "powershell", "eval", "cmd")
GIT_VALUE_OPTIONS = ("-C", "-c", "--git-dir", "--work-tree", "--namespace")
PUSH_VALUE_OPTIONS = ("-o", "--push-option", "--receive-pack", "--exec", "--repo")
MCP_MERGE_RX = re.compile(r"^mcp__.*merge_pull_request$")
REMOTE_RX = re.compile(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$")
MERGE_API_RX = re.compile(r"\bpulls/[^/\s]+/merge\b")
MERGE_API_PARTS_RX = re.compile(r"\brepos/([\w.-]+/[\w.-]+)/pulls/(\d+)/merge\b")
PR_URL_RX = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/\d+")
PR_MERGE_VALUE_OPTIONS = ("-b", "--body", "-F", "--body-file", "-t", "--subject", "-A", "--author-email",
                          "--match-head-commit")
REPO_FLAG_RX = re.compile(r"-[sdmr]*R=?(.*)")  # `-R o/r`, `-Ro/r`, `-R=o/r`, `-sR o/r`
# Commands that only read or print text: a deploy pattern in their arguments is a mention, not a deploy.
READERS = ("grep", "egrep", "fgrep", "rg", "findstr", "select-string", "sls", "cat", "type", "get-content",
           "gc", "less", "more", "head", "tail", "sed", "awk", "echo", "printf", "write-output", "write-host",
           "code", "notepad", "vim", "nano")
GIT_READERS = ("grep", "log", "show", "diff", "blame")
NETWORK = ("//", "/\\", "\\/", "\\\\")  # looking up a network share, or an option like `//tn`, takes seconds
CD_WORDS = ("cd", "pushd", "set-location", "sl", "push-location")
SECRET_RXS = [re.compile(p) for p in (
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----", r"\bAKIA[0-9A-Z]{16}\b",
    r"\bgh[pousr]_[A-Za-z0-9]{36,}", r"\bgithub_pat_[A-Za-z0-9_]{40,}", r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{24,}",
    r"\bxox[abprs]-[A-Za-z0-9-]{20,}", r"\beyJ[A-Za-z0-9_-]{20,}\.eyJ[A-Za-z0-9_-]{20,}\.",
    r"(?i)\b(?:api[_-]?key|secret|password|token)\b[\x22\x27]?\s*[:=]\s*[\x22\x27][^\x22\x27\s$<{]{16,}[\x22\x27]")]


class HookError(RuntimeError):
    pass


class Notice(str):
    """A finding that warns the model and lets the call through."""


def policy_label() -> str:
    """`<name> <version>` of the policy behind the rules."""
    for path in POLICY_FILES:
        try:
            policy = yamlite.loads(path.read_text(encoding="utf-8"))
            return f"{policy.get('name') or 'sdlc'} {policy['version']}"
        except Exception:  # a missing or broken policy must never change whether something is blocked
            continue
    return "sdlc unknown"


def tagged(rule: str, reason: str) -> str:
    """A block reason naming its rule, so a snag can be traced to the policy that caused it."""
    return f"{reason} [{rule} {policy_label()}]"


def time_left() -> float:
    """A call's timeout: what is left of the run's budget, or the usual one outside `pre`."""
    return GH_TIMEOUT_S if DEADLINE is None else max(MIN_TIMEOUT_S, DEADLINE - time.monotonic())


def run(cwd: Path, *cmd: str, timeout: float | None = None) -> str:
    # Windows can't start shims like npx.cmd by bare name without a shell; resolve them first.
    cmd = (shutil.which(cmd[0]) or cmd[0], *cmd[1:])
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout or time_left(), stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise HookError(f"{cmd[0]}: {(r.stderr.strip() or r.stdout.strip())[:400]}")
    return r.stdout.strip()


def repo_top(where: Path) -> Path | None:
    """The enclosing repo that has the kit; no subprocess, since this runs on every tool call."""
    where = Path(os.path.realpath(where))
    for folder in (where, *where.parents):
        if (folder / ".git").exists():
            return folder if (folder / CONFIG).is_file() else None
    return None


def command_repos(command: str, cwd: str) -> list[Path]:
    """Kit repos a shell command may act in: the cwd, `cd` targets and any path it names."""
    folder, found, previous = Path(cwd), [repo_top(Path(cwd))], ""
    for match in TOKEN_RX.finditer(command):
        token = next(g for g in match.groups() if g is not None)
        if token.startswith(NETWORK):
            continue
        if os.name == "nt":
            token = re.sub(r"^/([a-zA-Z])(?=/|$)", r"\1:/", token)  # Git Bash drive prefix
        if previous in CD_WORDS or previous == "-c" or "/" in token or "\\" in token:
            try:
                path = folder / os.path.expanduser(token)
                found.append(repo_top(path))
                if previous in CD_WORDS and path.is_dir():
                    folder = path
            except (OSError, ValueError):
                pass  # not a path
        previous = token.lower()
    return list(dict.fromkeys(top for top in found if top))


def config(top: Path) -> dict:
    path = top / CONFIG
    return yamlite.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def segments(command: str) -> list[list[str]]:
    """The simple commands in a shell line, as words without their quotes."""
    out: list[list[str]] = [[]]
    for word in WORD_RX.findall(re.sub(r"[\\`]\r?\n", " ", command)):
        if word in SEPARATORS:
            out.append([])
        else:
            out[-1].append(re.sub("[\x22\x27]", "", word))
    return [s for s in out if s]


def program(word: str) -> str:
    return re.sub(r"\.(exe|cmd)$", "", re.split(r"[\\/]", word.lower())[-1])


def expand(word: str, variables: dict[str, str]) -> str:
    """Variables filled in from the command and the environment; unknown ones stay as `$`."""
    def value(m: re.Match) -> str:
        name = m.group(1) or m.group(2)
        return variables.get(name, os.environ.get(name, m.group(0)))
    return VAR_RX.sub(value, word)


def move(folder: Path | None, target: str) -> Path | None:
    """The folder after `cd target`; None when it can't be worked out."""
    if target.startswith(NETWORK):
        return folder
    if "$" in target or "`" in target:
        return None
    if os.name == "nt":
        target = re.sub(r"^/([a-zA-Z])(?=/|$)", r"\1:/", target)  # Git Bash drive prefix
        target = re.sub(r"^/tmp(?=/|$)", lambda m: Path(tempfile.gettempdir()).as_posix(), target)
    try:
        path = Path(os.path.expanduser(target))
        if not path.is_absolute():
            if folder is None:
                return None
            path = folder / path
        return path if path.is_dir() else folder
    except (OSError, ValueError):
        return folder


def split_options(words: list[str], with_value: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """(options, the rest); an option that takes a value swallows the next word."""
    options, rest, i = [], [], 0
    while i < len(words):
        if words[i].startswith("-"):
            options.append(words[i])
            i += words[i] in with_value
        else:
            rest.append(words[i])
        i += 1
    return options, rest


def pushes_main(words: list[str], branch: str | None) -> bool:
    """Whether `git push <words>` updates or deletes main."""
    options, rest = split_options(words, PUSH_VALUE_OPTIONS)
    if {"--all", "--branches", "--mirror"} & set(options):
        return True
    named = any(o.split("=")[0] == "--repo" for o in options)
    refs = [r.lstrip("+") for r in rest] if named else [r.lstrip("+") for r in rest[1:]]
    if not refs:
        return branch in MAIN
    if any("$" in r or "`" in r for r in refs):
        return True  # can't tell, so it counts as main
    targets = [branch if r in ("HEAD", "@") else r.split(":")[-1] for r in refs]
    return any((t or "").removeprefix("refs/heads/") in MAIN for t in targets)


def switched(words: list[str], branch: str | None) -> str | None:
    """The branch after `git checkout|switch <words>`."""
    for i, word in enumerate(words[:-1]):
        if word in ("-b", "-B", "-c", "-C", "--create", "--orphan"):
            return words[i + 1]
    names = [w for w in words if not w.startswith("-")]
    return branch if "--" in words or len(names) != 1 else names[0]


def unknown_branch() -> str:
    return tagged("SDLC-PUSH-002", "merge gate: can't tell which branch this push names, so it counts as main. "
                  "Name branches literally, as in `git push origin --delete fix/example`.")


def main_push() -> str:
    return tagged("SDLC-PUSH-001",
                  "merge gate: agents don't push to main in this repo. Push a branch and open a pull request.")


BRANCH_NAME_RX = re.compile(r"[\w./+:-]+")


def loop_header(words: list[str]) -> tuple[str, list[str] | None] | None:
    """(variable, values) for a shell `for b in x y` header; values are None unless all are plain names."""
    if len(words) > 2 and words[0] == "for" and words[2] == "in" and re.fullmatch(r"\w+", words[1]):
        values = words[3:]
        return words[1], values if values and all(BRANCH_NAME_RX.fullmatch(v) for v in values) else None
    return None


def forget(name: str, variables: dict[str, str], loops: dict[str, list[str]]) -> None:
    """Make `$name` unknown again: a later push that uses it counts as main unless a loop names it."""
    loops.pop(name, None)
    variables[name] = "$" + name  # stays literal in `expand`, even when the environment has it


def push_gate(words: list[str], branch: str | None, loops: dict[str, list[str]]) -> str | None:
    """Why `git push <words>` is denied, trying each value of the `for` loops it uses."""
    used = [v for v in loops if any(re.search(r"\$(?:\{%s\}|%s\b)" % (v, v), w) for w in words)]
    variants = [words]
    for var in used:
        variants = [[expand(w, {var: value}) for w in ws] for ws in variants for value in loops[var]]
    for ws in variants:
        if pushes_main(ws, branch):
            _, rest = split_options(ws, PUSH_VALUE_OPTIONS)
            return unknown_branch() if any("$" in r or "`" in r for r in rest) else main_push()
    return None


def unknown_folder() -> str:
    return tagged("SDLC-MERGE-010", "merge gate: can't work out which repo this merges or pushes in. "
                  "Use a literal path and repo name, and push a branch rather than main.")


def strip(words: list[str], variables: dict[str, str]) -> list[str]:
    """One simple command with variables filled in and assignments and wrappers like `sudo` removed."""
    words = [expand(w, variables) if i or not ASSIGN_RX.match(w) else w for i, w in enumerate(words)]
    if len(words) > 2 and words[1] == "=" and words[0].startswith("$"):  # PowerShell: $x = value
        words = [f"{words[0]}={words[2]}"]
    while words and (ASSIGN_RX.match(words[0]) or words[0].lower() in WRAPPERS):
        assigned = ASSIGN_RX.match(words[0])
        if assigned:
            variables[assigned.group(1)] = expand(assigned.group(2), variables)
        words = words[1:]
        while words and DURATION_RX.match(words[0]):
            words = words[1:]
    return words


def failing_checks(rollup: list[dict]) -> list[str]:
    """Names of checks that haven't passed; check runs report a conclusion, commit statuses a state."""
    bad = []
    for check in rollup:
        result = check.get("conclusion") if "conclusion" in check else check.get("state")
        if check.get("status") not in (None, "COMPLETED") or (result or "").upper() not in CHECKS_OK:
            bad.append(check.get("name") or check.get("context") or "unnamed")
    return bad


def missing_checks(rollup: list[dict], required: list[str]) -> list[str]:
    """Required checks without a success on the head commit; skipped and neutral don't count."""
    passed = {c.get("name") or c.get("context") for c in rollup
              if (c.get("conclusion") or c.get("state") or "").upper() == "SUCCESS"}
    return [name for name in required if name not in passed]


def behind_default(top: Path, seen: dict, early: tuple[str, Future] | None = None) -> str | None:
    """Why the pull request is too old to merge: its checks ran without commits now on the default branch."""
    try:
        repo = PR_URL_RX.search(seen.get("url") or "")
        head = seen.get("headRefOid")
        if not repo or not head:
            raise ValueError("no head commit or URL for the pull request")
        # `early` counts only when it compared the pull request that was read.
        same = early and seen["url"].lower().endswith(early[0])
        behind = int(early[1].result() if same else compare(top, repo.group(1), head))
    except (HookError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return tagged("SDLC-MERGE-008", "merge gate: couldn't tell whether this pull request is behind the default "
                      f"branch, so it stays open: {str(exc).splitlines()[0]}")
    if behind:
        return tagged("SDLC-MERGE-009", f"merge gate: this pull request is {behind} commits behind the default "
                      "branch. Update the branch (`gh pr update-branch <number>`), wait for the checks again, "
                      "then merge.")
    return None


@lru_cache(maxsize=None)  # per run: `decide` clears it
def git_common(where: Path) -> str:
    common = Path(run(where, "git", "rev-parse", "--git-common-dir"))
    return os.path.normcase(os.path.realpath(common if common.is_absolute() else where / common))


@lru_cache(maxsize=None)  # per run: `decide` clears it
def origin_slug(where: Path) -> str | None:
    try:
        found = REMOTE_RX.search(run(where, "git", "remote", "get-url", "origin"))
    except (HookError, OSError, subprocess.TimeoutExpired):
        return None
    return found.group(1).lower() if found else None


def started_in(top: Path | None, repo: str | None) -> bool:
    """Whether the session's start folder is a checkout or worktree of the target; unknown counts as no.

    The payload's `cwd` follows `cd`, so only `CLAUDE_PROJECT_DIR` says where the session started.
    """
    start = os.environ.get("CLAUDE_PROJECT_DIR")
    if not start or not Path(start).is_dir():
        return False
    try:
        if repo:
            return origin_slug(Path(start)) == repo.lower()
        if git_common(Path(start)) == git_common(top):
            return True
        slug = origin_slug(top)
        return slug is not None and origin_slug(Path(start)) == slug
    except (HookError, OSError, subprocess.TimeoutExpired):
        return False


def merge_words(args: list[str]) -> tuple[str | None, list[str]]:
    """(the repo a flag names, the positional words) of a `gh` command; option values are neither."""
    repo, words, i = None, [], 0
    while i < len(args):
        arg = args[i]
        short = REPO_FLAG_RX.fullmatch(arg)
        if arg == "--repo" or (short and not short.group(1)):
            repo = args[i + 1] if i + 1 < len(args) else repo
            i += 1
        elif arg.startswith("--repo="):
            repo = arg.split("=", 1)[1]
        elif short:
            repo = short.group(1)
        elif arg.startswith("-"):
            i += arg in (*PR_MERGE_VALUE_OPTIONS, "-X", "--method")
        else:
            words.append(arg)
        i += 1
    return repo, words


def merge_target(args: list[str], rest: list[str]) -> str | None:
    """owner/name when `gh pr merge` or the merge API names the repo; None means the folder's repo."""
    found = next(filter(None, map(MERGE_API_PARTS_RX.search, rest)), None)
    if found:
        return found.group(1)
    repo = merge_words(args)[0]
    if repo:
        return repo.removeprefix("https://").removeprefix("github.com/")
    url = next(filter(None, map(PR_URL_RX.search, rest)), None)
    return url.group(1) if url else None


def outside(what: str, where: str) -> str:
    return tagged("SDLC-SESSION-001", f"session gate: this session didn't start in the repo it would {what}. "
                  f"Start the session in {where} and do it there.")


def unread(why: str) -> str:
    return tagged("SDLC-MERGE-003",
                  f"merge gate: couldn't read the pull request's checks, so it stays open: {why}")


def target_rules(repo: str, folder: Path | None) -> tuple[Path, dict] | str | None:
    """(folder to run `gh` in, config) for a merge in the named repo; None when that repo has no kit.

    A checkout the session or command is in answers locally; otherwise the config is read from the repo's
    default branch. A string is why the merge stays blocked.
    """
    for start in (folder, os.environ.get("CLAUDE_PROJECT_DIR")):
        top = repo_top(Path(start)) if start else None
        if top and origin_slug(top) == repo.lower():
            return top, config(top)
    where = folder if folder and folder.is_dir() else Path.cwd()
    try:
        content = run(where, "gh", "api", f"repos/{repo}/contents/{CONFIG}", "--jq", ".content")
        return where, yamlite.loads(base64.b64decode(content).decode("utf-8"))
    except HookError as exc:
        return None if "404" in str(exc) else unread(str(exc).splitlines()[0])
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return unread(str(exc).splitlines()[0])


def mcp_gate(args: dict, cwd: str) -> str | None:
    owner, name = args.get("owner"), args.get("repo")
    if not owner or not name:
        return unread("the call names no `owner` and `repo`.")
    repo = f"{owner}/{name}"
    rules = target_rules(repo, Path(cwd))
    if rules is None or isinstance(rules, str):
        return rules
    number = str(args.get("pullNumber") or "")
    if not re.fullmatch(r"[1-9]\d*", number):
        return unread("the call names no `pullNumber`.")
    words = ["pr", "merge", number]
    return checked_merge(rules[0], [*words, "-R", repo], words, rules[1])


def compare(top: Path, repo: str, head: str) -> str:
    # `HEAD` in a compare is the repository's default branch.
    return run(top, "gh", "api", f"repos/{repo}/compare/HEAD...{head}", "--jq", ".behind_by")


def checked_merge(top: Path, args: list[str], rest: list[str], conf: dict | None = None) -> str | None:
    """Agents merge a pull request once every check passed, with a success for each of `merge_checks`,
    and while it isn't behind the default branch.

    One labeled `needs-human:merge` or `hold` is never theirs to merge.
    """
    if "--admin" in args:
        return tagged("SDLC-MERGE-001", "merge gate: `--admin` skips branch protection; agents never use it.")
    if rest[:1] == ["api"]:
        found = next(filter(None, map(MERGE_API_PARTS_RX.search, rest)), None)
        if found is None:
            return tagged("SDLC-MERGE-002",
                          "merge gate: merge with `gh pr merge <number>` so the checks can be read first.")
        repo, pr = found.group(1), found.group(2)
    else:
        repo = merge_target(args, rest)
        pr = rest[2] if len(rest) > 2 else None
    view = ["gh", "pr", "view", *([pr] if pr else []), *(["-R", repo] if repo else []),
            "--json", "statusCheckRollup,labels,headRefOid,url"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        # With the number known, the comparison runs while the pull request is read.
        number = pr if pr and pr.isdigit() else None
        slug = (repo or origin_slug(top)) if number else None
        early = (f"github.com/{slug}/pull/{number}".lower(),
                 pool.submit(compare, top, slug, f"pull/{number}/head")) if slug else None
        try:
            seen = json.loads(run(top, *view))
            rollup = seen.get("statusCheckRollup") or []
        except (HookError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
            return unread(str(exc).splitlines()[0])
        waits = [label.get("name") for label in seen.get("labels") or [] if label.get("name") in WAIT_LABELS]
        if waits:
            return tagged("SDLC-MERGE-004", f"merge gate: this pull request is labeled `{waits[0]}`, so it is the "
                          "owner's to merge. Leave the label on.")
        if not rollup:
            return tagged("SDLC-MERGE-005",
                          "merge gate: no checks have run on this pull request yet. Wait for them, then merge.")
        bad = failing_checks(rollup)
        if bad:
            return tagged("SDLC-MERGE-006", f"merge gate: these checks haven't passed: {', '.join(bad)}. "
                          "Wait for running ones, fix failures, then merge.")
        conf = config(top) if conf is None else conf
        required = (conf.get("lifecycle") or {}).get("merge_checks") or []
        missing = missing_checks(rollup, [required] if isinstance(required, str) else required)
        if missing:
            return tagged("SDLC-MERGE-007", "merge gate: required checks without a success on the latest commit: "
                          f"{', '.join(missing)}. They were skipped or never ran; get them to run (`merge_checks` "
                          "in .pm/config.yaml), then merge.")
        return behind_default(top, seen, early)


def merge_command_gate(folder: Path | None, args: list[str], rest: list[str], in_kit: bool,
                       variables: dict[str, str]) -> str | None:
    """The checks for one `gh` merge, under the rules of the repo it merges in."""
    repo = merge_target(args, rest)
    named = repo or variables.get("GH_REPO")
    if (folder is None and in_kit) or (named and "$" in named):
        return unknown_folder()
    top = repo_top(folder) if folder else None
    if not named:
        return checked_merge(top, args, rest) if top else None
    rules = target_rules(named, folder)
    if isinstance(rules, str):
        return rules
    if rules is None:
        if top is None:
            return None
        rules = top, {}  # from a kit repo, a merge elsewhere still needs green checks
    return checked_merge(rules[0], args if repo else [*args, "-R", named], rest, rules[1])


def merge_gate(command: str, folder: Path | None, in_kit: bool,
               variables: dict[str, str] | None = None) -> str | None:
    """In a repo with the kit, agents merge pull requests once checks pass and never push to main.

    `in_kit` says whether the session is in such a repo; only then does an unknown folder block.
    """
    variables = {} if variables is None else variables
    branches: dict[Path, str | None] = {}

    def branch_of(top: Path) -> str | None:
        if top not in branches:
            try:
                branches[top] = run(top, "git", "symbolic-ref", "--short", "-q", "HEAD")
            except HookError:
                branches[top] = None  # detached
        return branches[top]

    loops: dict[str, list[str]] = {}
    for words in segments(command):
        header = loop_header(words)
        if header:
            forget(header[0], variables, loops)
            if header[1] is not None:
                loops[header[0]] = header[1]
            continue
        if words[0] == "done":
            for name in list(loops):
                forget(name, variables, loops)
            continue
        if words[0] == "read":
            for name in (w for w in words[1:] if re.fullmatch(r"\w+", w)):
                forget(name, variables, loops)
            continue
        words = strip(words, variables)
        if not words:
            continue
        name, args = program(words[0]), words[1:]
        if name in CD_WORDS:
            folder = move(folder, next((a for a in args if not a.startswith("-")), "."))
        elif name in SHELLS:
            for inner in (a for a in args if " " in a):
                reason = merge_gate(inner, folder, in_kit, variables)
                if reason:
                    return reason
        elif name == "gh":
            rest = merge_words(args)[1]
            if rest[:2] == ["pr", "merge"] or (rest[:1] == ["api"] and any(map(MERGE_API_RX.search, rest))):
                reason = merge_command_gate(folder, args, rest, in_kit, variables)
                if reason:
                    return reason
        elif name == "git":
            where = folder
            while args and args[0].startswith("-"):
                if args[0] == "-C" and len(args) > 1:
                    where = move(where, args[1])
                args = args[2:] if args[0] in GIT_VALUE_OPTIONS else args[1:]
            if where is None and in_kit and args and args[0] == "push" and push_gate(args[1:], MAIN[0], loops):
                return unknown_folder()
            top = repo_top(where) if args and where else None
            if top is None:
                continue
            if args[0] in ("checkout", "switch"):
                branches[top] = switched(args[1:], branch_of(top))
            elif args[0] == "push":
                reason = push_gate(args[1:], branch_of(top), loops)
                if reason:
                    return reason
    return None


def deploys(command: str, patterns: list[str], variables: dict[str, str] | None = None) -> bool:
    """Whether a simple command in the line runs a deploy, rather than only mentioning one (`grep deploy`)."""
    variables = {} if variables is None else variables
    for words in segments(command):
        words = strip(words, variables)
        if not words:
            continue
        name = program(words[0])
        if name in READERS or (name == "git" and len(words) > 1 and words[1] in GIT_READERS):
            continue
        if name in SHELLS:  # `bash -c "<line>"` is judged by its line, `bash deploy.sh` by its words
            inner = [w for w in words[1:] if " " in w]
            if any(deploys(line, patterns, variables) for line in inner):
                return True
            words = [w for w in words if w not in inner]
        if any(re.search(p, " ".join(words)) for p in patterns):
            return True
    return False


def ship_window(top: Path) -> float:
    """Seconds left in the deploy window `pm ship` opened for this clone; 0 when closed."""
    common = Path(run(top, "git", "rev-parse", "--git-common-dir"))
    path = (common if common.is_absolute() else top / common) / SHIP_FILE
    try:
        until = float(json.loads(path.read_text(encoding="utf-8")).get("until", 0))
    except (OSError, ValueError, AttributeError):
        return 0.0
    return max(0.0, until - time.time())


def ship_gate(command: str, folder: Path) -> str | None:
    """`pm ship` opens deploys, so it too runs only from a session started in that repo."""
    variables: dict[str, str] = {}
    for words in segments(command):
        words = strip(words, variables)
        if not words:
            continue
        if program(words[0]) in CD_WORDS:
            folder = move(folder, next((a for a in words[1:] if not a.startswith("-")), ".")) or folder
            continue
        if program(words[0]) in READERS:  # `echo pm ship` only mentions it
            continue
        if program(words[0]) in SHELLS:
            for inner in (a for a in words[1:] if " " in a):
                reason = ship_gate(inner, folder)
                if reason:
                    return reason
        for i, word in enumerate(words[:-1]):
            if program(word) == "pm" and words[i + 1] == "ship":
                rest = words[i + 2:]
                named = next((rest[j + 1] for j, a in enumerate(rest[:-1]) if a == "--repo-dir"), None)
                named = named or next((a.split("=", 1)[1] for a in rest if a.startswith("--repo-dir=")), ".")
                top = repo_top(move(folder, named) or folder)
                if top and not started_in(top, None):
                    return outside("ship", str(top))
    return None


def release_gate(top: Path, command: str, conf: dict, session_only: bool = False) -> str | None:
    patterns = (conf.get("lifecycle") or {}).get("deploy_commands") or []
    if not patterns or not deploys(command, patterns):
        return None
    if not started_in(top, None):
        return outside("deploy", str(top))
    if session_only or ship_window(top) > 0:
        return None
    return tagged("SDLC-RELEASE-001", "release gate: deploys wait for the owner's approval. Once they give it, run "
                  '`pm ship --repo-dir <this checkout> --quote "<their words>"`, then deploy.')


def after_edit(tool: str, args: dict, before: str) -> tuple[str, str]:
    """(whole text after the edit, only the text being added)."""
    if tool == "Write":
        return args.get("content", ""), args.get("content", "")
    if tool == "NotebookEdit":
        return before, args.get("new_source", "")
    text, added = before, []
    for edit in (args.get("edits") or []) if tool == "MultiEdit" else [args]:
        old, new = edit.get("old_string", ""), edit.get("new_string", "")
        added.append(new)
        if not old:
            text = new
        elif old in text:
            text = text.replace(old, new) if edit.get("replace_all") else text.replace(old, new, 1)
    return text, "\n".join(added)


def ignored(top: Path, rel: str) -> bool:
    try:
        r = subprocess.run(["git", "check-ignore", "-q", "--", rel], cwd=top, capture_output=True,
                           timeout=GH_TIMEOUT_S, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def decide_edit(tool: str, args: dict, cwd: str) -> str | None:
    path = args.get("file_path") or args.get("notebook_path")
    if not path:
        return None
    target = Path(os.path.realpath(path if os.path.isabs(path) else os.path.join(cwd, path)))
    top = repo_top(target.parent)
    if top is None:
        return None
    rel = target.relative_to(top).as_posix()
    conf = config(top)
    hits = [p for p in (conf.get("lifecycle") or {}).get("protected_paths") or [] if fnmatch.fnmatch(rel, p)]
    notice = Notice(tagged("SDLC-PATH-001", f"protected path: {rel} matches `{hits[0]}` in {CONFIG}. Allowed; "
                           "make sure the change is intended.")) if hits else None
    if fnmatch.fnmatch(target.name, ENV_FILES) and ignored(top, rel):
        return notice  # local settings git never sees; setup writes keys here
    before = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
    _, added = after_edit(tool, args, before)
    if any(rx.search(added) for rx in SECRET_RXS):
        return tagged("SDLC-SECRET-001",
                      "secret: this edit looks like it contains a key or password; use an environment variable.")
    return notice


def decide_shell(command: str, cwd: str, session_only: bool = False) -> str | None:
    repos = command_repos(command, cwd)
    reason = None if session_only else merge_gate(command, Path(cwd), repo_top(Path(cwd)) is not None)
    reason = reason or ship_gate(command, Path(cwd))
    if reason:
        return reason
    for top in repos:
        reason = release_gate(top, command, config(top), session_only)
        if reason:
            return reason
    return None


def decide(payload: dict, session_only: bool = False) -> str | None:
    """Why the call is denied, a `Notice` when it only warns, else None.

    `session_only` leaves every check but the ship and deploy session gate to the repo's kit hook.
    """
    origin_slug.cache_clear()
    git_common.cache_clear()
    tool, args = payload.get("tool_name"), payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()
    if tool in EDIT_TOOLS:
        return None if session_only else decide_edit(tool, args, cwd)
    if MCP_MERGE_RX.match(tool or ""):
        return None if session_only else mcp_gate(args, cwd)
    if tool in SHELL_TOOLS:
        return decide_shell(args.get("command") or "", cwd, session_only)
    return None


def same_path(a: Path | str, b: Path | str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def registered(project: Path, files: tuple[str, ...], mode: str, tool: str) -> bool:
    """Whether the project's settings send this tool to its kit copy in this mode.

    False when any of the files can't be read as settings: the caller then checks too.
    """
    if not (project / HOOK_DIR / "lifecycle.py").is_file():
        return False
    found = False
    try:
        for name in files:
            path = project / ".claude" / name
            if not path.exists():
                continue
            settings = json.loads(path.read_text(encoding="utf-8-sig"))
            for group in settings.get("hooks", {}).get(EVENTS[mode], []):
                matcher = group.get("matcher") or "*"
                if matcher != "*" and not re.fullmatch(matcher, tool):
                    continue
                commands = (hook.get("command", "") for hook in group["hooks"])
                found = any(HOOK_DIR in c and MODE_RXS[mode].search(c) for c in commands) or found
    except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error):
        return False
    return found


def plugin_steps_aside(mode: str, tool: str) -> bool:
    """Whether this is the plugin's copy and the project's own hook already handles this call's checks."""
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    if not project or not PLUGIN_MANIFEST.is_file():
        return False
    return registered(Path(project), ("settings.json", "settings.local.json"), mode, tool)


def left_to_repo_hook(top: Path, tool: str) -> bool:
    """Whether this is another copy than the repo's own `post` hook, and that one covers this edit.

    A repo's settings load only for a session whose project folder is the repo itself.
    """
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    if not project or not same_path(project, top) or same_path(HERE, top / HOOK_DIR):
        return False
    return registered(top, ("settings.json",), "post", tool)


def lint(payload: dict) -> str | None:
    """Run the configured lint commands on the edited file; returns the failure text."""
    args = payload.get("tool_input") or {}
    path = args.get("file_path") or args.get("notebook_path")
    if payload.get("tool_name") not in EDIT_TOOLS or not path:
        return None
    path = path if os.path.isabs(path) else os.path.join(payload.get("cwd") or os.getcwd(), path)
    top = repo_top(Path(path).parent) if os.path.isfile(path) else None
    rules = (config(top).get("lifecycle") or {}) if top else {}
    if Path(path).suffix not in (rules.get("lint_extensions") or []):
        return None
    if left_to_repo_hook(top, payload["tool_name"]):
        return None
    problems = []
    for command in rules.get("lint") or []:
        words = [w.replace("{file}", str(path)) for w in shlex.split(command)]
        try:
            run(top, *words, timeout=LINT_TIMEOUT_S)
        except (HookError, OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f"{command}: {exc}")
    return tagged("SDLC-LINT-001", "\n".join(problems)) if problems else None


def expire() -> None:
    """Block a call whose checks are still running; exits at once, whatever the main thread waits on."""
    print(tagged("SDLC-HOOK-002", f"pm lifecycle pre hook took over {PRE_DEADLINE_S} s. Try again."),
          file=sys.stderr, flush=True)
    os._exit(2)


def main(mode: str) -> int:
    global DEADLINE
    if mode == "post":
        return handle(mode)
    timer = threading.Timer(PRE_DEADLINE_S, expire)
    timer.daemon = True
    timer.start()
    DEADLINE = time.monotonic() + PRE_DEADLINE_S - DEADLINE_MARGIN_S
    try:
        return handle(mode)
    finally:
        DEADLINE = None
        timer.cancel()


def handle(mode: str) -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        aside = plugin_steps_aside("post" if mode == "post" else "pre", payload.get("tool_name") or "")
        if mode == "post":
            result = None if aside else lint(payload)
        else:
            result = decide(payload, session_only=aside)
    except Exception as exc:  # pre fails closed; post can't undo the edit, so it only reports
        if mode == "post":
            print(f"pm lifecycle {mode} hook failed: {exc}", file=sys.stderr)
            return 1
        print(tagged("SDLC-HOOK-001", f"pm lifecycle {mode} hook failed: {exc}"), file=sys.stderr)
        return 2
    if not result:
        return 0
    if mode == "post":
        print(result, file=sys.stderr)
        return 2
    # A warning sets no permission decision, so the usual permission rules still apply.
    output = ({"additionalContext": result} if isinstance(result, Notice)
              else {"permissionDecision": "deny", "permissionDecisionReason": result})
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **output}}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "pre"))
