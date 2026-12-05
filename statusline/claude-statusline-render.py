#!/usr/bin/env python3
# claude-statusline: the renderer (one core for Linux / WSL / macOS / Windows).
#
# Reads Claude Code's JSON payload from stdin and prints the status line:
# workspace / git branch / model / context usage / rate-limit info. If
# claude-buddy (https://github.com/1270011/claude-buddy) is installed AND its
# buddy-status.sh is present (Linux/macOS only — buddy doesn't support Windows),
# the info is woven into the empty left margin of the buddy's ASCII art.
# Otherwise it renders as a clean single line.
#
# Pure python3, no third-party dependencies. git is optional (branch detection).
# Thin platform launchers (statusline.sh / statusline.ps1) just locate python and
# exec this file, so the logic lives here once instead of in two languages.
#
# https://github.com/archius11/claude-statusline                     MIT License

import datetime
import glob
import hashlib
import io
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata

# Emit/consume UTF-8 regardless of the platform's default code page, so the
# box-drawing (█░⎇), Braille (⠀) and emoji (🔴🟢) glyphs survive on Windows
# consoles, and so non-ASCII workspace paths in the stdin payload (e.g. a
# Cyrillic / CJK username or project name) decode correctly instead of turning
# into mojibake or breaking the JSON parse.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
try:
    sys.stdin.reconfigure(encoding="utf-8")
except Exception:
    pass

# On Windows, keep git / buddy subprocesses from flashing a console window.
# A no-op (0) everywhere else.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

BRAILLE = "⠀"  # U+2800 Braille blank, buddy pads art lines with this.
DOLLAR = "$"   # literal now that this is a real file, not a bash-quoted string.
BOLD = "\033[1m"
DIM = "\033[2m"
RST = "\033[0m"
GRN = "\033[32m"
YLW = "\033[33m"
RED = "\033[31m"


def num(v):
    # Coerce a JSON value to a float, or None when it isn't numeric. Claude Code
    # sends percentages / timestamps / sizes as numbers, but if a future payload
    # variant sends one as a string we must degrade, never crash mid-render.
    # NaN / Infinity are rejected too: json.loads accepts those literals, but
    # they would later blow up int(round(...)) / int(size) with ValueError /
    # OverflowError, so we treat them as "not a usable number".
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def clean(s):
    # Strip control characters (including ESC, 0x1b) from untrusted strings
    # before we wrap them in our own ANSI colour codes. A workspace path or git
    # branch name can legally contain raw escape bytes on Unix; left unfiltered
    # they would inject terminal escape sequences (cursor moves, title/clipboard
    # OSC, colour resets) straight into the status line. Tabs are dropped too so
    # they can't throw off the column arithmetic below.
    return "".join(ch for ch in s if ord(ch) >= 0x20 and ord(ch) != 0x7f)


def vlen(s):
    # Visual column width of a string: East-Asian Wide / Fullwidth code points
    # (CJK, fullwidth forms) occupy two terminal columns, everything else one.
    # Used so a wide character in a path / branch name doesn't over-pad and
    # shift the buddy art (the 🔴/🟢 emoji are width-counted separately inline).
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def cpct(p):
    # Traffic-light colour for a 0-100 percentage.
    if p >= 80:
        return RED
    if p >= 50:
        return YLW
    return GRN


def bar(p, w=10):
    # A w-wide filled/empty block bar for percentage p.
    p = max(0, min(100, int(p)))
    f = p * w // 100
    return "█" * f + "░" * (w - f)


def fmtsz(n):
    # Human-readable token count: 1000000 -> '1M', 200000 -> '200K'.
    if not n:
        return ""
    n = int(n)
    if n >= 1_000_000:
        w, f = n // 1_000_000, (n % 1_000_000) // 100_000
        return f"{w}.{f}M" if f else f"{w}M"
    return f"{n // 1000}K"


def context_tokens(ctx):
    # Tokens currently in the context window, from the last API response:
    # input + cache writes + cache reads of 'current_usage'. Returns None when
    # it isn't reported (older Claude Code, before the first response, right
    # after /compact), so the caller can fall back.
    #
    # We sum current_usage instead of reading 'total_input_tokens': the docs
    # define the latter as exactly this sum today, but older Claude Code used
    # the same name for a cumulative per-session counter, which would be wrong.
    usage = ctx.get("current_usage")
    if not isinstance(usage, dict):
        return None
    total = 0
    for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        value = num(usage.get(key))
        if value is not None and value > 0:
            total += value
    return int(total) if total > 0 else None


