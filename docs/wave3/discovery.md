# Wave 3 lane: discovery (linked git worktrees find the main checkout's team)

Branch `wave3/discovery`. Files changed: `src/agent_huddle/discovery.py`, `tests/test_discovery.py`.
New file: this one (`docs/wave3/discovery.md`). No new source or test files, so the bundle lists need nothing new
from this lane.

## What changes for users

Before 0.5.0, a fresh linked worktree of a bound repository (`git worktree add ../lane`) reported
`no workspace team binding`. Discovery stopped at the worktree's `.git` without reading it, and the worktree has no
`.agent-huddle/` because that directory is untracked. Every lane needed its own `team-bind`, which also left an
untracked descriptor that `git add -A` could commit.

From 0.5.0, `team-info`, `team-join` and an MCP server started with `AGENT_HUDDLE_MCP_WORKSPACE=<a worktree>` find the
main checkout's team when the worktree has no descriptor of its own:

- The result is the main checkout's binding, with one extra field: `"via_worktree": "<worktree root>"`. The field is
  present only when the binding was reached through a linked worktree. A plain repository or an unversioned tree
  returns exactly what it returned before, without the field. Read it with `.get("via_worktree")`.
- `team_file` names the main checkout's `.agent-huddle/team.json`, or a nested binding inside the main checkout:
  a subdirectory of the worktree gets the same binding as the same subdirectory of the main checkout (see below).
- A relative mailbox root (for example `.huddle`) resolves against the main checkout, never against the worktree.
- A worktree that has its own `.agent-huddle/team.json` still uses it, as before.
- `team-bind` is unchanged: run from a worktree, it binds the worktree itself.
- If anything about the pointer is wrong, discovery stops with `invalid linked worktree binding at <worktree>: <reason>`
  (exit 2, one JSON line on stderr). It never falls back to a parent directory and never guesses.
- If the main checkout has no binding, the error is the existing `no workspace team binding`.

Discovery reads the pointer files itself. It never runs git, never searches for other repositories or mailboxes,
and reads nothing beyond the one main checkout that the pointer names.

## Captured output

Real runs on macOS with git 2.52, `HOME` and `XDG_*` pointed at an empty scratch directory, and
`GIT_CONFIG_GLOBAL=/dev/null`. `agent-huddle` stands for `python -m agent_huddle` from this branch. Only one thing was
edited: the scratch prefix `/private/tmp/claude-501/.../w3b2-discovery/demo` is shortened to `/work`. Long
`command_prefix` arrays are cut where marked `…`.

Set up a repository, a mailbox inside it and a binding, then add a worktree:

```console
$ agent-huddle --root .huddle init --project app --agents planner reviewer
{"ready": true, "root": "/work/app/.huddle", "protocol_version": 1, "retention": {"retired_messages": 0, "removed_acknowledgments": 0}}
$ agent-huddle --root .huddle team-bind --project app --default-channel build --alias codex=planner
{"root": "/work/app/.huddle", "project": "app", "aliases": {"codex": "planner"}, "default_channel": "build", "team_file": "/work/app/.agent-huddle/team.json"}
$ git worktree add -q ../app-lane
```

From the worktree (`cd ../app-lane`), with no bind there:

```console
$ agent-huddle team-info
{"root": "/work/app/.huddle", "project": "app", "aliases": {"codex": "planner"}, "default_channel": "build", "team_file": "/work/app/.agent-huddle/team.json", "via_worktree": "/work/app-lane"}
[exit 0]
$ agent-huddle team-join --agent codex --session lane-chat-1
{"status": "joined", "selection": "default", "identity": "planner-build", "agent": "planner", "channel": "build", "project": "app", "root": "/work/app/.huddle", "session": "lane-chat-1", "identity_claimed": true, "peer_connection_verified": false, "command_prefix": […, "--root", "/work/app/.huddle"], "inbox_command": […, "--root", "/work/app/.huddle", "inbox", "--project", "app", "--agent", "planner-build"]}
[exit 0]
```

The three pointer files it read (absolute links, as `git worktree add` writes by default). It also reads
`../app/.git/config` to check that `core.bare` is false:

```console
$ cat .git; cat ../app/.git/worktrees/app-lane/{commondir,gitdir}
gitdir: /work/app/.git/worktrees/app-lane
../..
/work/app-lane/.git
```

A broken backlink is refused, and `git worktree repair` fixes it:

