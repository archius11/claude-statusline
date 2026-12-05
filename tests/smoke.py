#!/usr/bin/env python3
# claude-statusline: cross-platform smoke tests.
#
# Drives the renderer and the installer through subprocess (using the current
# Python interpreter), so the SAME tests run identically on Linux, macOS and
# Windows. The buddy-weave and config-engine tests stay in CI as a Unix-only
# bash step, since buddy is Linux/macOS only.
#
# Run:  python tests/smoke.py

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SL = os.path.join(REPO, "statusline")
RENDER = os.path.join(SL, "claude-statusline-render.py")
INSTALL = os.path.join(SL, "install.py")
UNINSTALL = os.path.join(SL, "uninstall.py")
CONFIG_ENGINE = os.path.join(SL, "statusline-config.py")
SCHEMA = os.path.join(SL, "claude-statusline.schema.json")
PY = sys.executable

DEMO = ('{"workspace":{"current_dir":"/tmp/demo"},'
        '"model":{"display_name":"Claude Opus 4.8"},'
        '"context_window":{"used_percentage":12,"context_window_size":1000000}}')

_failures = []


def check(cond, msg):
    print(("PASS: " if cond else "FAIL: ") + msg)
    if not cond:
        _failures.append(msg)


def run(cmd, payload=None, env_extra=None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    # Force UTF-8 for the child's stdin/stdout: the renderer emits box-drawing /
    # emoji glyphs, and without this the test would decode them with the locale
    # code page on Windows and the bar / progress-bar assertions would misfire.
    return subprocess.run(cmd, input=payload, text=True, encoding="utf-8",
                          capture_output=True, env=env)


def _load_render():
    # Imports the renderer as a module (its filename has dashes, hence the
    # explicit loader) so the tick-lock / branch-detection helpers below can be
    # called directly. This is safe to do more than once: the module's
    # top-level code has no I/O beyond reconfiguring stdio encoding, and the
    # `if __name__ == "__main__":` guard means importing it never renders
    # anything or takes the tick lock.
    spec = importlib.util.spec_from_file_location("render_under_test", RENDER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def no_buddy(sandbox):
    # Point home / config dir at an empty sandbox and the buddy override at a
    # nonexistent path, so buddy discovery finds nothing -> clean single line.
    return {
        "CLAUDE_CONFIG_DIR": sandbox,
        "HOME": sandbox,
        "USERPROFILE": sandbox,
        "BUDDY_STATUS_SCRIPT": os.path.join(sandbox, "nope"),
        "STATUSLINE_CONFIG": os.path.join(sandbox, "cfg.json"),
        "STATUSLINE_SCHEMA": SCHEMA,
    }


def test_render_single_line():
    with tempfile.TemporaryDirectory() as sb:
        r = run([PY, RENDER], DEMO, no_buddy(sb))
        check(r.returncode == 0, "render exits 0")
        check("Opus 4.8" in r.stdout, "render shows the model name")
        check("\n" not in r.stdout.strip(), "no-buddy render is a single line")


def test_render_crash_proof():
    odd = [
        "{}",
        "not json at all",
        '{"context_window":{"used_percentage":"50","context_window_size":200000}}',
        '{"rate_limits":{"five_hour":{"used_percentage":30,"resets_at":"9999999999"}}}',
        # Valid JSON that isn't an object: must degrade, not AttributeError.
        "null",
        "[1, 2, 3]",
        '"just a string"',
        # NaN / Infinity: json.loads accepts these literals, but they used to
        # blow up int(round(...)) / int(size); num() must now reject them.
        '{"context_window":{"used_percentage":NaN,"context_window_size":200000}}',
        '{"context_window":{"used_percentage":12,"context_window_size":Infinity}}',
        '{"rate_limits":{"five_hour":{"used_percentage":Infinity,"resets_at":9999999999}}}',
    ]
    with tempfile.TemporaryDirectory() as sb:
        for payload in odd:
            r = run([PY, RENDER], payload, no_buddy(sb))
            check(r.returncode == 0, f"crash-proof exit 0 for {payload[:32]!r}")


def _count_bars(s):
    # A rendered progress bar is a '[' immediately followed by a block glyph
    # (█ / ░). ANSI escapes are '[' + digits + 'm', never '[' + a block, so this
    # counts real bars without tripping over colour codes or '2.5h'-style text.
    return sum(1 for i in range(len(s) - 1) if s[i] == "[" and s[i + 1] in "█░")


def test_render_new_options():
    # Per-stat config groups reach the renderer, and the new display / progress-bar
    # options change the output as expected.
    payload = ('{"context_window":{"used_percentage":40,"context_window_size":1000000},'
               '"rate_limits":{"five_hour":{"used_percentage":30,"resets_at":9999999999}}}')
    with tempfile.TemporaryDirectory() as sb:
        env = no_buddy(sb)
        cfgp = env["STATUSLINE_CONFIG"]

        # context.display = tokens -> show the token count instead of a percentage.
        with open(cfgp, "w") as f:
            json.dump({"context": {"display": "tokens"}}, f)
        r = run([PY, RENDER], payload, env)
        check(r.returncode == 0, "new-options render exits 0")
        check("400K" in r.stdout, "context display=tokens shows the token count")
        check("40%" not in r.stdout, "context tokens mode drops the percentage")

        # Default: one bar (context on, 5h off).
        with open(cfgp, "w") as f:
            json.dump({}, f)
        base = run([PY, RENDER], payload, env)
        check(_count_bars(base.stdout) == 1, "one progress bar by default (context)")

        # context bar off -> no bars left.
        with open(cfgp, "w") as f:
            json.dump({"context": {"progress_bar": False}}, f)
        off = run([PY, RENDER], payload, env)
        check(_count_bars(off.stdout) == 0, "context progress_bar=false removes the bar")


def test_context_against_autocompact_window():
    # Real Claude Code 2.1.336 payload (Opus 5.5, 1M model, default 'auto'):
    # used_percentage (16) is measured against the 400K auto-compact window, not
    # context_window_size. Tokens must come from current_usage (62850 -> '62K'),
    # not 16% of 1M (= 160K), and the label must name the 400K window.
    ctx = {"total_input_tokens": 62850, "total_output_tokens": 862,
           "context_window_size": 1000000, "used_percentage": 16,
           "remaining_percentage": 84,
           "current_usage": {"input_tokens": 2, "output_tokens": 862,
                             "cache_creation_input_tokens": 2516,
                             "cache_read_input_tokens": 60332}}
    payload = json.dumps({"context_window": ctx})
    with tempfile.TemporaryDirectory() as sb:
        env = no_buddy(sb)
        with open(env["STATUSLINE_CONFIG"], "w") as f:
            json.dump({"context": {"display": "both"}}, f)
        r = run([PY, RENDER], payload, env)
        check(r.returncode == 0, "auto-compact render exits 0")
        check("16% 62K" in r.stdout, "context tokens come from current_usage, not pct x 1M")
        check("160K" not in r.stdout, "no 2.5x inflated token count")
        check("ctx 400K" in r.stdout, "context label names the auto-compact window")
        check("ctx 1M" not in r.stdout, "context label is not the model maximum")

        # '/autocompact 1M': the percentage is against the full window again.
        ctx2 = dict(ctx, used_percentage=6, remaining_percentage=94)
        r = run([PY, RENDER], json.dumps({"context_window": ctx2}), env)
        check("ctx 1M" in r.stdout, "full-window auto-compact keeps the 1M label")

        # Below the 200K yellow threshold by real tokens -> green, not red.
        r = run([PY, RENDER], json.dumps({"context_window": dict(
            ctx, used_percentage=45,
            current_usage={"input_tokens": 0, "cache_read_input_tokens": 180000})}), env)
        check("\033[32m[" in r.stdout, "180K of 400K colours green (old code said 450K, red)")

    # Unit-level: the window estimate survives the whole-number percentage.
    render = _load_render()
    check(render.compact_window(62850, 16, 1000000) == 400000, "compact_window: real sample -> 400K")
    check(render.compact_window(20000, 5, 1000000) == 400000, "compact_window: early session -> 400K")
    check(render.compact_window(300000, 75, 200000) == 200000, "compact_window: capped at the model window")
    check(render.compact_window(5000, 0, 1000000) is None, "compact_window: 0% -> unknown")
    check(render.context_tokens({"current_usage": None}) is None, "context_tokens: null usage -> None")


def test_render_home_boundary():
    # Home is replaced with '~' only on a path-component boundary: a sibling
    # directory that merely shares the home prefix must not be mangled.
    with tempfile.TemporaryDirectory() as sb:
        home = os.path.join(sb, "h")
        env = no_buddy(sb)
        env["HOME"] = home
        env["USERPROFILE"] = home

        sibling = run([PY, RENDER],
                      json.dumps({"workspace": {"current_dir": home + "bald/project"}}), env)
        check(sibling.returncode == 0, "sibling-of-home render exits 0")
        check("~bald" not in sibling.stdout, "sibling dir not mangled to '~bald'")
        check("hbald/project" in sibling.stdout, "sibling path shown intact")

        inside = run([PY, RENDER],
                     json.dumps({"workspace": {"current_dir": home + "/project"}}), env)
        check("~/project" in inside.stdout, "a real child of home is shortened to '~'")


def test_config_validate_tolerates_removed_keys():
    # A config written by a PREVIOUS version may carry a setting since removed
    # from the schema (e.g. five_hour.progress_bar). validate must report it as a
    # non-fatal note and still exit 0 — and the next write must prune it.
    with tempfile.TemporaryDirectory() as sb:
        cfgp = os.path.join(sb, "cfg.json")
        with open(cfgp, "w", encoding="utf-8") as f:
            json.dump({"five_hour": {"progress_bar": True}, "context": {"yellow": 180000}}, f)
        env = {"STATUSLINE_CONFIG": cfgp, "STATUSLINE_SCHEMA": SCHEMA,
               "CLAUDE_CONFIG_DIR": sb, "HOME": sb, "USERPROFILE": sb}

        v = run([PY, CONFIG_ENGINE, "validate"], None, env)
        check(v.returncode == 0, "validate exits 0 despite a removed setting key")
        check("Traceback" not in v.stderr, "validate never dumps a traceback")
        check("not a current setting" in v.stdout, "validate notes the stale key")

        s = run([PY, CONFIG_ENGINE, "set", "yellow", "190k"], None, env)
        check(s.returncode == 0, "set applies with a stale key present")
        with open(cfgp, encoding="utf-8") as f:
            saved = json.load(f)
        check("progress_bar" not in saved.get("five_hour", {}),
              "stale five_hour.progress_bar pruned on next write")

        # A valid-JSON-but-not-an-object config fails cleanly, no traceback.
        with open(cfgp, "w", encoding="utf-8") as f:
            f.write("[1, 2, 3]")
        nv = run([PY, CONFIG_ENGINE, "validate"], None, env)
        check(nv.returncode != 0, "non-object config is rejected")
        check("Traceback" not in nv.stderr, "non-object config: friendly error, no traceback")


def test_uninstall_restores_latest_backup():
    # install (A -> primary backup) -> user switches to another tool B -> install
    # again (B -> a numbered secondary) -> uninstall must restore B, the MOST
    # recently displaced statusLine, not the stale A, and clean up all backups.
    sys.path.insert(0, SL)
    import _settings_patch as patch
    with tempfile.TemporaryDirectory() as sb:
        settings = os.path.join(sb, "settings.json")
        backup = os.path.join(sb, "sl.bak")
        A = {"type": "command", "command": "/tools/A.sh"}
        B = {"type": "command", "command": "/tools/B.sh"}
        ours = "/cfg/claude-statusline.sh"

        with open(settings, "w", encoding="utf-8") as f:
            json.dump({"statusLine": A}, f)
        patch.install(settings, ours, backup)        # A -> primary backup
        with open(settings, "w", encoding="utf-8") as f:
            json.dump({"statusLine": B}, f)           # user switches to tool B
        patch.install(settings, ours, backup)        # B -> a secondary backup
        patch.uninstall(settings, backup)

        with open(settings, encoding="utf-8") as f:
            restored = json.load(f)["statusLine"]
        check(restored == B, "uninstall restores the most recently displaced statusLine")
        leftover = [p for p in (backup, backup + ".1", backup + ".2") if os.path.exists(p)]
        check(not leftover, "all statusLine backups cleaned up on uninstall")


def test_install_uninstall_roundtrip():
    with tempfile.TemporaryDirectory() as sb:
        settings = os.path.join(sb, "settings.json")
        before = {"permissions": {"allow": ["x"]},
                  "statusLine": {"type": "command", "command": "/old/thing.sh"}}
        with open(settings, "w") as f:
            json.dump(before, f)

        env = {"CLAUDE_CONFIG_DIR": sb}
        ri = run([PY, INSTALL], env_extra=env)
        check(ri.returncode == 0, "install exits 0")

        sd = json.load(open(settings))
        check("claude-statusline" in sd.get("statusLine", {}).get("command", ""),
              "settings.json points at our launcher")

        launcher = "claude-statusline.ps1" if os.name == "nt" else "claude-statusline.sh"
        for name in ("claude-statusline-render.py", "claude-statusline.schema.json",
                     "claude-statusline.config.json", launcher):
            check(os.path.isfile(os.path.join(sb, name)), f"installed: {name}")
        check(os.path.isfile(os.path.join(sb, "claude-statusline.statusline.bak")),
              "pre-existing statusLine backed up")

        # Render through the INSTALLED renderer (verifies the copy + sibling schema).
        installed = os.path.join(sb, "claude-statusline-render.py")
        r = run([PY, installed], DEMO, {
            "CLAUDE_CONFIG_DIR": sb, "HOME": sb, "USERPROFILE": sb,
            "BUDDY_STATUS_SCRIPT": os.path.join(sb, "nope"),
        })
        check(r.returncode == 0 and "Opus 4.8" in r.stdout, "installed renderer works")

        ru = run([PY, UNINSTALL], env_extra=env)
        check(ru.returncode == 0, "uninstall exits 0")
        check(not os.path.isfile(os.path.join(sb, launcher)), f"{launcher} removed")
        check(not os.path.isfile(os.path.join(sb, "claude-statusline-render.py")),
              "renderer removed")
        check(os.path.isfile(os.path.join(sb, "claude-statusline.config.json")),
              "user config kept on uninstall")
        check(json.load(open(settings)) == before,
              "settings.json restored to its original contents")


def test_interop_buddy_statusline():
    with tempfile.TemporaryDirectory() as sb:
        settings = os.path.join(sb, "settings.json")
        before = {"statusLine": {"type": "command",
                                 "command": "/home/x/claude-buddy/statusline/buddy-status.sh",
                                 "padding": 1, "refreshInterval": 1}}
        with open(settings, "w") as f:
            json.dump(before, f)

        env = {"CLAUDE_CONFIG_DIR": sb}
        run([PY, INSTALL], env_extra=env)
        bak = json.load(open(os.path.join(sb, "claude-statusline.statusline.bak")))
        check(bak.get("command", "").endswith("buddy-status.sh"),
              "buddy statusLine preserved in backup")
        run([PY, UNINSTALL], env_extra=env)
        check(json.load(open(settings)) == before,
              "buddy statusLine restored verbatim")


def test_buddy_discovery_via_registration():
    # A buddy cloned to a non-standard directory (one our fixed paths don't guess)
    # is still found through its MCP registration in .claude.json, where buddy
    # records cwd = the clone root. Unix-only: the status script is a runnable .sh
    # and buddy is Linux/macOS only (on Windows discovery is skipped by design).
    if os.name == "nt":
        return
    with tempfile.TemporaryDirectory() as sb:
        # Clone buddy somewhere we would never guess.
        clone = os.path.join(sb, "somewhere", "odd", "claude-buddy")
        statusline_dir = os.path.join(clone, "statusline")
        os.makedirs(statusline_dir)
        script = os.path.join(statusline_dir, "buddy-status.sh")
        with open(script, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\n"
                    "cat <<'EOF'\n"
                    "⠀                .----.\n"
                    "⠀               ( o.o  )\n"
                    "⠀                 ^  ^\n"
                    "⠀                 ----\n"
                    "EOF\n")
        os.chmod(script, 0o755)

        # buddy's MCP registration points cwd at the clone root.
        with open(os.path.join(sb, ".claude.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"claude-buddy": {"command": "bun",
                       "args": [os.path.join(clone, "server", "index.ts")],
                       "cwd": clone}}}, f)

        env = {
            "CLAUDE_CONFIG_DIR": sb, "HOME": sb, "USERPROFILE": sb,
            "BUDDY_STATUS_SCRIPT": "",  # unset the override so discovery does the work
            "STATUSLINE_CONFIG": os.path.join(sb, "cfg.json"),
            "STATUSLINE_SCHEMA": SCHEMA,
        }
        r = run([PY, RENDER], DEMO, env)
        check(r.returncode == 0, "registration discovery: exits 0")
        check("o.o" in r.stdout, "registration discovery: buddy found in odd clone dir")
        check("\n" in r.stdout.strip(), "registration discovery: info woven into art")