def compact_window(tokens, pct, ctx_size):
    # The window 'used_percentage' is measured against. Claude Code reports the
    # percentage against the AUTO-COMPACT window (400K by default on 1M models,
    # or whatever /autocompact set), not against context_window_size, and it
    # doesn't report that window itself. So we recover it as tokens / percent.
    #
    # The percentage arrives as a whole number, so the raw estimate is fuzzy
    # (62850 tokens at 16% -> 392.8K). The true percentage lies within about one
    # point of the reported one, which bounds the real window; inside those bounds
    # we pick the roundest value (multiple of 100K, then 50K, 10K, 1K) nearest
    # the estimate, which lands on the real setting (400K) and keeps it stable.
    if not tokens or not pct or pct <= 0:
        return None
    estimate = tokens * 100 / pct
    low = tokens * 100 / (pct + 1)
    high = tokens * 100 / (pct - 1) if pct > 1 else estimate * 4
    window = None
    # The likely settings win when they fit: the full window (auto-compact off
    # or '/autocompact 1M') and the 400K 'auto' default. This matters early in
    # a session, when the low percentage leaves the bounds wide.
    likely = [w for w in (ctx_size, 400_000)
              if w and low <= w <= high and (not ctx_size or w <= ctx_size)]
    if likely:
        return int(min(likely, key=lambda c: abs(c - estimate)))
    for step in (100_000, 50_000, 10_000, 1_000):
        first = -(-int(low) // step) * step  # smallest multiple of step >= low
        candidates = range(first, int(high) + 1, step)
        if len(candidates):
            window = min(candidates, key=lambda c: abs(c - estimate))
            break
    if window is None:
        window = int(round(estimate))
    # Claude Code caps the auto-compact window at the model's context window.
    if ctx_size and window > ctx_size:
        window = int(ctx_size)
    return window


def fmtrst(ts, win):
    # Time left until a rate-limit window resets, as '1.5h' or '2.3d'.
    ts = num(ts)
    if not ts:
        return ""
    left = max(0, int(ts - datetime.datetime.now(datetime.timezone.utc).timestamp()))
    h = left / 3600
    if win == 604800 and h >= 24:
        d = h / 24
        return f"{d:.1f}d"
    return f"{h:.1f}h"


def burn(used, ts, win):
    # Burn-rate flag for a rate-limit window: are you on track to hit 100%
    # BEFORE it resets? Everything comes straight from stdin (used_percentage +
    # resets_at) plus the fixed window length 'win' (5h = 18000s, 7d = 604800s).
    #
    #   time_left = resets_at - now        # seconds until the window resets
    #   elapsed   = win - time_left        # seconds already spent in the window
    #
    # Compare your real spend rate (used / elapsed) with the even rate that lands
    # exactly on 100% at reset (100 / win). Burning faster means you run out
    # early -> 🔴; on pace or with room to spare -> 🟢. This is the same test as
    # the 'eta < time_left' ETA framing, just rearranged to avoid any division
    # (so used = 0 falls out as a plain 🟢 with no divide-by-zero).
    used = num(used)
    ts = num(ts)
    if used is None or ts is None:
        return ""
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    time_left = ts - now
    if time_left <= 0:
        return ""  # window already at / past its reset: nothing to flag
    elapsed = win - time_left
    if elapsed <= 0:
        return ""  # window just opened (or clock skew): too early to judge a rate
    return "🔴" if used * win > 100 * elapsed else "🟢"


def _git_dir(cwd):
    # Walk upward the same way `git rev-parse` does: the repo root can be
    # several levels above the working directory.
    d = os.path.abspath(cwd)
    while True:
        g = os.path.join(d, ".git")
        if os.path.isdir(g):
            return g
        if os.path.isfile(g):
            # Worktree or submodule: a one-line "gitdir: <path>" pointer.
            try:
                with io.open(g, encoding="utf-8", errors="replace") as f:
                    line = f.readline().strip()
            except OSError:
                return ""
            if line.startswith("gitdir:"):
                p = line[7:].strip()
                if not os.path.isabs(p):
                    p = os.path.join(d, p)
                return os.path.normpath(p)
            return ""
        parent = os.path.dirname(d)
        if parent == d:
            return ""
        d = parent


def _branch_from_head(cwd):
    # `git rev-parse --abbrev-ref HEAD` costs a whole process (on Windows also
    # a conhost and an antivirus scan), and the answer is one short line in
    # .git/HEAD. Read it directly -- git isn't needed for this at all.
    g = _git_dir(cwd)
    if not g:
        return ""
    try:
        with io.open(os.path.join(g, "HEAD"), encoding="utf-8", errors="replace") as f:
            head = f.readline().strip()
    except OSError:
        return ""
    if head.startswith("ref:"):
        ref = head[4:].strip()
        # Slice the prefix off, don't take the last path segment: a branch
        # named feature/foo must stay feature/foo, not collapse to foo.
        if ref.startswith("refs/heads/"):
            return ref[len("refs/heads/"):]
        return ref
    # Detached HEAD (rebase / bisect / a checked-out tag or commit): bare SHA.
    if len(head) >= 7 and all(c in "0123456789abcdef" for c in head.lower()):
        return "@" + head[:7]
    return ""


def _git_exe():
    # Git for Windows puts launchers on PATH (Git\cmd\git.exe, Git\bin\git.exe)
    # that only start the real <Git>\<mingw>\bin\git.exe as a second process.
    # Calling the real one directly saves that extra wrapper on every status.
    found = shutil.which("git")
    if os.name != "nt" or not found:
        return found or "git"
    d = os.path.dirname(os.path.abspath(found))
    if os.path.basename(d).lower() in ("cmd", "bin"):
        root = os.path.dirname(d)
        for sub in ("ucrt64", "mingw64", "clangarm64", "mingw32"):
            real = os.path.join(root, sub, "bin", "git.exe")
            if os.path.isfile(real):
                return real
    return found


def git_info(cwd):
    # Current branch and whether the working tree has uncommitted changes.
    #
    # The branch is read live from .git/HEAD on every tick: it's one short
    # file read, no process, so there's nothing worth caching (and a cached
    # branch would lag a checkout by up to the TTL).
    #
    # The dirty flag is the only part that needs git: one `git status` at most
    # once per GIT_CACHE_TTL, cached in a temp file keyed by the directory.
    # Every failure degrades to empty values, never a crash.
    branch = _branch_from_head(cwd)  # no spawn: reads .git/HEAD directly
    if not branch:
        return branch, False

    # Must stay ABOVE the statusLine refreshInterval (60s, the minimum we
    # allow), or every timer tick misses the cache and forks git again --
    # this has already regressed once when the interval changed without
    # touching this constant.
    GIT_CACHE_TTL = 90
    key = hashlib.sha256(cwd.encode("utf-8", "replace")).hexdigest()[:16]
    cache_path = os.path.join(tempfile.gettempdir(), f"claude-statusline-git.{key}.json")

    # Fresh cache wins outright.
    try:
        if time.time() - os.path.getmtime(cache_path) < GIT_CACHE_TTL:
            with open(cache_path, encoding="utf-8") as f:
                c = json.load(f)
            return branch, bool(c.get("dirty", False))
    except Exception:
        pass  # missing / stale / unreadable -> fall through to a live read

    # A hard timeout on the git call: on a huge or network-mounted (WSL /mnt,
    # SMB) repo a single status can stall for seconds; an unbounded call would
    # let blocked processes pile up. On timeout we degrade to clean.
    GIT_TIMEOUT = 3
    # One call instead of two (was `diff --quiet` + `diff --cached --quiet`):
    # any output means something changed, staged or not. -uno keeps untracked
    # files out of it, mirroring the old `git diff` behaviour.
    # --no-optional-locks keeps git from touching the index, so a background
    # tick never contends for index.lock with the user's own git commands.
    # Bytes, not text: with core.quotePath=false paths come as UTF-8, and the
    # locale codec (cp1251 on Windows) fails on them -> always "clean".
    try:
        out = subprocess.check_output(
            [_git_exe(), "--no-optional-locks", "-C", cwd, "status", "--porcelain", "-uno"],
            stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW,
            timeout=GIT_TIMEOUT)
        dirty = bool(out.strip())
    except Exception:
        dirty = False

    # Persist the result (atomically; a non-writable temp dir just means no cache).
    try:
        tmp = cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"dirty": dirty}, f)
        os.replace(tmp, cache_path)
    except Exception:
        pass

    return branch, dirty