```console
$ echo /elsewhere/.git > ../app/.git/worktrees/app-lane/gitdir
$ agent-huddle team-info
{"error": "invalid linked worktree binding at /work/app-lane: gitdir backlink does not name /work/app-lane/.git"}
[exit 2]
$ git worktree repair
repair: gitdir incorrect: /work/app/.git/worktrees/app-lane/gitdir
$ agent-huddle team-info
{"root": "/work/app/.huddle", "project": "app", "aliases": {"codex": "planner"}, "default_channel": "build", "team_file": "/work/app/.agent-huddle/team.json", "via_worktree": "/work/app-lane"}
[exit 0]
```

A nested binding inside the main checkout applies to the same subdirectory of every worktree. Here `web/` was bound
before `git init`, the root afterwards, and `web/index.html` is tracked:

```console
$ agent-huddle --root .huddle init --project app --agents planner reviewer
{"ready": true, "root": "/work/mono/.huddle", "protocol_version": 1, "retention": {"retired_messages": 0, "removed_acknowledgments": 0}}
$ (cd web) agent-huddle --root /work/mono/.huddle team-bind --project app --default-channel web
{"root": "/work/mono/.huddle", "project": "app", "aliases": {}, "default_channel": "web", "team_file": "/work/mono/web/.agent-huddle/team.json"}
$ agent-huddle --root .huddle team-bind --project app --default-channel api
{"root": "/work/mono/.huddle", "project": "app", "aliases": {}, "default_channel": "api", "team_file": "/work/mono/.agent-huddle/team.json"}
$ git worktree add -q ../mono-lane
$ (cd /work/mono/web) agent-huddle team-info
{"root": "/work/mono/.huddle", "project": "app", "aliases": {}, "default_channel": "web", "team_file": "/work/mono/web/.agent-huddle/team.json"}
[exit 0]
$ (cd /work/mono-lane/web) agent-huddle team-info
{"root": "/work/mono/.huddle", "project": "app", "aliases": {}, "default_channel": "web", "team_file": "/work/mono/web/.agent-huddle/team.json", "via_worktree": "/work/mono-lane"}
[exit 0]
$ (cd /work/mono-lane) agent-huddle team-info
{"root": "/work/mono/.huddle", "project": "app", "aliases": {}, "default_channel": "api", "team_file": "/work/mono/.agent-huddle/team.json", "via_worktree": "/work/mono-lane"}
[exit 0]
```

A worktree of a repository that has no binding:

```console
$ agent-huddle team-info
{"error": "no workspace team binding; ask the owner to run bind with the existing mailbox root and project"}
[exit 2]
```

A worktree with its own binding uses it. `team-bind` from a worktree binds the worktree, as before:

```console
$ agent-huddle --root /work/app/.huddle team-bind --project app --default-channel lane
{"root": "/work/app/.huddle", "project": "app", "aliases": {}, "default_channel": "lane", "team_file": "/work/other-lane/.agent-huddle/team.json"}
[exit 0]
$ agent-huddle team-info
{"root": "/work/app/.huddle", "project": "app", "aliases": {}, "default_channel": "lane", "team_file": "/work/other-lane/.agent-huddle/team.json"}
[exit 0]
```

(`team-bind --root ../app/.huddle` is refused with `parent traversal is not allowed in workspace or mailbox paths`, as
before. Pass an absolute root.)

## What is accepted, exactly

Discovery walks up from the working directory as before. At the first directory holding `.git` (the boundary), if
that directory has no `.agent-huddle/team.json` and its `.git` is a regular file, it calls `linked_worktree()`:

1. `<worktree>/.git` is a regular file (not a symlink), owned by the caller and not writable by another account,
   at most 4 KiB, and exactly `gitdir: <path>` followed by at most one `\n`. No other line, no `\r`, no NUL.