def _git_env(ghome):
    # Isolate from the host's own git identity/config: no user.name/email is
    # required (author/committer come from env), GIT_CONFIG_NOSYSTEM skips
    # /etc/gitconfig, and pointing HOME/USERPROFILE at an empty sandbox dir
    # keeps a host ~/.gitconfig (e.g. commit.gpgsign=true) from breaking the
    # test commits below.
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "smoke", "GIT_AUTHOR_EMAIL": "smoke@test.local",
        "GIT_COMMITTER_NAME": "smoke", "GIT_COMMITTER_EMAIL": "smoke@test.local",
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": ghome, "USERPROFILE": ghome,
    })
    return env


def _git(cwd, env, *args):
    return subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd, env=env,
                          capture_output=True, text=True, check=True)


def _commit_one_file(repo, env, name="f.txt", content="1"):
    with open(os.path.join(repo, name), "w") as f:
        f.write(content)
    _git(repo, env, "add", name)
    _git(repo, env, "commit", "-q", "-m", "init")


def test_branch_detection():
    # _branch_from_head / _git_dir replace `git rev-parse --abbrev-ref HEAD`
    # (plus `--short HEAD` on detached HEAD) with a direct read of .git/HEAD.
    # Compares against real git's own answer wherever that's meaningful.
    if not shutil.which("git"):
        return
    render = _load_render()
    with tempfile.TemporaryDirectory() as sb:
        ghome = os.path.join(sb, "_ghome")
        os.makedirs(ghome)
        env = _git_env(ghome)

        repo = os.path.join(sb, "repo")
        os.makedirs(repo)
        _git(repo, env, "init", "-q")
        _commit_one_file(repo, env)
        real_branch = _git(repo, env, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

        check(render._branch_from_head(repo) == real_branch, "branch: repo root")

        sub = os.path.join(repo, "a", "b")
        os.makedirs(sub)
        check(render._branch_from_head(sub) == real_branch,
              "branch: subdir two levels down walks up to the repo root")

        _git(repo, env, "checkout", "-q", "-b", "feature/nested")
        check(render._branch_from_head(repo) == "feature/nested",
              "branch: a slash in the name is kept intact, not truncated to the last segment")

        sha = _git(repo, env, "rev-parse", "HEAD").stdout.strip()
        _git(repo, env, "checkout", "-q", sha)
        short = _git(repo, env, "rev-parse", "--short", "HEAD").stdout.strip()
        check(render._branch_from_head(repo) == "@" + short,
              "branch: detached HEAD shows '@' + the short commit, matching git's own --short")
        _git(repo, env, "checkout", "-q", "feature/nested")

        wt = os.path.join(sb, "wt")
        _git(repo, env, "worktree", "add", "-q", "-b", "wtbranch", wt)
        check(os.path.isfile(os.path.join(wt, ".git")),
              "branch: worktree sanity check -- its .git is a file, not a directory")
        check(render._branch_from_head(wt) == "wtbranch",
              "branch: worktree whose .git is a 'gitdir:' pointer file resolves correctly")

        outside = os.path.join(sb, "outside")
        os.makedirs(outside)
        check(render._git_dir(outside) == "", "branch: a non-repo directory has no .git dir")
        check(render._branch_from_head(outside) == "", "branch: a non-repo directory has no branch")

        # Dirty detection (single `status --porcelain -uno` call). Each case
        # gets its own repo, since git_info() caches its result per working
        # directory for GIT_CACHE_TTL seconds -- reusing one cwd across cases
        # here would just read back the first case's cached answer.
        clean_repo = os.path.join(sb, "clean")
        os.makedirs(clean_repo)
        _git(clean_repo, env, "init", "-q")
        _commit_one_file(clean_repo, env)
        _, clean_dirty = render.git_info(clean_repo)
        check(clean_dirty is False, "dirty: a freshly committed repo is clean")

        untracked_repo = os.path.join(sb, "untracked")
        os.makedirs(untracked_repo)
        _git(untracked_repo, env, "init", "-q")
        _commit_one_file(untracked_repo, env)
        with open(os.path.join(untracked_repo, "new.txt"), "w") as f:
            f.write("x")
        _, untracked_dirty = render.git_info(untracked_repo)
        check(untracked_dirty is False, "dirty: an untracked file alone is not dirty (-uno)")

        modified_repo = os.path.join(sb, "modified")
        os.makedirs(modified_repo)
        _git(modified_repo, env, "init", "-q")
        _commit_one_file(modified_repo, env)
        with open(os.path.join(modified_repo, "f.txt"), "w") as f:
            f.write("2")
        _, modified_dirty = render.git_info(modified_repo)
        check(modified_dirty is True, "dirty: editing a tracked file is detected")

        # Non-ASCII path with core.quotePath=false: git prints raw UTF-8, which the
        # locale codec (cp1251 on Windows) can't decode. Full renderer, UTF-8 mode off.
        cyr_repo = os.path.join(sb, "cyr")
        os.makedirs(cyr_repo)
        _git(cyr_repo, env, "init", "-q")
        _git(cyr_repo, env, "config", "core.quotePath", "false")
        _commit_one_file(cyr_repo, env, name="ИмяМодуля.bsl")
        with open(os.path.join(cyr_repo, "ИмяМодуля.bsl"), "w") as f:
            f.write("2")
        payload = json.dumps({"session_id": "smoke-cyr", "workspace": {"current_dir": cyr_repo}})
        r = run([PY, "-I", "-X", "utf8=0", RENDER], payload, no_buddy(os.path.join(sb, "cyr-home")))
        check("*" in r.stdout, "dirty: a modified file with a Cyrillic name shows '*'")


def test_windows_real_git():
    # Git for Windows launchers on PATH (Git\cmd, Git\bin) are skipped in
    # favour of the real <Git>\ucrt64\bin\git.exe. Simulated, so it runs anywhere.
    render = _load_render()
    saved_name, saved_which = os.name, render.shutil.which
    with tempfile.TemporaryDirectory() as sb:
        root = os.path.join(sb, "Git")
        real = os.path.join(root, "ucrt64", "bin", "git.exe")
        os.makedirs(os.path.dirname(real))
        open(real, "w").close()
        other = os.path.join(sb, "portable", "git.exe")
        try:
            os.name = "nt"
            for launcher in (os.path.join(root, "cmd", "git.exe"),
                             os.path.join(root, "bin", "git.exe")):
                render.shutil.which = lambda name, _p=launcher: _p
                check(render._git_exe() == real,
                      "windows: launcher " + os.path.basename(os.path.dirname(launcher))
                      + "\\git.exe resolves to the real git")
            render.shutil.which = lambda name: other
            check(render._git_exe() == other, "windows: a git outside a launcher dir is used as is")
            render.shutil.which = lambda name: None
            check(render._git_exe() == "git", "windows: no git on PATH falls back to 'git'")
        finally:
            os.name, render.shutil.which = saved_name, saved_which


def test_refresh_interval():
    # The installer writes refreshInterval 60 (countdown only needs that),
    # keeps a larger one on our own statusLine, and raises anything below 60.
    for old, expected, label in (
            (None, 60, "fresh install writes 60"),
            (1, 60, "an old refreshInterval: 1 on our statusLine is raised to 60"),
            (120, 120, "a larger refreshInterval on our statusLine is kept"),
            ("junk", 60, "a non-numeric refreshInterval falls back to 60")):
        with tempfile.TemporaryDirectory() as sb:
            settings = os.path.join(sb, "settings.json")
            if old is not None:
                with open(settings, "w") as f:
                    json.dump({"statusLine": {"type": "command",
                                              "command": "/x/claude-statusline.sh",
                                              "refreshInterval": old}}, f)
            run([PY, INSTALL], env_extra={"CLAUDE_CONFIG_DIR": sb})
            got = json.load(open(settings)).get("statusLine", {}).get("refreshInterval")
            check(got == expected, f"refreshInterval: {label} (got {got!r})")


def test_tick_lock():
    render = _load_render()
    with tempfile.TemporaryDirectory() as sb:
        lock_path = os.path.join(sb, "t.lock")

        check(render._pid_alive(os.getpid()) is True,
              "tick lock: our own pid is recognised as alive")

        check(render._acquire_tick_lock(lock_path) is True, "tick lock: a free lock is acquired")
        check(os.path.isfile(lock_path), "tick lock: acquiring creates the lock file")

        check(render._acquire_tick_lock(lock_path) is False,
              "tick lock: a lock held by a live pid is not handed over")

        render._release_tick_lock(lock_path)
        check(not os.path.exists(lock_path), "tick lock: releasing removes the lock file")

        # A pid this large is never a real running process on either platform.
        with open(lock_path, "w") as f:
            f.write("999999")
        check(render._acquire_tick_lock(lock_path) is True,
              "tick lock: a lock left by a certainly-dead pid is reclaimed")
        render._release_tick_lock(lock_path)


def test_tick_session_isolation():
    # The lock/frame key must include session_id: two Claude Code windows
    # sharing one ~/.claude must not serialise against each other or show one
    # another's frame.
    render = _load_render()
    lock_a1, last_a1 = render._tick_paths("session-a")
    lock_a2, last_a2 = render._tick_paths("session-a")
    lock_b, last_b = render._tick_paths("session-b")
    check((lock_a1, last_a1) == (lock_a2, last_a2),
          "session isolation: the same session_id maps to the same lock/frame paths")
    check(lock_a1 != lock_b and last_a1 != last_b,
          "session isolation: different session_ids map to different lock/frame paths")


def test_read_payload_stdin_and_priority():
    render = _load_render()
    real_stdin = sys.stdin
    had_override = "INPUT_JSON" in os.environ
    saved_override = os.environ.get("INPUT_JSON")
    try:
        # No INPUT_JSON set: stdin is read once and stashed into INPUT_JSON so
        # main() (which reads INPUT_JSON-or-stdin) sees the same payload.
        os.environ.pop("INPUT_JSON", None)
        sys.stdin = io.StringIO('{"session_id": "stdin-sid"}')
        sid = render._read_payload()
        check(sid == "stdin-sid", "read_payload: session_id is extracted from stdin")
        check(os.environ.get("INPUT_JSON") == '{"session_id": "stdin-sid"}',
              "read_payload: stdin contents are stashed into INPUT_JSON for main()")

        # INPUT_JSON set from the outside must win over stdin (main()'s
        # existing test-friendly contract), and must not be overwritten.
        os.environ["INPUT_JSON"] = '{"session_id": "override-sid"}'
        sys.stdin = io.StringIO('{"session_id": "stdin-sid-2"}')
        sid2 = render._read_payload()
        check(sid2 == "override-sid", "read_payload: INPUT_JSON set externally wins over stdin")
        check(os.environ.get("INPUT_JSON") == '{"session_id": "override-sid"}',
              "read_payload: an externally-set INPUT_JSON is left untouched")
    finally:
        sys.stdin = real_stdin
        if had_override:
            os.environ["INPUT_JSON"] = saved_override
        else:
            os.environ.pop("INPUT_JSON", None)


def test_isolated_mode_cyrillic_path():
    # Acceptance bar carried over from the old PowerShell shim: a working
    # directory with Cyrillic characters must render correctly. sys.std*.
    # reconfigure("utf-8") replaced the shim for this, and -I (isolated
    # interpreter mode) must not interfere with it.
    with tempfile.TemporaryDirectory() as sb:
        env = no_buddy(sb)
        payload = json.dumps({"workspace": {"current_dir": "/tmp/проект/папка"},
                               "model": {"display_name": "Claude Opus 4.8"}})
        r = run([PY, "-I", RENDER], payload, env)
        check(r.returncode == 0, "isolated mode + Cyrillic path: exits 0")
        check("проект/папка" in r.stdout, "isolated mode + Cyrillic path: renders intact")
        check("�" not in r.stdout, "isolated mode + Cyrillic path: no mojibake")


def test_stale_tick_files_swept():
    # The tick lock/frame key includes session_id, so every finished session
    # leaves its own pair of files in temp; the hourly sweep (day-old cutoff)
    # covers them too, on every platform -- it no longer depends on git running.
    with tempfile.TemporaryDirectory() as sb, tempfile.TemporaryDirectory() as tmproot:
        stale_last = os.path.join(tmproot, "claude-statusline-tick.deadbeefdeadbeef.last")
        stale_lock = os.path.join(tmproot, "claude-statusline-tick.deadbeefdeadbeef.lock")
        old = time.time() - 90000  # well past the sweep's 1-day cutoff
        for p in (stale_last, stale_lock):
            with open(p, "w") as f:
                f.write("x")
            os.utime(p, (old, old))

        env = no_buddy(sb)
        env["TMPDIR"] = tmproot
        env["TEMP"] = tmproot
        env["TMP"] = tmproot
        r = run([PY, RENDER], DEMO, env)
        check(r.returncode == 0, "stale tick sweep: render exits 0")
        check(not os.path.exists(stale_last), "stale tick sweep: .last file removed")
        check(not os.path.exists(stale_lock), "stale tick sweep: .lock file removed")


def main():
    print(f"python: {PY}")
    print(f"platform: {sys.platform} (os.name={os.name})\n")
    test_render_single_line()
    test_render_crash_proof()
    test_render_new_options()
    test_context_against_autocompact_window()
    test_render_home_boundary()
    test_branch_detection()
    test_windows_real_git()
    test_refresh_interval()
    test_tick_lock()
    test_tick_session_isolation()
    test_read_payload_stdin_and_priority()
    test_isolated_mode_cyrillic_path()
    test_stale_tick_files_swept()
    test_config_validate_tolerates_removed_keys()
    test_uninstall_restores_latest_backup()
    test_install_uninstall_roundtrip()
    test_interop_buddy_statusline()
    test_buddy_discovery_via_registration()
    print()
    if _failures:
        print(f"{len(_failures)} FAILURE(S):")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("All smoke tests passed.")


if __name__ == "__main__":
    main()