def _sweep_stale_temp_files():
    # Best-effort sweep of stale cache files. One file is created per distinct
    # working directory and the TTL only governs freshness, not lifetime, so
    # nothing else ever deletes them; on a %TEMP% that isn't cleared on reboot
    # (Windows) heavy multi-project use would otherwise accumulate them forever.
    # We only ever touch our own prefix, and at most once per _SWEEP_EVERY
    # seconds: a stamp file's mtime records the last sweep, so the per-tick
    # cost is one stat() instead of three directory globs.
    _SWEEP_EVERY = 3600
    stamp = os.path.join(tempfile.gettempdir(), "claude-statusline-sweep.stamp")
    try:
        if time.time() - os.path.getmtime(stamp) < _SWEEP_EVERY:
            return
    except OSError:
        pass  # no stamp yet -> sweep now
    try:
        with open(stamp, "w"):
            pass  # create / bump mtime before sweeping, so a crash can't loop
    except OSError:
        return  # temp dir not writable: nothing we could delete either
    try:
        cutoff = time.time() - 86400  # a day of staleness is plenty to keep
        patterns = (
            os.path.join(tempfile.gettempdir(), "claude-statusline-*.json"),
            # The tick lock/frame key includes the session id (see _tick_paths),
            # so every finished session leaves its own pair of files behind --
            # sweep those too.
            os.path.join(tempfile.gettempdir(), "claude-statusline-tick.*.last"),
            os.path.join(tempfile.gettempdir(), "claude-statusline-tick.*.lock"),
        )
        for pattern in patterns:
            for stale in glob.glob(pattern):
                try:
                    if os.path.getmtime(stale) < cutoff:
                        os.remove(stale)
                except OSError:
                    pass
    except Exception:
        pass


def _runnable_buddy_status(root):
    # buddy's status script always lives at <install root>/statusline/buddy-status.sh.
    # Return it if it's present and executable, else "".
    if not root:
        return ""
    candidate = os.path.join(root, "statusline", "buddy-status.sh")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return ""