2. `<path>` is absolute, or relative to the worktree (as `git worktree add --relative-paths` writes it).
3. It must name `<main>/.git/worktrees/<name>`: the parent is named `worktrees` and the grandparent is named `.git`.
4. `<main>` and the entry `<main>/.git/worktrees/<name>` pass the ownership rule (owned by the caller, not writable
   by another account; a group write bit counts only for the caller's private group, as elsewhere).
5. `<entry>/commondir` (same file rules) resolves, relative to the entry, to `<main>/.git`. Git writes `../..`.
6. The repository is not bare. Discovery reads `<main>/.git/config`, and `<main>/.git/config.worktree` when that
   exists (git reads it for the main checkout when `extensions.worktreeConfig` is set, and git's documentation says to
   move `core.bare` there). Each must be a regular file, not a symlink, owned by the caller and not writable by another
   account, at most 64 KiB, and UTF-8 (one byte order mark at the very start is skipped, as git skips it; a partial
   one is refused, as git refuses it). A minimal reader collects every `bare` key of a plain `[core]` section
   (section and key in any ASCII letter case; not `[core "x"]` or `[core.x]`). Each value must be exactly `true`,
   `yes`, `on`, `1`, `false`, `no`, `off` or `0` in any ASCII letter case (a bare `bare` with no `=` means true),
   optionally followed by a `#` or `;` comment. Like git, it counts only space, tab and CR as white space, so a value
   that git rejects as a bad boolean (`false` followed by `\v`, or `falſe` with a long s) is refused too. At least one value must be present and none may be true. Anything the reader
   cannot decide is refused: any line ending in `\`, an `[include]` or `[includeIf ...]` section, a section header it
   cannot parse or with anything but a comment after `]`, a quoted, empty or numeric value other than `1` or `0`, and
   no `core.bare` at all. Git is never run.
7. `<entry>/gitdir` (same file rules) resolves, absolute or relative to the entry, to `<worktree>/.git`.
8. No symlink anywhere: not in the files, not in any directory of the resolved paths, and not in a relative path's
   `..` steps. Each pointer is normalised lexically and compared with the operating system's resolution of the
   same path; any difference is refused. The macOS `/tmp` and `/var` aliases stay allowed, as elsewhere.

Then discovery takes the directory it started from, relative to the worktree root, and maps it into the main checkout
(`<worktree>/web/deep` becomes `<main>/web/deep`). If that directory does not exist in the main checkout, it uses its
closest existing parent there. From that directory it walks up exactly as discovery walks in the main checkout: the
same symlink, marker, ownership and field checks, the same stop below a directory another account may write, and the
same stop at a `.git`. The first descriptor found wins. The walk ends at the main checkout root at the latest (its
`.git` is a directory), and it never follows another gitfile, so nothing outside that one main checkout is read. A
nested repository inside the main checkout with no binding of its own therefore ends the walk with
`no workspace team binding`, exactly as it does in the main checkout.

An entry that cannot be examined is never taken for a missing one, on any Python from 3.10 to 3.14. Discovery decides
"missing", "a symlink", "a directory" and "a file" from `lstat` (or `stat`) itself, treats only "no such file" and "not a
directory" as missing, and raises every other `OSError` (`linked_worktree()` wraps it in its `ProtocolError`). It never
uses `Path.exists()`, `is_dir()`, `is_file()` or `is_symlink()`: since Python 3.14 those answer `False` for any
`OSError` ([pathlib docs](https://docs.python.org/3.14/library/pathlib.html), "Changed in version 3.14"), so an
unreadable `.git`, marker directory, descriptor, `config.worktree` or main checkout subdirectory would let the walk
climb to a parent binding or skip the file. Likewise it never relies on `Path.resolve()` raising for a symlink loop,
which it stopped doing in Python 3.13: every symlink is refused before anything is resolved, the path checks run from
the root down so a loop never reaches them as `ELOOP`, and paths are resolved with `os.path.realpath()`, which never
raised for a loop. A symlink loop where a worktree subdirectory maps into the main checkout is now an error too; before,
it was skipped like a missing directory on every Python.

Refused, each with `invalid linked worktree binding`: a backlink that names another worktree, a commondir that names
anything other than `<main>/.git`, a missing entry, commondir or backlink, a malformed, multi-line or oversized
gitfile, a submodule pointer (`.git/modules/<name>`), a worktree of a submodule (`.git/modules/<sub>/worktrees/<name>`),
a worktree of a bare repository (one named, say, `app.git` fails step 3; one stored at `<dir>/.git` fails step 6), a
repository config that does not plainly set `core.bare` to false (step 6), a symlinked gitfile, commondir, config or
main checkout, a relative pointer whose `..` a symlink would redirect, and any file or directory that fails the
ownership rule.

A bare clone stored at `<dir>/.git`, with a worktree and a binding in `<dir>`:

```console
$ git clone -q --bare app bare/.git
$ git -C bare/.git worktree add -q ../../bare-lane
$ git -C bare/.git config core.bare
true
$ (cd bare) agent-huddle --root .huddle init --project app --agents planner reviewer
{"ready": true, "root": "/work/bare/.huddle", "protocol_version": 1, "retention": {"retired_messages": 0, "removed_acknowledgments": 0}}
$ (cd bare) agent-huddle --root .huddle team-bind --project app
{"root": "/work/bare/.huddle", "project": "app", "aliases": {}, "default_channel": null, "team_file": "/work/bare/.agent-huddle/team.json"}
$ (cd bare-lane) agent-huddle team-info
{"error": "invalid linked worktree binding at /work/bare-lane: /work/bare/.git belongs to a bare repository (core.bare)"}
[exit 2]
```

## The public function

```python
from agent_huddle.discovery import linked_worktree
linked_worktree(root: Path) -> tuple[Path, Path, Path] | None
```

It returns `(worktree root, main checkout root, main checkout's .git directory)`. It returns `None` only when
`root/.git` is missing or a directory (judged with `lstat`, so a symlinked `.git` is refused, not followed). It raises
`ProtocolError` (a `ValueError`) with `invalid linked worktree binding at <root>: <reason>` for every refusal above and
for every other failure, `<root>` as the caller passed it: a symlinked or otherwise refused `root`, and any `OSError`,
including one from the first look at `root/.git`. A directory without search permission, holding a gitfile:

```console
$ chmod 600 lane
$ python -c 'linked_worktree(Path("/work/lane"))'
ProtocolError: invalid linked worktree binding at /work/lane: [Errno 13] Permission denied: '/work/lane/.git'
```

(The `python -c` line is abridged: the captured run imported `linked_worktree` and printed the caught error's type
and message.) It does not read or need a team descriptor, so 0.6.0 can use it to find a
main checkout's `.git/config` origin, and 0.7.0 a main checkout's `remote.json`.

## Decisions

- **Fail closed, with its own message.** A refusal says `invalid linked worktree binding` rather than the generic
  `no workspace team binding`, so the owner can see that the pointer is at fault (`git worktree repair` usually fixes
  it). Both messages contain `bind`, so the existing tests and any `bind` matching still hold.
- **`via_worktree` only when used.** Adding `"via_worktree": null` everywhere would change the result of every plain
  discovery and break the `discover() == bind()` equality that the existing tests pin.
- **Exact format, 4 KiB.** Git itself is more lenient when it reads a gitfile (it also strips a trailing `\r`). This
  reader accepts only what git writes: one line ending in one `\n`. A path longer than about 4 KiB is refused.
- **Bare repositories are refused, whatever their directory is called.** A bare repository has no main checkout to
  hold `.agent-huddle/`. The name `.git` alone does not tell: `git clone --bare app bare/.git` is a common layout for a
  bare repository with worktrees, and `<dir>` there is not a checkout. Bareness comes from the repository's own config
  with a minimal, size-capped reader of `core.bare` (step 6), never from running git. It refuses whatever it cannot
  decide, so an unusual but valid config (an `[include]`, a continued line, `bare = "false"`) is refused too; the
  error names the line.
- **Nothing beyond the named checkout.** No `git` process, no `git worktree list`, no search of other directories.

## Limits

- The backlink is compared by path, as the operating system spells it. If the worktree was reached under a different
  spelling than git recorded (for example different letter case on a case-insensitive macOS volume), it is refused.
  `git worktree repair` from that spelling rewrites the backlink.
- A worktree still has no `.agent-huddle/join.py` launcher (it is untracked in the main checkout). Use
  `team-info`/`team-join`, the MCP server, or the main checkout's launcher by absolute path.
- `config.worktree` is read whenever it exists, also when `extensions.worktreeConfig` is off and git ignores the
  file, so a stale `core.bare = true` left there is refused. The reader never decides whether the extension is on.
- On Windows the ownership and mode checks are skipped, as for every other discovery check.
- A worktree that is itself below a shared or foreign-owned ancestor is unaffected: the walk rules are unchanged.

## Tests added (`tests/test_discovery.py`)

- `test_linked_worktree_reads_the_pointer_without_a_team_binding`: absolute and relative pointers, `None` for a
  `.git` directory and for no `.git`, no descriptor needed.
- `test_linked_worktree_refuses_every_broken_or_redirected_pointer`: 14 cases (backlink, commondir, missing files,
  no prefix, two lines, over 4 KiB, submodule, worktree of a submodule, symlinked gitfile, commondir and main
  checkout, relative pointer through a symlink).
- `test_linked_worktree_raises_only_its_documented_error` (POSIX, skipped as root): a worktree directory without
  search permission (its `.git` cannot be examined) and a symlinked root both raise `ProtocolError` with
  `invalid linked worktree binding`.
- `test_an_entry_that_cannot_be_examined_is_never_taken_for_a_missing_one`: an I/O error injected at one entry (a
  `.git`, a marker directory, a descriptor, the mailbox configuration, the mirrored main checkout directory,
  `config.worktree`, the marker directory `bind` would use) must surface, both as Python 3.12 runs and with
  `Path.exists/is_dir/is_file/is_symlink` replaced by Python 3.14's implementation (`os.path.exists` and so on). A
  symlink loop where a worktree subdirectory maps into the main checkout raises `OSError`.
- `test_a_symlink_loop_gives_the_documented_error_on_every_python`: a path below a symlink loop is refused as a
  symlink, and a loop that appears after the symlink check (simulated) still gives `ProtocolError`, where Python
  3.10-3.12's `Path.resolve()` raised `RuntimeError`.
- `test_linked_worktree_refuses_a_bare_or_undecidable_repository`: four accepted configs (letter case, comments,
  `[core "x"]` and `[core.y]` ignored, CRLF, other sections, a leading byte order mark); refused: `bare = true`, also
  after a byte order mark, a partial byte order mark, a bare `bare`, a later true, no
  `core.bare`, `2`, a quoted value, a trailing `\v`, a long s, a non-ASCII letter after the key, a continued line that hides a later `bare = true` (git reads `core.foo =
  'a[remote "o"]'` and then `core.bare = true`), a key on the header line, `[include]`, `[includeIf]`, invalid UTF-8,
  over 64 KiB, `bare = true` in `config.worktree`, also after a byte order mark, a missing config, and a `config` or
  `config.worktree` that is a symlink, dangling or to a file that sets `core.bare = false` (so only the regular-file
  check can refuse it). A `config.worktree` without
  `core.bare` (as sparse checkout writes it) is accepted.
- `test_linked_worktree_refuses_entries_another_account_could_plant` (POSIX): writable gitfile, commondir, entry,
  main checkout and repository config; entry owned by another account.
- `test_linked_worktree_discovers_the_main_checkouts_team`: absolute and relative; result equals the main binding plus
  `via_worktree`; relative root at main; nothing written in the worktree.
- `test_refused_worktree_never_falls_back_to_the_main_team`: every refusal case, with main bound.
- `test_worktree_subdirectory_gets_the_same_binding_as_in_the_main_checkout`: a nested binding in the main checkout
  reached from the matching worktree subdirectory and from a deeper one that exists only in the worktree; sibling
  subdirectories and the worktree root get the main root binding; a nested repository with no binding stops the walk
  in the worktree as it does in the main checkout.
- `test_worktree_own_descriptor_wins_and_bind_targets_the_worktree`.
- `test_unbound_main_checkout_and_plain_trees_behave_as_before`.
- `test_team_join_from_a_linked_worktree_joins_the_main_team`.
- `test_real_git_worktrees_reach_the_main_team`: real `git worktree add`, default and `--relative-paths`, and a real
  bare clone at `bare/.git` with a worktree and a binding in `bare/`, which is refused. It skips when git is missing,
  and skips the relative case on git older than 2.48. Git runs with no inherited `GIT_*`
  variable, `HOME` set to an empty temporary directory, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1` and the
  identity passed with `-c`. A hook or `git rebase --exec` exports `GIT_DIR` and `GIT_INDEX_FILE`; the test sets both
  to paths under its temporary directory and asserts they are never created, so it can never touch the developer's
  repository.

The fixture tests build the git files by hand and need no git. Every check in `linked_worktree()` was mutation
tested: removing any one of them makes a test fail. Putting a `Path` query back in place of `lstat`/`stat` fails a test
at the `.git` boundary, the marker checks of `discover` and `bind`, the mirrored directory, `config.worktree`, the
root-down order and `os.path.realpath()`. It does not at six places that examine an entry an earlier `lstat` on the
same path already examined (the start directory, the mailbox files, the descriptor after its marker check in each of
the two walks, `bind`'s
own descriptor check, and the symlink check in the path helper, whose callers `lstat` the same path next); those use
`lstat` too, so that no query whose answer changed in 3.14 is left.

## For the integrator

- The foundation lane's path routes (`foundation.routed()`, branch `wave3/foundation`) match the caller's location
  against `brief_directory(registration)`, which is `team_file`'s workspace, so the main checkout. From a worktree the
  location is outside it, so no route matches and the join falls through to the default or waiting rules. To route
  from worktrees, relativise the location against `registration["via_worktree"]` when it is present.

## For the documentation rewrite

- README.md line 19 ("Discovery stops at the nearest Git worktree boundary") should say that a linked worktree with
  no binding of its own uses the main checkout's (read from its `.git` file without running git, refused on any
  mismatch), that a subdirectory of the worktree gets the binding of the same subdirectory of the main checkout, so
  nested bindings apply in every worktree, and that the result then carries `via_worktree`.
- docs/ALTERNATIVES.md line 20 ("Gap: each linked worktree needs its own bind"), lines 88-89 (the suggestion) and
  line 114 (the open question) are now answered: adopted, read-only and fail-closed, bind unchanged.