def buddy_script_from_registration():
    # The robust signal. When buddy installs, it registers itself as an MCP server
    # in Claude Code's user config, and a manual install records cwd = the clone
    # root (a plugin install records the entrypoint in args). Reading that lets us
    # find buddy-status.sh no matter where the user cloned buddy, instead of
    # guessing a handful of clone locations. The registration survives buddy
    # updates and is left untouched when we take over the statusLine (we only edit
    # settings.json), so it stays a reliable anchor.
    #
    # buddy keeps this file at $CLAUDE_CONFIG_DIR/.claude.json when that variable is
    # set, otherwise at ~/.claude.json. We mirror that exactly so we read the same
    # file buddy wrote (see claude-buddy's server/path.ts claudeUserConfigPath).
    ccd = os.environ.get("CLAUDE_CONFIG_DIR")
    if ccd:
        user_config = os.path.join(ccd, ".claude.json")
    else:
        user_config = os.path.join(os.path.expanduser("~"), ".claude.json")
    try:
        with open(user_config, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        # Missing, unreadable, or malformed: nothing to learn from, degrade quietly.
        return ""

    # Gather every claude-buddy MCP entry: the global one buddy writes, plus any
    # per-project blocks just in case. First entry that resolves to a real, runnable
    # script wins.
    entries = []
    top = (data.get("mcpServers") or {}).get("claude-buddy")
    if isinstance(top, dict):
        entries.append(top)
    for block in (data.get("projects") or {}).values():
        if isinstance(block, dict):
            per_project = (block.get("mcpServers") or {}).get("claude-buddy")
            if isinstance(per_project, dict):
                entries.append(per_project)

    for entry in entries:
        # Prefer cwd (the clone root). Otherwise derive the root from the server
        # entrypoint in args, e.g. <root>/server/index.ts -> <root>.
        roots = []
        cwd = entry.get("cwd")
        if isinstance(cwd, str):
            roots.append(cwd)
        for arg in entry.get("args") or []:
            if isinstance(arg, str) and os.path.basename(arg) in ("index.ts", "index.js"):
                roots.append(os.path.dirname(os.path.dirname(arg)))
        for root in roots:
            hit = _runnable_buddy_status(root)
            if hit:
                return hit
    return ""


def _discover_buddy_script():
    # Everything past the explicit override: fixed locations, plugin globs, the
    # MCP-registration read, and a PATH probe. Factored out so find_buddy_script
    # can cache the result — steps 4/5 here are the expensive ones.
    home = os.path.expanduser("~")
    # Honour multi-profile installs: buddy resolves paths against CLAUDE_CONFIG_DIR.
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")

    # 2) Fixed, well-known locations (the cheap fast path: no file is parsed).
    fixed = [
        os.path.join(cfg, "buddy-state", "statusline", "buddy-status.sh"),
        os.path.join(home, ".claude-buddy", "statusline", "buddy-status.sh"),
        os.path.join(home, "claude-buddy", "statusline", "buddy-status.sh"),
        os.path.join(cfg, "skills", "buddy", "statusline", "buddy-status.sh"),
    ]
    for candidate in fixed:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    # 3) Plugin install directories (path is version-stamped, so we glob).
    for pattern in (
        os.path.join(cfg, "plugins", "*", "claude-buddy", "statusline", "buddy-status.sh"),
        os.path.join(cfg, "plugins", "*", "statusline", "buddy-status.sh"),
    ):
        for candidate in glob.glob(pattern):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate

    # 4) Ask buddy where it lives: its MCP registration in Claude's user config
    #    records the install root, so we find it even in a non-standard clone dir.
    from_registration = buddy_script_from_registration()
    if from_registration:
        return from_registration

    # 5) Last resort: anything named buddy-status.sh on PATH.
    found = shutil.which("buddy-status.sh")
    if found:
        return found
    return ""


def find_buddy_script():
    # Locate claude-buddy's status script (optional). buddy is Linux/macOS only,
    # so on Windows the renderer cleanly falls back to the single line.
    #
    # 1) Explicit override: power users and tests pin an exact path. Cheap and
    #    authoritative, so it's checked first and never cached.
    override = os.environ.get("BUDDY_STATUS_SCRIPT")
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override

    # buddy doesn't support Windows. Skip auto-discovery there: nothing to find,
    # and this avoids reading Claude's user config on every tick.
    if os.name == "nt":
        return ""

    # Cache the discovery result briefly. _discover_buddy_script parses Claude's
    # ~/.claude.json (which grows large for heavy users) and probes PATH, and the
    # renderer reruns on every Claude Code event — without this a buddy-less
    # user would re-parse that file on each one. Buddy presence rarely changes mid-session, so a
    # short TTL is invisible in practice; a cached path is re-validated on read
    # so a removed buddy isn't served stale.
    BUDDY_CACHE_TTL = 30
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(
        os.path.expanduser("~"), ".claude")
    key = hashlib.sha256(cfg.encode("utf-8", "replace")).hexdigest()[:16]
    cache_path = os.path.join(tempfile.gettempdir(), f"claude-statusline-buddy.{key}.json")

    try:
        if time.time() - os.path.getmtime(cache_path) < BUDDY_CACHE_TTL:
            with open(cache_path, encoding="utf-8") as f:
                cached = json.load(f).get("script", "")
            if not cached:
                return ""  # cached "no buddy here" — the whole point of the cache
            if os.path.isfile(cached) and os.access(cached, os.X_OK):
                return cached
            # Cached path vanished: fall through and rediscover.
    except Exception:
        pass

    script = _discover_buddy_script()
    try:
        tmp = cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"script": script}, f)
        os.replace(tmp, cache_path)
    except Exception:
        pass
    return script


def run_buddy():
    # Run the buddy status script (if any) and capture its art. buddy reads its
    # own state files; it does not consume our stdin, so we hand it /dev/null.
    # Any failure (missing, not executable, errored) degrades to no art.
    script = find_buddy_script()
    if not script:
        return ""
    try:
        # Hard timeout: the renderer reruns on every event, so a buddy script that
        # blocks (lock, network, a hung bun/node child, a stray sleep) must not
        # wedge us forever and let stuck processes pile up — on timeout we just
        # drop the art and render the clean single line. TimeoutExpired is a
        # subprocess error, so the except below also kills the child for us.
        return subprocess.run(
            [script], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, creationflags=_NO_WINDOW,
            timeout=2).stdout
    except Exception:
        return ""


# Built-in safety net, used ONLY if the schema file is missing or unreadable,
# so the status line still renders. The real defaults and types live in
# claude-statusline.schema.json (the single source of truth); this just mirrors
# them as a last resort. Settings are grouped by stat: one group per segment,
# holding that segment's own 'enable' toggle plus any extra options (display
# mode, progress bar, and the token thresholds where context turns yellow / red).
SAFETY_NET = {
    "workspace": {"enable": True},
    "branch": {"enable": True, "dirty": True},
    "diff": {"enable": True},
    "model": {"enable": True, "effort": True},
    "cost": {"enable": False},
    "context": {
        "enable": True,
        "display": "percent",
        "progress_bar": True,
        "yellow": 200000,
        "red": 250000,
    },
    "five_hour": {"enable": True, "burn_rate": True},
    "seven_day": {"enable": True, "burn_rate": True},
}


def schema_defaults(schema_path):
    # Build the default config from the schema's 'default' values. Falls back to
    # the safety net if the schema can't be read or is empty.
    try:
        with open(schema_path, encoding="utf-8") as f:
            schema = json.load(f)
        defaults = {}
        for group_key, group in schema.get("groups", {}).items():
            section = {}
            for child_key, node in group.get("children", {}).items():
                section[child_key] = node.get("default")
            defaults[group_key] = section
        return defaults if defaults else json.loads(json.dumps(SAFETY_NET))
    except Exception:
        return json.loads(json.dumps(SAFETY_NET))


def load_config(path, defaults):
    # Start from the schema defaults, shallow-merge each section of the user's
    # file over them so partial / older config files keep working. A missing
    # file is created EMPTY ({}); the file holds only the keys the user has
    # overridden, so a future change to a schema default still reaches users who
    # never touched that setting (the engine writes the same sparse shape).
    cfg = json.loads(json.dumps(defaults))
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                user = json.load(f)
            for section in cfg:
                if isinstance(user.get(section), dict):
                    cfg[section].update(user[section])
        except Exception:
            pass
    elif path:
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            # Exclusive create, never "w": the renderer runs on every event, so an
            # exists()-then-open('w') would race the config engine's atomic
            # replace and truncate a config the user just saved. open(..,'x')
            # fails harmlessly (caught below) if the file appeared meanwhile.
            with open(path, "x", encoding="utf-8") as f:
                json.dump({}, f, indent=2)
                f.write("\n")
        except Exception:
            pass
    return cfg


def cfg_int(d, key, default):
    # Tolerate non-numeric values someone may have hand-typed into the config.
    try:
        return int(d.get(key, default))
    except (TypeError, ValueError):
        return default


def resolve_schema_path():
    # STATUSLINE_SCHEMA wins (tests / unusual installs); otherwise the copy that
    # sits next to this script (the installer copies it alongside).
    explicit = os.environ.get("STATUSLINE_SCHEMA")
    if explicit:
        return explicit
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "claude-statusline.schema.json")


def resolve_config_path():
    # STATUSLINE_CONFIG wins; otherwise it sits in the active Claude profile.
    explicit = os.environ.get("STATUSLINE_CONFIG")
    if explicit:
        return explicit
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(
        os.path.expanduser("~"), ".claude")
    return os.path.join(cfg_dir, "claude-statusline.config.json")


def main():
    # Claude Code's JSON arrives on stdin. INPUT_JSON is honoured as a fallback
    # so the renderer stays easy to drive directly in tests.
    raw_stdin = sys.stdin.read()
    try:
        data = json.loads(os.environ.get("INPUT_JSON") or raw_stdin)
    except Exception:
        data = {}
    # 'null', '"x"', '[1,2]' are all valid JSON but not the object we expect;
    # without this guard the first data.get(...) below raises AttributeError and
    # the whole render crashes. Degrade to empty instead.
    if not isinstance(data, dict):
        data = {}

    defaults = schema_defaults(resolve_schema_path())
    cfg = load_config(resolve_config_path(), defaults)
    # Settings are grouped by stat; each segment reads its own group below.
    ws_cfg = cfg.get("workspace", {})
    br_cfg = cfg.get("branch", {})
    diff_cfg = cfg.get("diff", {})
    md_cfg = cfg.get("model", {})
    cost_cfg = cfg.get("cost", {})
    ctx_cfg = cfg.get("context", {})
    fh_cfg = cfg.get("five_hour", {})
    sd_cfg = cfg.get("seven_day", {})

    # Normalise Windows '\' to '/' so path display and the "last two components"
    # split below behave the same on every platform.
    home = os.path.expanduser("~").replace("\\", "/")
    cwd = ((data.get("workspace") or {}).get("current_dir") or data.get("cwd", "") or "").replace("\\", "/")
    # Replace home with '~' only on a path-component boundary, so a sibling like
    # /home/archiebald isn't mangled to '~bald' when home is /home/archie.
    if home and (cwd == home or cwd.startswith(home + "/")):
        cwd_short = "~" + cwd[len(home):]
    elif home and os.name == "nt" and (
            cwd.lower() == home.lower() or cwd.lower().startswith(home.lower() + "/")):
        # Windows paths are case-insensitive; match the home prefix regardless.
        cwd_short = "~" + cwd[len(home):]
    else:
        cwd_short = cwd

    model = (data.get("model") or {}).get("display_name", "")
    # Plain slice instead of str.removeprefix so we don't silently require Python 3.9+.
    model_short = model[len("Claude "):] if model.startswith("Claude ") else model
    # Drop the window-size note from the model name to keep it short; the context
    # segment below labels the window it fills against (e.g. 'ctx 400K'), so
    # 'Opus 4.8 (1M context)' -> 'Opus 4.8'.
    paren = model_short.find(" (")
    if paren != -1 and model_short.rstrip().endswith("context)"):
        model_short = model_short[:paren].rstrip()

    # Current reasoning effort (low/medium/high/xhigh/max). Absent when the active
    # model has no effort parameter; in that case we simply skip the segment.
    effort = (data.get("effort") or {}).get("level", "") or ""

    ctx = data.get("context_window") or {}
    ctx_pct = num(ctx.get("used_percentage"))
    ctx_size = num(ctx.get("context_window_size"))

    rl = data.get("rate_limits") or {}
    fh = rl.get("five_hour") or {}
    sd = rl.get("seven_day") or {}

    # Session spend + line changes (Claude Code reports both under 'cost').
    cost_data = data.get("cost") or {}
    cost = num(cost_data.get("total_cost_usd"))
    if cost is None:
        cost = 0.0
    lines_added = int(num(cost_data.get("total_lines_added")) or 0)
    lines_removed = int(num(cost_data.get("total_lines_removed")) or 0)

    # Branch + dirty state (cached; see git_info). Skip the git work entirely when
    # neither the branch nor the dirty marker is shown.
    # The dirty '*' only ever renders inside the branch block, so the git work is
    # useful only when the branch segment itself is on. Gating on 'dirty' too
    # would keep forking git on a status line that shows none of the result.
    branch, dirty = "", False
    if cwd and br_cfg.get("enable", True):
        branch, dirty = git_info(cwd)

    # Each info segment is (ansi_text, visual_width). visual_width excludes the
    # zero-width ANSI escapes, so we can right-align against the buddy art by hand.
    info = []

    if ws_cfg.get("enable", True) and cwd_short:
        # Keep only the last two path components to stay compact.
        parts = cwd_short.split("/")
        short = clean("/".join(parts[-2:]) if len(parts) > 2 else cwd_short)
        info.append((f"{BOLD}{short}{RST}", vlen(short)))

    # Repo line: branch glyph + name (+ dirty '*') + session line diff, grouped so
    # they read as one unit, e.g. '⎇ main* +12/-3'. The diff comes from the session
    # (not git), so it can still appear on its own when there is no branch.
    repo_bits = []
    repo_w = 0
    if br_cfg.get("enable", True) and branch:
        branch = clean(branch)
        mark, mark_w = "", 0
        if br_cfg.get("dirty", True) and dirty:
            mark, mark_w = f"{YLW}*{RST}", 1
        repo_bits.append(f"{DIM}⎇{RST} {BOLD}{branch}{RST}{mark}")
        repo_w += 2 + vlen(branch) + mark_w  # '⎇ ' occupies two columns
    if diff_cfg.get("enable", True) and (lines_added or lines_removed):
        repo_bits.append(f"{GRN}+{lines_added}{RST}/{RED}-{lines_removed}{RST}")
        repo_w += 3 + len(str(lines_added)) + len(str(lines_removed))  # '+N/-M'
    if repo_bits:
        info.append((" ".join(repo_bits), repo_w + (len(repo_bits) - 1)))

    # Model line: model name, reasoning effort, session cost, joined by ' | '. Each
    # entry is collected as (text, visual_width) so the ' | ' separators (3 columns
    # each) are counted once, in one place, rather than threaded through every if.
    meta = []
    if md_cfg.get("enable", True) and model_short:
        meta.append((model_short, len(model_short)))
    if md_cfg.get("effort", True) and effort:
        # 'max effort': the level in normal weight, the word 'effort' dimmed to match
        # the 'ctx' / '5h' / '7d' labels elsewhere.
        meta.append((f"{effort} {DIM}effort{RST}", len(effort) + 1 + len("effort")))
    if cost_cfg.get("enable", False) and cost is not None:
        # Running session spend in USD, coloured like a budget gauge.
        if cost >= 10:
            cc = RED
        elif cost >= 5:
            cc = YLW
        elif cost > 0:
            cc = GRN
        else:
            cc = DIM
        cs = f"{cost:.2f}"
        meta.append((f"{cc}{DOLLAR}{cs}{RST}", 1 + len(cs)))  # '$' + digits
    if meta:
        sep = f" {DIM}|{RST} "
        text = sep.join(t for t, _w in meta)
        width = sum(w for _t, w in meta) + 3 * (len(meta) - 1)  # ' | ' is 3 columns
        info.append((text, width))

    if ctx_cfg.get("enable", True) and ctx_pct is not None:
        p = int(round(ctx_pct))
        # The bar and the percentage are Claude Code's own 'used_percentage',
        # i.e. how full the auto-compact window is. The token count and the
        # window label need care: see context_tokens / compact_window.
        tokens = context_tokens(ctx)
        if tokens is not None:
            used = tokens
            window = compact_window(tokens, ctx_pct, ctx_size) or ctx_size
        else:
            # No live token counts: older Claude Code, whose percentage is
            # against the full context window, so the old derivation holds.
            used = ctx_pct * int(ctx_size) / 100 if ctx_size else None
            window = ctx_size
        if used is not None:
            # Colour by absolute tokens used, against the configured thresholds.
            if used >= cfg_int(ctx_cfg, "red", 250000):
                c = RED
            elif used >= cfg_int(ctx_cfg, "yellow", 200000):
                c = YLW
            else:
                c = GRN
        else:
            # No window size reported, so fall back to a percentage traffic light.
            c = cpct(p)
        # Value text per display mode. 'tokens' / 'both' need the absolute token
        # count, so they fall back to plain percent when no window size is known.
        mode = ctx_cfg.get("display", "percent")
        if mode == "tokens" and used:
            value = fmtsz(used)
        elif mode == "both" and used:
            value = f"{p}% {fmtsz(used)}"
        else:
            value = f"{p}%"
        # Label with the window the bar fills against (e.g. 'ctx 400K' on a 1M
        # model with the default auto-compact window), not the model's maximum.
        sl = fmtsz(window)
        sp = f" {sl}" if sl else ""
        if ctx_cfg.get("progress_bar", True):
            # The bar carries the threshold colour; the value stays plain.
            head = f"{c}[{bar(p)}]{RST} {value}"
            bar_w = 1 + 10 + 1 + 1  # '[' + bar(10) + ']' + ' '
        else:
            # No bar to colour, so the value itself carries the colour signal.
            head = f"{c}{value}{RST}"
            bar_w = 0
        text = f"{head} {DIM}ctx{sp}{RST}"
        vw = bar_w + len(value) + 1 + 3 + len(sp)  # value + ' ' + 'ctx' + sp
        info.append((text, vw))

    fh_pct = num(fh.get("used_percentage"))
    if fh_cfg.get("enable", True) and fh_pct is not None:
        p = int(round(fh_pct))
        c = cpct(p)
        rs = fmtrst(fh.get("resets_at"), 18000)
        br = burn(fh_pct, fh.get("resets_at"), 18000) if fh_cfg.get("burn_rate", True) else ""
        ps = str(p)
        text = f"{DIM}5h{RST} {c}{ps}%{RST}"
        vw = 4 + len(ps)  # '5h ' + digits + '%'
        if rs:
            text += f" {rs}"
            vw += 1 + len(rs)
        if br:
            # The flag sits after the reset time, e.g. '5h 40% 4.5h 🔴'. The emoji
            # renders two columns wide, so it counts as 2 (plus its leading space).
            text += f" {br}"
            vw += 1 + 2
        info.append((text, vw))

    sd_pct = num(sd.get("used_percentage"))
    if sd_cfg.get("enable", True) and sd_pct is not None:
        p = int(round(sd_pct))
        c = cpct(p)
        rs = fmtrst(sd.get("resets_at"), 604800)
        br = burn(sd_pct, sd.get("resets_at"), 604800) if sd_cfg.get("burn_rate", True) else ""
        ps = str(p)
        text = f"{DIM}7d{RST} {c}{ps}%{RST}"
        vw = 4 + len(ps)  # '7d ' + digits + '%'
        if rs:
            text += f" {rs}"
            vw += 1 + len(rs)
        if br:
            # Same flag as the 5h window: after the reset time, two-column emoji.
            text += f" {br}"
            vw += 1 + 2
        info.append((text, vw))

    # buddy art (Linux/macOS only; empty on Windows -> single line below).
    buddy_output = run_buddy()
    buddy_lines = buddy_output.splitlines() if buddy_output.strip() else []

    # No buddy: single-line status.
    if not buddy_lines:
        print(f"  {DIM}|{RST}  ".join(text for text, _w in info))
        return

    # Buddy present: weave each info segment into a padded art line.
    # We only touch lines that start with the braille blank AND have enough blank
    # space to fit the segment without disturbing the right-aligned art. For each
    # blank line we place the first *still-pending* segment that fits, rather than
    # only the next one in order, so a wide segment (e.g. context) that can't fit a
    # narrow margin doesn't block the narrower trailing segments (5h / 7d) behind it.
    pending = list(info)
    out = []
    for line in buddy_lines:
        placed = False
        if pending and line.startswith(BRAILLE):
            after = line[1:]
            stripped = after.lstrip(" ")
            spaces = len(after) - len(stripped)
            for idx, (txt, vw) in enumerate(pending):
                if spaces >= vw + 2:
                    pad = " " * (spaces - vw)
                    out.append(BRAILLE + txt + pad + stripped)
                    pending.pop(idx)
                    placed = True
                    break
        if not placed:
            out.append(line)

    print("\n".join(out))


# --- Tick-overlap guard -----------------------------------------------------
# Claude Code polls the status line on a timer and does NOT wait for the
# previous tick. If a tick misses its interval, the next one starts anyway,
# and the straggler gets killed off via `taskkill /PID <pid> /T /F` (Windows;
# documented only as "Claude Code cancels the in-flight script" -- the
# mechanism itself isn't disclosed). That produces a spawn-and-kill carousel
# that never converges under load: the heavier the load, the slower the tick,
# the more overlaps. The lock makes a too-small refreshInterval harmless: while
# the previous tick is still alive, a new one instantly hands back the last
# successful frame and exits, spawning neither git nor a buddy subprocess.

_TICK_STALE = 5.0      # seconds; safety net -- the git call itself is capped
                        # at GIT_TIMEOUT (3s), so no live tick outlives that.
_LAST_MAX_AGE = 300.0   # seconds; a frame older than this is not shown --
                        # an empty status line beats a confidently stale one.


def _tick_paths(session_id):
    # The key includes the session id: a user can have several Claude Code
    # windows open against the same ~/.claude at once. With a key shared across
    # them, those sessions would (a) fight over one lock for no reason -- they
    # don't need to serialise against each other -- and (b) a yielding tick
    # would hand back ANOTHER session's frame: wrong directory, wrong branch,
    # wrong context percentage.
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(
        os.path.expanduser("~"), ".claude")
    key = hashlib.sha256(
        (cfg + "|" + (session_id or "")).encode("utf-8", "replace")).hexdigest()[:16]
    base = os.path.join(tempfile.gettempdir(), "claude-statusline-tick." + key)
    return base + ".lock", base + ".last"


def _pid_alive(pid):
    # Claude Code kills a straggling tick with taskkill /T /F, so the lock file
    # routinely outlives the process that wrote it. Ask the OS whether the PID
    # is still alive instead of waiting out the staleness window.
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False           # no such process
        except PermissionError:
            return True            # process exists, just owned by someone else
        except OSError:
            return False
        return True
    # os.kill(pid, 0) on Windows is TerminateProcess -- it would KILL the very
    # process we're asking about. OpenProcess + GetExitCodeProcess only.
    try:
        import ctypes  # lazy: paid only by the rare tick that hits the lock
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False    # no such process (or not ours to query) -- lock is unowned
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def _lock_holder_gone(lock_path):
    # The lock is up for grabs if its owner is dead, or -- a safety net for
    # when the PID couldn't be read or got reused -- if the file is older than
    # any tick could legitimately live.
    try:
        with io.open(lock_path, encoding="ascii", errors="replace") as f:
            pid = int((f.read(32) or "0").strip() or 0)
    except (OSError, ValueError):
        pid = 0
    if pid and not _pid_alive(pid):
        return True
    try:
        return time.time() - os.path.getmtime(lock_path) > _TICK_STALE
    except OSError:
        return False


def _acquire_tick_lock(lock_path):
    # O_EXCL is the atomic create: a race between two ticks has exactly one
    # winner.
    for _attempt in (0, 1):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, str(os.getpid()).encode("ascii", "replace"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            # Lock is held. A live previous tick: yield. An abandoned one: take it.
            if _lock_holder_gone(lock_path):
                try:
                    os.unlink(lock_path)
                except OSError:
                    return False
                continue  # owner is dead: retry the create
            return False
        except OSError:
            # temp dir unreachable: the lock isn't worth blocking the render over.
            return True
    return False


def _release_tick_lock(lock_path):
    try:
        os.unlink(lock_path)
    except OSError:
        pass


def _emit_last_render(last_path):
    # Having yielded the lock, show the last successful frame: the status line
    # stays meaningful instead of blanking out every time two ticks collide.
    try:
        if time.time() - os.path.getmtime(last_path) > _LAST_MAX_AGE:
            return
        with io.open(last_path, encoding="utf-8") as f:
            sys.stdout.write(f.read())
    except (OSError, ValueError):
        pass


def _render_and_cache(last_path):
    # main() prints directly, so stdout is captured here: the same text goes
    # both to the status line and to the frame cache for future yielding ticks.
    buf = io.StringIO()
    real_stdout = sys.stdout
    try:
        sys.stdout = buf
        main()
    finally:
        sys.stdout = real_stdout
    text = buf.getvalue()
    sys.stdout.write(text)
    try:
        tmp = last_path + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, last_path)
    except OSError:
        pass


def _read_payload():
    # stdin is read exactly once. main() already knows how to take its data
    # from INPUT_JSON, so what we read here is stashed there too -- that gets
    # the session_id to us without main() losing anything.
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    # INPUT_JSON set from the outside wins over stdin (that's main()'s existing
    # contract, used to drive the renderer in tests), so an override here is
    # never clobbered.
    override = os.environ.get("INPUT_JSON")
    if override:
        raw = override
    elif raw:
        os.environ["INPUT_JSON"] = raw
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            sid = data.get("session_id")
            if isinstance(sid, str):
                return sid
    except Exception:
        pass
    return ""


if __name__ == "__main__":
    _lock_path, _last_path = _tick_paths(_read_payload())
    if not _acquire_tick_lock(_lock_path):
        _emit_last_render(_last_path)   # previous tick is still alive
        sys.exit(0)
    try:
        _render_and_cache(_last_path)
        _sweep_stale_temp_files()
    except Exception:
        # Last-resort guard. The renderer is on Claude Code's per-event hot
        # path; an uncaught exception would print a traceback straight into the
        # status line. The module's contract is "degrade, never crash", so on any
        # unforeseen error we exit cleanly with no output rather than a stack dump.
        pass
    finally:
        _release_tick_lock(_lock_path)
