"""Workspace discovery tests use independent synthetic projects and disposable mail."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        from agent_huddle.cli import Mailbox
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.project = self.base / 'repository with spaces'
        self.project.mkdir()
        (self.project / '.git').mkdir()
        self.sub = self.project / 'src' / 'nest'
        self.sub.mkdir(parents=True)
        self.mail = self.project / '.mail'
        self.mail.mkdir()
        self.write_config(['planner', 'reviewer'])
        transport = Mailbox(self.mail, {'demo': frozenset(['planner', 'reviewer'])})
        transport.close()
        self.marker = self.project / '.agent-huddle' / 'team.json'

    def write_config(self, roles):
        (self.mail / 'config.json').write_text(json.dumps({'version': 1, 'projects': {'demo': roles}}))

    def bind(self, **changes):
        from agent_huddle.discovery import bind
        kwargs = dict(workspace=self.sub, root=self.mail, project='demo', aliases={'codex':'planner'}, default_channel='build')
        return bind(**{**kwargs, **changes})

    def discover(self, start=None):
        from agent_huddle.discovery import discover
        return discover(start or self.sub)

    def foreign_group(self, path):
        """Give path a group the caller belongs to other than its primary group."""
        other = next((group for group in os.getgroups() if group != os.getgid()), None)
        if other is None:
            # No supplementary group to chown to: report a different primary group instead.
            return patch('os.getgid', return_value=os.stat(path).st_gid + 1)
        os.chown(path, -1, other)
        return nullcontext()

    def python314_queries(self):
        """Path.exists/is_dir/is_file/is_symlink as Python 3.14 implements them: False for any OSError."""
        return patch.multiple(Path, exists=lambda path: os.path.exists(path), is_dir=lambda path: os.path.isdir(path),
                              is_file=lambda path: os.path.isfile(path), is_symlink=lambda path: os.path.islink(path))

    @contextmanager
    def unexaminable(self, broken):
        """stat and lstat fail at one path with an I/O error, as on a damaged disk or a stale network mount."""
        def failing(call):
            def wrapper(path, *args, **kwargs):
                if str(path) == str(broken):
                    raise OSError(errno.EIO, 'simulated I/O error', str(path))
                return call(path, *args, **kwargs)
            return wrapper
        # Both: Python 3.10's Path.stat() holds its own reference to os.stat, and os.path reads os.stat/os.lstat.
        with patch.multiple(os, stat=failing(os.stat), lstat=failing(os.lstat)), \
                patch.multiple(Path, stat=failing(Path.stat), lstat=failing(Path.lstat)):
            yield

    def other_spelling(self, path):
        """path with its last name in upper case; skips unless the file system opens that as the same folder."""
        alias = path.with_name(path.name.upper())
        if not os.path.exists(alias) or not os.path.samefile(alias, path):
            self.skipTest('needs a case-insensitive file system')
        return alias

    @staticmethod
    def realpath_as_on_windows():
        """os.path.realpath as Windows has it (GetFinalPathNameByHandle): each name spelled as the disk spells it."""
        native = os.path.realpath
        def realpath(path, *args, **kwargs):
            found = Path(native(path, *args, **kwargs))
            spelled = Path(found.anchor)
            for name in found.parts[1:]:
                try:
                    name = next(entry for entry in os.listdir(spelled) if entry.casefold() == name.casefold())
                except (OSError, StopIteration):  # a name not there keeps its spelling
                    pass
                spelled /= name
            return str(spelled)
        return patch('os.path.realpath', realpath)

    def test_relocation_aliases_and_bind_are_nonmutating(self):
        db = self.mail / 'mailbox.sqlite3'
        before = db.read_bytes()
        result = self.bind()
        self.assertEqual(result['team_file'], str(self.marker))
        self.assertEqual(result['root'], str(self.mail))
        self.assertEqual(json.loads(self.marker.read_bytes())['root'], '.mail')
        self.assertEqual(result['default_channel'], 'build')
        self.assertEqual(result['aliases'], {'codex':'planner'})
        self.assertEqual(self.discover(), result)
        self.assertEqual(self.bind(), result)
        saved = self.marker.read_bytes()
        with self.assertRaisesRegex(ValueError, 'already|different|overwrite'):
            self.bind(default_channel='other')
        self.assertEqual(saved, self.marker.read_bytes())
        self.assertEqual(before, db.read_bytes())
        self.project.rename(self.base / 'moved')
        moved = self.base/'moved'
        self.assertEqual(self.discover(moved/'src')['root'],str(moved/'.mail'))

    def test_nearest_broken_marker_and_nested_worktree_are_boundaries(self):
        self.bind()
        nested = self.sub / '.git'
        nested.write_text('gitdir: /other/worktree/metadata\n')
        with self.assertRaisesRegex(ValueError, 'bind'):
            self.discover()
        nested.unlink()
        near = self.sub / '.agent-huddle'
        near.mkdir()
        (near/'team.json').write_text('{broken')
        with self.assertRaises(ValueError):
            self.discover()
        self.assertEqual(self.discover(self.project)['project'], 'demo')

    def test_remote_marker_stops_local_bind_and_discovery_at_the_nearest_workspace(self):
        self.bind()
        nested = self.sub / '.agent-huddle'
        nested.mkdir()
        remote = nested / 'remote.json'
        remote.write_text('a remote descriptor with incomplete JSON')
        with self.assertRaisesRegex(ValueError, 'remote.json'):
            self.discover()
        with self.assertRaisesRegex(ValueError, 'remote.json'):
            self.bind()
        self.assertFalse((nested / 'team.json').exists())
        self.assertEqual(self.discover(self.project)['project'], 'demo')
        (self.marker.parent / 'remote.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'both'):
            self.discover(self.project)

    def test_local_bind_preserves_a_dangling_remote_marker(self):
        self.marker.parent.mkdir()
        remote = self.marker.with_name('remote.json')
        try:
            remote.symlink_to(self.base / 'missing')
        except OSError as error:
            self.skipTest(f'symlinks unavailable: {error}')
        with self.assertRaisesRegex(ValueError, 'remote.json'):
            self.bind()
        self.assertTrue(remote.is_symlink())
        self.assertFalse(self.marker.exists())

    def test_remote_markers_stop_local_fallback_in_linked_worktrees(self):
        self.bind()
        lane, _ = self.worktree()
        nested = self.project / 'src' / '.agent-huddle'
        nested.mkdir()
        remote = nested / 'remote.json'
        remote.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'remote.json'):
            self.discover(lane / 'src')
        with self.assertRaisesRegex(ValueError, 'remote.json'):
            self.bind(workspace=lane / 'src')
        self.assertFalse((lane / '.agent-huddle' / 'team.json').exists())
        remote.unlink()
        (lane / '.agent-huddle').mkdir()
        (lane / '.agent-huddle' / 'remote.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'remote.json'):
            self.discover(lane / 'src')

    def test_local_binder_rechecks_the_remote_marker_in_its_publication_lock(self):
        from agent_huddle import discovery
        real_lock = discovery.binding_lock

        @contextmanager
        def remote_finishes_first(directory):
            with real_lock(directory):
                (directory / 'remote.json').write_text('{}')
                yield

        with patch.object(discovery, 'binding_lock', remote_finishes_first):
            with self.assertRaisesRegex(ValueError, 'remote.json'):
                self.bind()
        self.assertFalse(self.marker.exists())

    def test_root_and_roster_revalidated_and_alias_shadows_refused(self):
        for aliases in ({'codex':'missing'},{'planner':'reviewer'},{'a':'planner','b':'planner'},{'planner-build':'reviewer'}):
            with self.subTest(aliases=aliases),self.assertRaises(ValueError):
                self.bind(aliases=aliases)
        self.assertFalse(self.marker.exists())
        self.bind()
        self.write_config(['reviewer','writer'])
        with self.assertRaisesRegex(ValueError,'alias'):
            self.discover()
        self.write_config(['reviewer','planner'])
        (self.mail/'mailbox.sqlite3').unlink()
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.discover()

    def test_relative_escapes_and_linked_marker_or_store_refused(self):
        self.bind()
        original = self.marker.read_bytes()
        descriptor = json.loads(original)
        for badroot in ('../elsewhere','./.mail/../.mail','//host/share/huddle',r'\\host\share\huddle'):
            descriptor['root'] = badroot
            self.marker.write_text(json.dumps(descriptor))
            with self.assertRaises(ValueError):
                self.discover()
        other = self.base/'other.json'
        other.write_bytes(original)
        self.marker.unlink()
        self.marker.symlink_to(other)
        with self.assertRaisesRegex(ValueError,'symlink'):
            self.discover()
        self.marker.unlink()
        self.marker.write_bytes(original)
        self.mail.rename(self.base/'actual')
        self.mail.symlink_to(self.base/'actual',target_is_directory=True)
        with self.assertRaisesRegex(ValueError,'symlink'):
            self.discover()

    def test_external_store_absolute_and_home_marker_not_inherited(self):
        external = self.base / 'shared'
        self.mail.rename(external)
        self.bind(root=external)
        self.assertEqual(json.loads(self.marker.read_bytes())['root'], str(external))
        self.assertEqual(self.discover()['root'], str(external))
        # An unversioned child should not inherit an account-wide mailbox.
        (self.project/'.git').rmdir()
        with patch('pathlib.Path.home', return_value=self.project):
            with self.assertRaisesRegex(ValueError, 'bind'):
                self.discover()

    def test_home_spelled_in_another_letter_case_is_still_home(self):
        # A case-insensitive disk opens home under any spelling: no child inherits its binding, and bind refuses it.
        self.bind()
        (self.project / '.git').rmdir()
        home = self.other_spelling(self.project)
        with patch('pathlib.Path.home', return_value=self.project):
            with self.assertRaisesRegex(ValueError, 'no workspace team binding'):
                self.discover(home / 'src' / 'nest')
            with self.assertRaisesRegex(ValueError, 'not a home'):
                self.bind(workspace=home)

    @unittest.skipIf(os.name == 'nt', 'POSIX ownership and permission bits')
    def test_walk_stops_below_shared_ancestor_and_foreign_entries_are_refused(self):
        # Another account plants a binding in a sticky world-writable directory such as /tmp.
        shared = self.base / 'shared'
        shared.mkdir()
        (shared / '.agent-huddle').mkdir()
        (shared / '.agent-huddle' / 'team.json').write_text(json.dumps(
            {'version': 1, 'root': str(self.mail), 'project': 'demo', 'default_channel': None, 'aliases': {}}))
        shared.chmod(0o1777)
        victim = shared / 'unversioned' / 'sub'
        victim.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'bind'):
            self.discover(victim)
        self.bind()
        self.project.chmod(0o775)
        with self.foreign_group(self.project):
            with self.assertRaisesRegex(ValueError, 'bind'):
                self.discover()
            self.assertEqual(self.discover(self.project)['project'], 'demo')
        self.project.chmod(0o755)
        with patch('os.getuid', return_value=os.getuid() + 1):
            with self.assertRaisesRegex(ValueError, 'marker directory is not owned'):
                self.discover(self.project)
            self.marker.unlink()
            with self.assertRaisesRegex(ValueError, 'mailbox root is not owned'):
                self.bind(workspace=self.project)
        self.assertFalse(self.marker.exists())

    @unittest.skipIf(os.name == 'nt', 'POSIX ownership and permission bits')
    def group_writable_tree(self):
        for path, mode in ((self.sub, 0o775), (self.sub.parent, 0o775), (self.project, 0o775),
                           (self.marker.parent, 0o775), (self.marker, 0o664), (self.mail, 0o775)):
            os.chown(path, -1, os.getgid())
            path.chmod(mode)

    def test_tree_writable_only_by_the_callers_private_group_is_discovered(self):
        # Linux user-private groups (umask 002) leave every directory writable by a group holding only the caller.
        result = self.bind()
        self.group_writable_tree()
        with patch('agent_huddle.discovery._private_group', return_value=os.getgid()):
            self.assertEqual(self.discover(), result)
            self.assertEqual(self.bind(), result)

    @unittest.skipIf(os.name == 'nt', 'POSIX ownership and permission bits')
    def test_tree_writable_by_a_shared_primary_group_is_refused(self):
        # macOS puts every local account in the primary group "staff": its write bit lets other accounts plant entries.
        self.bind()
        self.group_writable_tree()
        with patch('agent_huddle.discovery._private_group', return_value=None):
            with self.assertRaises(ValueError):
                self.discover()

    @unittest.skipIf(os.name == 'nt', 'POSIX users and groups')
    def test_only_a_group_named_for_the_caller_with_no_other_members_is_private(self):
        from types import SimpleNamespace
        from agent_huddle.discovery import _private_group
        gid = os.getgid()
        user = SimpleNamespace(pw_name='alice')
        for name, members, expected in (('alice', [], gid), ('alice', ['alice'], gid),
                                        ('staff', [], None), ('alice', ['alice', 'bob'], None)):
            with self.subTest(name=name, members=members):
                group = SimpleNamespace(gr_name=name, gr_mem=members, gr_gid=gid)
                with patch('pwd.getpwuid', return_value=user), patch('grp.getgrgid', return_value=group):
                    self.assertEqual(_private_group(), expected)
        with patch('pwd.getpwuid', return_value=user), patch('grp.getgrgid', side_effect=KeyError(gid)):
            self.assertIsNone(_private_group())

    @unittest.skipIf(os.name == 'nt', 'POSIX ownership and permission bits')
    def test_entries_writable_by_another_account_are_refused(self):
        self.bind()
        for path, mode, name in ((self.marker.parent, 0o775, 'marker directory'),
                                 (self.marker, 0o664, 'team descriptor'), (self.mail, 0o775, 'mailbox root')):
            with self.subTest(name=name):
                with self.foreign_group(path):
                    path.chmod(mode)
                    with self.assertRaisesRegex(ValueError, f'{name} is writable'):
                        self.discover()
                os.chown(path, -1, os.getgid())
                path.chmod(mode | 0o002)
                with self.assertRaisesRegex(ValueError, f'{name} is writable'):
                    self.discover()
                path.chmod(mode & ~0o022)
        self.assertEqual(self.discover()['project'], 'demo')

    @unittest.skipIf(os.name == 'nt', 'POSIX ownership and permission bits')
    def test_descriptor_owned_by_another_account_is_refused(self):
        self.bind()
        real = Path.stat
        def stat(path, *args, **kwargs):
            status = real(path, *args, **kwargs)
            if path != self.marker:
                return status
            fields = list(status)
            fields[4] = os.getuid() + 1  # st_uid
            return os.stat_result(fields)
        with patch.object(Path, 'stat', stat):
            with self.assertRaisesRegex(ValueError, 'team descriptor is not owned'):
                self.discover()

    def test_inner_store_with_nonportable_name_is_bound_absolute(self):
        names = ['~mail'] + ([] if os.name == 'nt' else ['mail\\box'])
        for name in names:
            with self.subTest(name=name):
                inner = self.project / name
                self.mail.rename(inner)
                result = self.bind(root=inner)
                self.assertEqual(json.loads(self.marker.read_bytes())['root'], str(inner))
                self.assertEqual(self.discover(), result)
                self.marker.unlink()
                inner.rename(self.mail)

    def test_concurrent_publish_is_exclusive_and_same_descriptor_is_idempotent(self):
        def select(channel):
            try:
                return self.bind(default_channel=channel)['default_channel']
            except ValueError as exc:
                self.assertIn('different', str(exc))
                return None
        channels = ['a','b']
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(select, channels))
        self.assertEqual(replies.count(None), 1)
        winner = next(v for v in replies if v is not None)
        self.assertEqual(self.discover()['default_channel'],winner)
        parsed = json.loads(self.marker.read_text())
        # Semantically identical hand-formatted descriptors are preserved verbatim.
        self.marker.write_text(json.dumps(parsed, separators=(',', ':')))
        before = self.marker.read_bytes()
        self.assertEqual(select(winner),winner)
        self.assertEqual(self.marker.read_bytes(),before)

    def test_the_descriptor_is_staged_under_the_name_bootstrap_lists_and_only_that_name_is_removed(self):
        # A team-bind killed between its link and its cleanup leaves the staged file, a second name for team.json. It is
        # .team.json.agent-huddle-XXXXXXXX.tmp, as bootstrap stages its own files, so the next bootstrap bind lists it.
        publish = 'rename' if os.name == 'nt' else 'link'
        real, staged = getattr(os, publish), []
        theirs = self.marker.with_name('.team.json.agent-huddle-another1.tmp')  # Another bind's, mid-write.
        theirs.parent.mkdir(mode=0o700)
        theirs.write_bytes(b'part of another bind')

        def recorded(source, destination, *args, **kwargs):
            staged.append((Path(source), os.stat(source).st_mode & 0o777))
            return real(source, destination, *args, **kwargs)

        with patch(f'agent_huddle.discovery.os.{publish}', recorded):
            self.bind()
        [(name, mode)] = staged
        self.assertEqual(name.parent, self.marker.parent)
        self.assertRegex(name.name, r'\A\.team\.json\.agent-huddle-[a-z0-9_]{8}\.tmp\Z')
        if os.name != 'nt':  # mkstemp's 0600; Windows has no such mode bits
            self.assertEqual(mode, 0o600)
        self.assertEqual(sorted(path.name for path in self.marker.parent.iterdir()), [theirs.name, 'team.json'])
        self.assertEqual(theirs.read_bytes(), b'part of another bind')

    @unittest.skipIf(os.name == 'nt', 'Windows publishes by rename, which needs no hard link')
    def test_without_hard_links_a_first_bind_creates_the_descriptor_in_place_never_over_a_file(self):
        # Some network shares, FAT and exFAT refuse os.link. team-bind then creates team.json exclusively, whole and
        # 0600; a binding the owner saves there just before is kept byte for byte and refused as a different one.
        from agent_huddle.cli import entrypoint
        self.bind()
        linked = self.marker.read_bytes()
        theirs = json.dumps({'version': 1, 'root': '.mail', 'project': 'demo', 'default_channel': None,
                             'aliases': {}}).encode()
        argv = ['agent-huddle', '--root', str(self.mail), 'team-bind', '--workspace', str(self.sub),
                '--project', 'demo', '--default-channel', 'build', '--alias', 'codex=planner']
        for code, saved in ((errno.ENOTSUP, None), (errno.EPERM, None), (errno.ENOTSUP, theirs), (errno.EIO, None)):
            with self.subTest(errno=errno.errorcode[code], saved=saved is not None):
                shutil.rmtree(self.marker.parent)

                def refused(source, destination, *args, code=code, saved=saved, **kwargs):
                    if saved is not None:  # The owner saves a binding of their own just before publication.
                        Path(destination).write_bytes(saved)
                    raise OSError(code, os.strerror(code))

                with patch('agent_huddle.discovery.os.link', refused), patch('sys.argv', argv), \
                        redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    status = entrypoint()
                if code == errno.EIO:  # Any other failure is not a missing hard link: it stops, and nothing is left.
                    self.assertEqual(status, 2)
                    self.assertEqual(json.loads(err.getvalue()), {'error': str(OSError(code, os.strerror(code)))})
                    self.assertEqual(list(self.marker.parent.iterdir()), [])
                    continue
                self.assertEqual(sorted(path.name for path in self.marker.parent.iterdir()), ['team.json'])
                if saved is not None:
                    self.assertEqual(status, 2)
                    self.assertIn('a different team binding already exists here', json.loads(err.getvalue())['error'])
                    self.assertEqual(self.marker.read_bytes(), saved)
                    continue
                self.assertEqual(status, 0, err.getvalue())
                self.assertEqual(self.marker.read_bytes(), linked)
                self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(out.getvalue()), self.discover())

    @unittest.skipIf(os.name == 'nt', 'Windows publishes by rename, which needs no hard link')
    def test_a_descriptor_a_killed_run_left_partial_is_reported_as_invalid_by_its_path(self):
        # Created in place where there are no hard links, team.json is partial when the run is killed while it writes.
        # The next discovery or bind stops on it, names it, and leaves it as it is.
        self.bind()
        complete = self.marker.read_bytes()
        self.marker.unlink()
        fdopen = os.fdopen

        class Killed(io.BufferedWriter):
            def write(self, data):
                super().write(data[:len(data) // 2])
                self.flush()
                raise KeyboardInterrupt

        def opened(fd, mode):  # The staged copy is written whole; the descriptor created in place is killed.
            in_place = os.path.lexists(self.marker) and os.path.samestat(os.fstat(fd), os.stat(self.marker))
            return Killed(io.FileIO(fd, 'w')) if in_place else fdopen(fd, mode)

        with patch('agent_huddle.discovery.os.link', side_effect=OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))), \
                patch('agent_huddle.discovery.os.fdopen', opened), self.assertRaises(KeyboardInterrupt):
            self.bind()
        self.assertEqual(sorted(path.name for path in self.marker.parent.iterdir()), ['team.json'])
        partial = self.marker.read_bytes()
        self.assertEqual(partial, complete[:len(complete) // 2])
        for left in (partial, b''):  # b'': killed before it wrote anything
            self.marker.write_bytes(left)
            for step in (self.discover, self.bind):
                with self.subTest(size=len(left), step=step.__name__):
                    with self.assertRaises(ValueError) as raised:
                        step()
                    self.assertTrue(str(raised.exception).startswith(
                        f'invalid workspace team descriptor {self.marker}: '), raised.exception)
                    self.assertEqual(self.marker.read_bytes(), left)

    @unittest.skipIf(os.name == 'nt', 'Windows publishes by rename, which needs no hard link')
    def test_a_descriptor_whose_write_fails_in_place_is_named_and_left_for_the_owner(self):
        # Without hard links, a write that fails while team-bind is alive (ENOSPC on a full FAT stick) keeps the part
        # written. Nothing removes it, as an editor may replace or write it after any check: one JSON error names it and
        # the errno, and once the owner deletes it a bind completes.
        from agent_huddle.cli import entrypoint
        self.bind()
        complete = self.marker.read_bytes()
        self.marker.unlink()
        fdopen, full = os.fdopen, OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

        class Full(io.BufferedWriter):
            def write(self, data):
                super().write(data[:len(data) // 2])
                self.flush()
                raise full

        def opened(fd, mode):  # The staged copy is written whole; only the descriptor created in place fails.
            in_place = os.path.lexists(self.marker) and os.path.samestat(os.fstat(fd), os.stat(self.marker))
            return Full(io.FileIO(fd, 'w')) if in_place else fdopen(fd, mode)

        argv = ['agent-huddle', '--root', str(self.mail), 'team-bind', '--workspace', str(self.sub),
                '--project', 'demo', '--default-channel', 'build', '--alias', 'codex=planner']
        refused = OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))
        no_links = patch('agent_huddle.discovery.os.link', side_effect=refused)
        with no_links, patch('agent_huddle.discovery.os.fdopen', opened), patch('sys.argv', argv), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            status = entrypoint()
        self.assertEqual((status, json.loads(err.getvalue())), (2, {'error': (
            f'{self.marker} was created but not completely written ({full}); inspect it, delete it if it is only the '
            'partial generated file, then bind again')}))
        self.assertEqual(sorted(path.name for path in self.marker.parent.iterdir()), ['team.json'])
        self.assertEqual(self.marker.read_bytes(), complete[:len(complete) // 2])
        self.marker.unlink()  # The documented recovery: delete it, then bind again.
        with no_links, patch('sys.argv', argv), redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(entrypoint(), 0, err.getvalue())
        self.assertEqual(self.marker.read_bytes(), complete)
        self.assertEqual(json.loads(out.getvalue()), self.discover())

    def test_unknown_worktree_and_duplicate_key_descriptor_are_rejected(self):
        with self.assertRaisesRegex(ValueError,'bind'):
            self.discover()
        self.bind()
        txt=self.marker.read_text().replace('"version": 1','"version": 1, "version": 1')
        self.marker.write_text(txt)
        with self.assertRaisesRegex(ValueError,'duplicate'):
            self.discover()

    def test_deeply_nested_descriptor_is_a_protocol_error(self):
        self.marker.parent.mkdir()
        # Measured before json, whose own limit differs by version (3.14 parses 30000 levels): one reason everywhere.
        for depth in (30000, 40):
            with self.subTest(depth=depth):
                self.marker.write_text('[' * depth + ']' * depth)
                with self.assertRaisesRegex(ValueError, 'workspace descriptor is nested too deeply'):
                    self.discover()

    def worktree(self, relative=False, name='lane', inside=False):
        """Hand-build a linked worktree of the project as git writes one, without running git.

        inside puts it under the main checkout, as Claude Code's .claude/worktrees/ does (absolute links only)."""
        entry = self.project / '.git' / 'worktrees' / name
        entry.mkdir(parents=True)
        (self.project / '.git' / 'config').write_bytes(b'[core]\n\trepositoryformatversion = 0\n\tbare = false\n')
        lane = self.project / '.claude' / 'worktrees' / name if inside else self.base / name
        (lane / 'src').mkdir(parents=True)
        pointer, backlink = ((f'../{self.project.name}/.git/worktrees/{name}', f'../../../../{name}/.git') if relative
                             else (str(entry), str(lane / '.git')))
        (lane / '.git').write_bytes(f'gitdir: {pointer}\n'.encode())
        (entry / 'gitdir').write_bytes(f'{backlink}\n'.encode())
        (entry / 'commondir').write_bytes(b'../..\n')
        return lane, entry

    def broken_worktrees(self):
        """Yield (case, worktree root) for each linked worktree that must be refused."""
        def write(path, text):
            path.write_bytes(text.encode())
        def submodule(lane, entry):
            module = self.project / '.git' / 'modules' / lane.name
            module.mkdir(parents=True)
            for name in ('commondir', 'gitdir'):
                (module / name).write_bytes((entry / name).read_bytes())
            write(lane / '.git', f'gitdir: {module}\n')
        def submodule_worktree(lane, entry):
            nested = self.project / '.git' / 'modules' / 'sub' / 'worktrees' / lane.name
            nested.mkdir(parents=True)
            for name in ('commondir', 'gitdir'):
                (nested / name).write_bytes((entry / name).read_bytes())
            write(lane / '.git', f'gitdir: {nested}\n')
        def symlinked_gitfile(lane, entry):
            target = self.base / f'{lane.name}.gitfile'
            (lane / '.git').rename(target)
            (lane / '.git').symlink_to(target)
        def symlinked_commondir(lane, entry):
            target = self.base / f'{lane.name}.commondir'
            (entry / 'commondir').rename(target)
            (entry / 'commondir').symlink_to(target)
        def symlinked_main(lane, entry):
            alias = self.base / f'{lane.name}-alias'
            alias.symlink_to(self.project, target_is_directory=True)
            write(lane / '.git', f'gitdir: {alias / ".git" / "worktrees" / lane.name}\n')
        def relative_through_symlink(lane, entry):
            # Read lexically, hop/../.. is the lane's parent; git follows hop to a deeper directory instead.
            deep = self.base / 'd1' / 'd2' / 'd3'
            deep.mkdir(parents=True, exist_ok=True)
            (lane / 'hop').symlink_to(deep, target_is_directory=True)
            write(lane / '.git', f'gitdir: hop/../../{self.project.name}/.git/worktrees/{lane.name}\n')
        cases = {
            'backlink names another worktree': lambda lane, entry: write(entry / 'gitdir', f'{self.base / "x" / ".git"}\n'),
            'commondir names the worktrees directory': lambda lane, entry: write(entry / 'commondir', '..\n'),
            'missing commondir': lambda lane, entry: (entry / 'commondir').unlink(),
            'missing backlink': lambda lane, entry: (entry / 'gitdir').unlink(),
            'missing entry': lambda lane, entry: write(lane / '.git', f'gitdir: {entry}-gone\n'),
            'no gitdir prefix': lambda lane, entry: write(lane / '.git', f'{entry}\n'),
            'two lines': lambda lane, entry: write(lane / '.git', f'gitdir: {entry}\ngitdir: {entry}\n'),
            'over 4 KiB': lambda lane, entry: write(lane / '.git', f'gitdir: {entry}' + '/' * 4096 + '\n'),
            'submodule': submodule,
            'worktree of a submodule': submodule_worktree,
            'symlinked gitfile': symlinked_gitfile,
            'symlinked commondir': symlinked_commondir,
            'symlinked main checkout': symlinked_main,
        }
        # Not on Windows: its path functions drop each '..' with the name before it, as text, before any link is
        # followed, and git for Windows opens the pointer that way too. There it names the entry it spells.
        if os.name != 'nt':
            cases['relative pointer through a symlink'] = relative_through_symlink
        for index, (case, breaks) in enumerate(cases.items()):
            lane, entry = self.worktree(name=f'lane{index}')
            breaks(lane, entry)
            yield case, lane

    def test_linked_worktree_reads_the_pointer_without_a_team_binding(self):
        from agent_huddle.discovery import linked_worktree
        for relative in (False, True):
            with self.subTest(relative=relative):
                lane, _ = self.worktree(relative, f'lane-{relative}')
                self.assertEqual(linked_worktree(lane), (lane, self.project, self.project / '.git'))
        self.assertFalse(self.marker.exists())
        self.assertIsNone(linked_worktree(self.project))  # .git is a directory
        self.assertIsNone(linked_worktree(self.sub))  # no .git at all

    def test_linked_worktree_compares_places_by_identity_and_names_exactly(self):
        # A case-insensitive disk opens one folder under many spellings: git's records may differ from the path typed.
        from agent_huddle.discovery import linked_worktree
        lane, entry = self.worktree()
        main, other = self.other_spelling(self.project), self.other_spelling(lane)
        self.assertEqual(linked_worktree(other), (other, self.project, self.project / '.git'))
        (entry / 'commondir').write_bytes(f'{main / ".git"}\n'.encode())  # absolute, and spelled unlike the gitfile
        self.assertEqual(linked_worktree(lane), (lane, self.project, self.project / '.git'))
        # The same file under another name is not what git writes there: .git is named exactly, also where realpath()
        # spells the name as the disk does.
        for name, text in (('commondir', f'{main / ".GIT"}\n'), ('gitdir', f'{other / ".GIT"}\n')):
            saved = (entry / name).read_bytes()
            (entry / name).write_bytes(text.encode())
            for realpath, spelling in (('native', nullcontext()), ('as on Windows', self.realpath_as_on_windows())):
                with self.subTest(name=name, realpath=realpath), spelling, \
                        self.assertRaisesRegex(ValueError, f'invalid linked worktree binding.*{name}'):
                    linked_worktree(lane)
            (entry / name).write_bytes(saved)

    def test_linked_worktree_refuses_every_broken_or_redirected_pointer(self):
        from agent_huddle.discovery import linked_worktree
        for case, lane in self.broken_worktrees():
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, 'invalid linked worktree binding'):
                linked_worktree(lane)

    @unittest.skipIf(os.name == 'nt' or os.geteuid() == 0, 'POSIX permission bits, which root ignores')
    def test_linked_worktree_raises_only_its_documented_error(self):
        from agent_huddle.channels import ProtocolError
        from agent_huddle.discovery import linked_worktree
        lane, _ = self.worktree()
        alias = self.base / 'lane-alias'
        alias.symlink_to(lane, target_is_directory=True)
        lane.chmod(0o600)  # lane/.git can no longer be stat'ed
        self.addCleanup(lane.chmod, 0o755)
        for root in (lane, alias):
            with self.subTest(root=root), self.assertRaisesRegex(ProtocolError, 'invalid linked worktree binding'):
                linked_worktree(root)

    def test_an_entry_that_cannot_be_examined_is_never_taken_for_a_missing_one(self):
        # Python 3.14's Path.exists/is_dir/is_file/is_symlink answer False for every OSError; 3.10-3.13 raise all but
        # ENOENT, ENOTDIR, EBADF and ELOOP. Either way the error must surface: no climb to a parent binding, no skip.
        from agent_huddle.discovery import linked_worktree
        self.bind()
        lane, _ = self.worktree()
        for path in (lane / 'web', self.project / 'web', self.sub.parent / '.agent-huddle', lane / 'loop'):
            path.mkdir()
        cases = {
            'a .git': (self.discover, self.sub / '.git'),
            'a marker directory': (self.discover, self.sub / '.agent-huddle'),
            'a team descriptor': (self.discover, self.sub.parent / '.agent-huddle' / 'team.json'),
            'the mailbox configuration': (self.discover, self.mail / 'config.json'),
            'the mirrored main checkout directory': (lambda: self.discover(lane / 'web'), self.project / 'web'),
            'config.worktree': (lambda: linked_worktree(lane), self.project / '.git' / 'config.worktree'),
            'the marker directory bind would use': (self.bind, self.sub / '.agent-huddle'),
        }
        for case, (call, broken) in cases.items():
            for python314 in (False, True):
                queries = self.python314_queries() if python314 else nullcontext()
                with self.subTest(case=case, python314=python314), self.unexaminable(broken), queries:
                    with self.assertRaisesRegex((OSError, ValueError), 'simulated I/O error'):
                        call()
        # A symlink loop in the main checkout is refused there, and must not be skipped from the worktree either.
        (self.project / 'loop').symlink_to('loop')
        with self.assertRaises(OSError):
            self.discover(lane / 'loop')

    def test_a_symlink_loop_gives_the_documented_error_on_every_python(self):
        # Path.resolve() raised RuntimeError for a loop before Python 3.13 and returns since. A loop that appears after
        # the symlink check (simulated: the check sees a directory) must still give linked_worktree()'s ProtocolError.
        import stat
        from agent_huddle import discovery
        from agent_huddle.channels import ProtocolError
        loop = self.base / 'loop'
        loop.symlink_to('loop')
        with self.assertRaisesRegex(ValueError, 'symlink is not allowed'):  # checked from the root down, so no ELOOP
            self.discover(loop / 'below')
        real, lstat = discovery._mode, Path.lstat

        def as_on_windows(error, code):  # Windows reports the .git below a loop as missing, where POSIX raises ELOOP
            def reported(path):
                if path == loop / '.git':
                    raise error(code, 'simulated report of a symlink loop', str(path))
                return lstat(path)
            return patch.object(Path, 'lstat', reported)
        for system, report in (('native', nullcontext()),
                               ('Windows: not found', as_on_windows(FileNotFoundError, errno.ENOENT)),
                               ('Windows: not a directory', as_on_windows(NotADirectoryError, errno.ENOTDIR))):
            with self.subTest(system=system), report, \
                    patch.object(discovery, '_mode', lambda path, follow=False: stat.S_IFDIR if path == loop else real(path, follow)):
                with self.assertRaisesRegex(ProtocolError, 'invalid linked worktree binding'):
                    discovery.linked_worktree(loop)

    def test_linked_worktree_refuses_a_bare_or_undecidable_repository(self):
        from agent_huddle.discovery import linked_worktree
        lane, _ = self.worktree()
        config, extra = self.project / '.git' / 'config', self.project / '.git' / 'config.worktree'
        accepted = (b'[core]\n\tbare = false\n\tbarely = 3\n', b'[Core] ; c\n\tBARE=Off # c\n[core "x"]\n\tbare = true\n[core.y]\n\tbare\n',
                    b'[core]\r\n\tbare = no\r\n[remote "o"]\n\turl = /x\n\tfetch = +refs/*:refs/*\n',
                    b'\xef\xbb\xbf[core]\n\tbare = false\n',  # git skips a UTF-8 BOM at the start, as Notepad writes it
                    # git config is bytes: a Latin-1 name, or any byte in a comment, leaves core.bare as plain as before.
                    b'[user]\n\tname = Jos\xe9\n[core]\n\tbare = false\n# \xff\n')
        for text in accepted:
            with self.subTest(text=text):
                config.write_bytes(text)
                self.assertEqual(linked_worktree(lane)[1], self.project)
        refused = {
            'bare = true': (b'[core]\n\tbare = true\n', 'bare repository'),
            'bare = true after a BOM': (b'\xef\xbb\xbf[core]\n\tbare = true\n', 'bare repository'),
            'a partial BOM': (b'\xef\xbb[core]\n\tbare = false\n', 'byte order mark'),  # git refuses one too
            'a partial BOM on its own line': (b'\xef\n[core]\n\tbare = false\n', 'byte order mark'),
            'bare alone means true': (b'[core]\n\tbare\n', 'bare repository'),
            'a later true': (b'[core]\n\tbare = false\n[core]\n\tbare = yes\n', 'bare repository'),
            'core.bare unset': (b'[core]\n\tfilemode = true\n', 'core.bare'),
            'a number': (b'[core]\n\tbare = 2\n', 'core.bare'),
            'a quoted value': (b'[core]\n\tbare = "false"\n', 'core.bare'),
            # git: "bad boolean config value". Its spaces are only space, tab and CR, its letters only ASCII.
            'a vertical tab': (b'[core]\n\tbare = false\x0b\n', 'core.bare'),
            'a long s': ('[core]\n\tbare = falſe\n'.encode(), 'core.bare'),
            'a non-ASCII letter after the key': ('[core]\n\tbareé = 1\n\tbare = false\n'.encode(), 'core.bare'),
            # git reads core.foo = 'a[remote "o"]' and then core.bare = true.
            'a continued line': (b'[core]\n\tbare = false\n\tfoo = a\\\n[remote "o"]\n\tbare = true\n', 'core.bare'),
            'a key on the header line': (b'[core] bare = true\n\tbare = false\n', 'core.bare'),
            'include': (b'[core]\n\tbare = false\n[include]\n\tpath = more\n', 'core.bare'),
            'includeIf': (b'[core]\n\tbare = false\n[includeIf "gitdir:/x/"]\n\tpath = more\n', 'core.bare'),
            'a non-UTF-8 byte in the key': (b'[core]\n\tbare\xe9 = 1\n\tbare = false\n', 'core.bare'),
            'over 64 KiB': (b'[core]\n\tbare = false\n' + b'#' * 65536 + b'\n', '64 KiB'),
        }
        for case, (text, reason) in refused.items():
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, f'invalid linked worktree binding.*{reason}'):
                config.write_bytes(text)
                linked_worktree(lane)
        config.write_bytes(accepted[0])
        for text in (b'[core]\n\tbare = true\n', b'\xef\xbb\xbf[core]\n\tbare = true\n'):
            extra.write_bytes(text)  # git reads it when extensions.worktreeConfig is set
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'invalid linked worktree binding.*bare repository'):
                linked_worktree(lane)
        extra.write_bytes(b'[core]\n\tsparseCheckout = true\n')
        self.assertEqual(linked_worktree(lane)[1], self.project)
        good = self.base / 'elsewhere'
        good.write_bytes(accepted[0])  # core.bare = false: only the regular-file check can refuse a link to it
        for path in (config, extra):
            for target in (good, self.base / 'gone'):
                with self.subTest(path=path.name, target=target.name):
                    saved = path.read_bytes()
                    path.unlink()
                    path.symlink_to(target)
                    with self.assertRaisesRegex(ValueError, 'invalid linked worktree binding.*not a regular file'):
                        linked_worktree(lane)
                    path.unlink()
                    path.write_bytes(saved)
        config.unlink()
        with self.assertRaisesRegex(ValueError, 'invalid linked worktree binding'):
            linked_worktree(lane)

    @unittest.skipIf(os.name == 'nt', 'POSIX ownership and permission bits')
    def test_linked_worktree_refuses_entries_another_account_could_plant(self):
        from agent_huddle.discovery import linked_worktree
        lane, entry = self.worktree()
        for path, mode, name in ((lane / '.git', 0o644, 'gitfile'), (entry / 'commondir', 0o644, 'commondir'),
                                 (entry, 0o755, 'worktree entry'), (self.project, 0o755, 'main checkout'),
                                 (self.project / '.git' / 'config', 0o644, 'repository config')):
            with self.subTest(name=name):
                path.chmod(mode | 0o002)
                with self.assertRaisesRegex(ValueError, f'invalid linked worktree binding.*{name} is writable'):
                    linked_worktree(lane)
                path.chmod(mode)
        real = Path.stat
        def stat(path, *args, **kwargs):
            status = real(path, *args, **kwargs)
            if path != entry:
                return status
            fields = list(status)
            fields[4] = os.getuid() + 1  # st_uid
            return os.stat_result(fields)
        with patch.object(Path, 'stat', stat):
            with self.assertRaisesRegex(ValueError, 'worktree entry is not owned'):
                linked_worktree(lane)
        self.assertEqual(linked_worktree(lane)[1], self.project)

    def test_linked_worktree_discovers_the_main_checkouts_team(self):
        result = self.bind()
        self.assertEqual(json.loads(self.marker.read_bytes())['root'], '.mail')
        for relative in (False, True):
            with self.subTest(relative=relative):
                lane, _ = self.worktree(relative, f'lane-{relative}')
                # The relative mailbox root resolves at the main checkout, never at the worktree.
                self.assertEqual(self.discover(lane / 'src'), {**result, 'via_worktree': str(lane)})
                self.assertEqual(self.discover(lane)['team_file'], str(self.marker))
                self.assertFalse((lane / '.agent-huddle').exists())

    def test_worktree_subdirectory_gets_the_same_binding_as_in_the_main_checkout(self):
        result = self.bind()
        web = self.project / 'web'
        (web / '.agent-huddle').mkdir(parents=True)
        (web / '.agent-huddle' / 'team.json').write_text(json.dumps(
            {**json.loads(self.marker.read_bytes()), 'root': str(self.mail), 'default_channel': 'web'}))
        nested = self.discover(web)
        self.assertEqual(nested['team_file'], str(web / '.agent-huddle' / 'team.json'))
        (self.project / 'vendored' / '.git').mkdir(parents=True)  # a nested repository with no binding of its own
        lane, _ = self.worktree()
        for path in ('web', 'web/deep', 'api', 'src', 'vendored'):
            (lane / path).mkdir(parents=True, exist_ok=True)
        for path, expected in (('web', nested), ('web/deep', nested), ('api', result), ('src', result), ('.', result)):
            with self.subTest(path=path):
                self.assertEqual(self.discover(lane / path), {**expected, 'via_worktree': str(lane)})
        # The same walk as in the main checkout: it stops at the nested repository there too.
        for start in (self.project / 'vendored', lane / 'vendored'):
            with self.subTest(start=start), self.assertRaisesRegex(ValueError, 'no workspace team binding'):
                self.discover(start)

    def test_refused_worktree_never_falls_back_to_the_main_team(self):
        self.bind()
        for case, lane in self.broken_worktrees():
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, 'invalid linked worktree binding'):
                self.discover(lane / 'src')

    def test_worktree_own_descriptor_wins_and_bind_targets_the_worktree(self):
        self.bind()
        lane, _ = self.worktree()
        own = self.bind(workspace=lane / 'src', default_channel='lane')
        self.assertEqual(own['team_file'], str(lane / '.agent-huddle' / 'team.json'))
        self.assertEqual(self.discover(lane / 'src'), own)

    def test_exact_discovery_reads_only_the_workspaces_own_descriptor(self):
        # What a launcher asks for: never an enclosing binding and never a linked worktree's main checkout.
        from agent_huddle.discovery import discover
        result = self.bind()
        self.assertEqual(discover(self.project, exact=True), result)
        lane, _ = self.worktree()
        self.assertEqual(self.discover(lane)['via_worktree'], str(lane))  # without exact, as before
        for start in (self.sub, lane, lane / 'src'):
            with self.subTest(start=start):
                with self.assertRaises(ValueError) as caught:
                    discover(start, exact=True)
                error = str(caught.exception)
                self.assertIn(f'missing team descriptor: {start / ".agent-huddle" / "team.json"};', error)
                self.assertIn('restore it if it was moved or deleted, or ask the owner to bind this folder again',
                              error)

    def test_bind_lands_on_a_folder_an_earlier_bind_left_its_launcher_in(self):
        # That launcher's stop asks for this folder to be bound again, so the rebind must land here, not on the
        # enclosing repository or binding. Only a real marker folder holding a regular join.py is such evidence.
        from agent_huddle.discovery import workspace_root
        marker = self.sub / '.agent-huddle'
        self.assertEqual(workspace_root(self.sub), self.project)  # no marker: the repository root, as before
        marker.mkdir(mode=0o700)
        self.assertEqual(workspace_root(self.sub), self.project)  # empty
        (marker / 'notes.txt').write_text('unrelated')
        self.assertEqual(workspace_root(self.sub), self.project)  # an unrelated file only
        (marker / 'join.py').mkdir()
        self.assertEqual(workspace_root(self.sub), self.project)  # join.py is a directory
        (marker / 'join.py').rmdir()
        (marker / 'join.py').symlink_to(marker / 'notes.txt')
        self.assertEqual(workspace_root(self.sub), self.project)  # join.py is a symlink
        (marker / 'join.py').unlink()
        (marker / 'join.py').write_text('# launcher\n')
        for start in (self.sub, self.sub / 'deeper'):
            start.mkdir(exist_ok=True)
            with self.subTest(start=start):
                self.assertEqual(workspace_root(start), self.sub)
        # A launcher that cannot be examined is never taken for a missing one, on any Python.
        for python314 in (False, True):
            queries = self.python314_queries() if python314 else nullcontext()
            with self.subTest(python314=python314), self.unexaminable(marker / 'join.py'), queries:
                with self.assertRaisesRegex(OSError, 'simulated I/O error'):
                    workspace_root(self.sub)
        # Inside an enclosing binding too: bind writes the child's own descriptor and leaves the parent's alone.
        parent = self.bind(workspace=self.project)
        saved = self.marker.read_bytes()
        child = self.bind(default_channel='child')
        self.assertEqual(child['team_file'], str(marker / 'team.json'))
        self.assertEqual((self.discover()['default_channel'], self.discover(self.project)), ('child', parent))
        self.assertEqual(self.marker.read_bytes(), saved)
        # A symlinked marker folder is refused, as before.
        shutil.rmtree(marker)
        elsewhere = self.base / 'elsewhere'
        elsewhere.mkdir()
        (elsewhere / 'join.py').write_text('# launcher\n')
        marker.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlink team descriptor'):
            workspace_root(self.sub)

    @unittest.skipIf(os.name == 'nt', 'POSIX ownership and permission bits')
    def test_a_launcher_in_a_marker_folder_another_account_may_write_is_refused(self):
        from agent_huddle.discovery import workspace_root
        marker = self.sub / '.agent-huddle'
        marker.mkdir()
        (marker / 'join.py').write_text('# launcher\n')
        marker.chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'marker directory is writable by another account'):
            workspace_root(self.sub)
        marker.chmod(0o700)
        with patch('os.getuid', return_value=os.getuid() + 1):
            with self.assertRaisesRegex(ValueError, 'marker directory is not owned'):
                workspace_root(self.sub)
        self.assertEqual(workspace_root(self.sub), self.sub)

    def test_unbound_main_checkout_and_plain_trees_behave_as_before(self):
        lane, _ = self.worktree()
        with self.assertRaisesRegex(ValueError, 'no workspace team binding'):
            self.discover(lane / 'src')
        result = self.bind()
        self.assertEqual(self.discover(), result)  # .git is a directory
        shutil.rmtree(self.project / '.git')
        self.assertEqual(self.discover(), result)  # not a repository: the walk reaches the bound project

    def test_team_join_from_a_linked_worktree_joins_the_main_team(self):
        from agent_huddle.team import team_join
        self.bind()
        lane, _ = self.worktree()
        joined = team_join(lane / 'src', 'codex', 'lane-session', None)
        self.assertEqual((joined['status'], joined['project'], joined['root'], joined['identity'], joined['selection']),
                         ('joined', 'demo', str(self.mail), 'planner-build', 'default'))

    def test_a_linked_worktree_reads_its_own_brief_and_routes_where_it_works(self):
        # The brief is tracked, so each worktree has its own copy; its paths mean places in that worktree.
        from agent_huddle.foundation import team_foundation
        from agent_huddle.team import team_join
        self.bind()
        web = self.project / 'web'  # a nested binding, reached from the same subdirectory of the worktree
        (web / '.agent-huddle').mkdir(parents=True)
        (web / '.agent-huddle' / 'team.json').write_text(json.dumps({**json.loads(self.marker.read_bytes()), 'root': str(self.mail)}))
        lane, _ = self.worktree()
        def brief(directory, purpose, path):
            (directory / '.agents' / 'huddle').mkdir(parents=True, exist_ok=True)
            (directory / '.agents' / 'huddle' / 'brief.json').write_text(json.dumps(
                {'version': 1, 'purpose': purpose, 'channels': [{'name': 'docs', 'purpose': 'The docs.', 'paths': [path]}]}))
        for checkout, purpose in ((self.project, 'The main checkout.'), (lane, 'This worktree.')):
            brief(checkout, purpose, 'manual')
            brief(checkout / 'web', purpose, 'pages')
            for place in ('manual/intro', 'web/pages/home'):
                (checkout / place).mkdir(parents=True)
        for start, task, role, identity in ((lane / 'src', lane / 'manual' / 'intro', 'codex', 'planner-docs'),
                                            (lane / 'web', lane / 'web' / 'pages' / 'home', 'reviewer', 'reviewer-docs')):
            with self.subTest(start=start):
                self.assertEqual(team_foundation(self.discover(start))['purpose'], 'This worktree.')
                joined = team_join(start, role, f'{role}-lane', None, path=task)
                self.assertEqual((joined['identity'], joined['selection'], joined['route_path'], joined['foundation']['purpose']),
                                 (identity, 'route', task.parent.name, 'This worktree.'))
        # The main checkout's places are outside the worktree: they route nothing there.
        joined = team_join(lane / 'src', 'reviewer', 'main-place', None, path=self.project / 'manual' / 'intro')
        self.assertEqual((joined['identity'], joined['selection'], joined['route_path']), ('reviewer-build', 'default', None))
        from agent_huddle.foundation import brief_directory
        gone = {**self.discover(lane / 'src'), 'via_worktree': str(self.base)}  # e.g. the worktree was removed since
        with self.assertRaisesRegex(ValueError, 'linked worktree changed since discovery'):
            brief_directory(gone)

    def test_a_join_pinned_to_the_main_checkout_routes_by_the_worktree_it_is_run_in(self):
        # The main checkout's launcher names the main checkout; run in a linked worktree, that worktree's brief applies.
        from agent_huddle.team import team_join
        self.bind()
        lane, entry = self.worktree()
        (lane / '.agents' / 'huddle').mkdir(parents=True)
        (lane / '.agents' / 'huddle' / 'brief.json').write_text(json.dumps(
            {'version': 1, 'purpose': 'This worktree.', 'channels': [{'name': 'docs', 'purpose': 'The docs.', 'paths': ['manual']}]}))
        (lane / 'manual' / 'intro').mkdir(parents=True)
        joined = team_join(self.project, 'codex', 'from-main', None, path=lane / 'manual' / 'intro')
        self.assertEqual((joined['identity'], joined['selection'], joined['route_path'], joined['foundation']['purpose']),
                         ('planner-docs', 'route', 'manual', 'This worktree.'))
        # Any other place outside the bound checkout routes nothing and never decides the team.
        other = self.base / 'elsewhere'
        (other / 'manual').mkdir(parents=True)
        (other / '.git').write_text(f'gitdir: {self.base}/foreign/.git/worktrees/x\n')
        joined = team_join(self.project, 'reviewer', 'from-elsewhere', None, path=other / 'manual')
        self.assertEqual((joined['identity'], joined['selection'], joined['foundation']['status']),
                         ('reviewer-build', 'default', 'absent'))
        # A worktree of this checkout whose links do not agree is refused, never routed by another brief.
        (entry / 'gitdir').write_text(f'{self.base}/moved/.git\n')
        with self.assertRaisesRegex(ValueError, 'invalid linked worktree binding.*backlink'):
            team_join(self.project, 'reviewer', 'broken', None, path=lane / 'manual')

    def test_a_checkout_or_worktree_spelled_in_another_letter_case_routes_by_the_worktree(self):
        # The main checkout's launcher may be reached as MAIN/ while git recorded main/, and --path may spell the
        # worktree unlike its back link: either way it is the same worktree, and its own brief routes.
        from agent_huddle.foundation import brief_directory
        from agent_huddle.team import team_join
        result = self.bind()
        lane, _ = self.worktree()
        main, other = self.other_spelling(self.project), self.other_spelling(lane)
        for checkout, channel in ((self.project, 'main'), (lane, 'feature')):
            (checkout / '.agents' / 'huddle').mkdir(parents=True)
            (checkout / '.agents' / 'huddle' / 'brief.json').write_text(json.dumps({'version': 1, 'purpose': channel,
                'channels': [{'name': channel, 'purpose': channel, 'paths': ['src']}]}))
        self.assertEqual(brief_directory({**self.discover(main), 'via_worktree': str(lane)}), lane)
        # The worktree as realpath() spells it: as typed here, and as the disk spells it on Windows.
        self.assertEqual(self.discover(other / 'src'), {**result, 'via_worktree': str(Path(os.path.realpath(other)))})
        for role, workspace, place in (('codex', main, lane), ('reviewer', self.project, other)):
            with self.subTest(workspace=workspace, place=place):
                joined = team_join(workspace, role, role + '-spelled', None, path=place / 'src')
                self.assertEqual([joined[key] for key in ('selection', 'channel', 'route_path')],
                                 ['route', 'feature', 'src'])
                self.assertEqual(joined['foundation']['purpose'], 'feature')

    def test_a_worktree_inside_the_main_checkout_routes_by_its_own_brief(self):
        # Claude Code keeps worktrees in <checkout>/.claude/worktrees/: below the main checkout by path, yet its own tree.
        from agent_huddle.team import team_join
        self.bind()
        (self.project / '.agents' / 'huddle').mkdir(parents=True)
        (self.project / '.agents' / 'huddle' / 'brief.json').write_text(json.dumps(
            {'version': 1, 'purpose': 'The main checkout.', 'channels': [{'name': 'docs', 'purpose': 'Main docs.', 'paths': ['.claude/**']}]}))
        lane, _ = self.worktree(inside=True)
        (lane / '.agents' / 'huddle').mkdir(parents=True)
        (lane / '.agents' / 'huddle' / 'brief.json').write_text(json.dumps(
            {'version': 1, 'purpose': 'This worktree.', 'channels': [{'name': 'docs', 'purpose': 'The docs.', 'paths': ['manual']}]}))
        (lane / 'manual' / 'intro').mkdir(parents=True)
        joined = team_join(self.project, 'codex', 'nested', None, path=lane / 'manual' / 'intro')
        self.assertEqual((joined['selection'], joined['route_path'], joined['foundation']['purpose']),
                         ('route', 'manual', 'This worktree.'))
        # A plain folder of the main checkout is still routed by the main checkout's brief.
        (self.project / '.claude' / 'notes').mkdir(parents=True)
        joined = team_join(self.project, 'reviewer', 'main-place', None, path=self.project / '.claude' / 'notes')
        self.assertEqual((joined['selection'], joined['route_path'], joined['foundation']['purpose']),
                         ('route', '.claude/**', 'The main checkout.'))

    @unittest.skipIf(os.name == 'nt' or os.geteuid() == 0, 'POSIX search permission, which root bypasses')
    def test_a_place_that_cannot_be_examined_never_blocks_the_join(self):
        # Asking whether --path is in a linked worktree is routing, and routing never refuses a join: a place that
        # cannot be examined proves no worktree and is routed as any place is (a symlink loop routes nowhere).
        from agent_huddle.team import team_join
        self.write_config(['planner', 'reviewer', 'tester'])  # one role per place, so no join resumes another's seat
        self.bind()
        (self.project / '.agents' / 'huddle').mkdir(parents=True)
        (self.project / '.agents' / 'huddle' / 'brief.json').write_text(json.dumps(
            {'version': 1, 'purpose': 'Main.', 'channels': [{'name': 'docs', 'purpose': 'Docs.', 'paths': ['**']}]}))
        self.worktree()  # the checkout has linked worktrees, so the question is really asked
        (self.project / 'loopy').symlink_to(self.project / 'loopy')
        (self.project / 'locked').mkdir()
        (self.project / 'stray').mkdir()
        (self.project / 'stray' / '.git').write_text('gitdir: elsewhere\n')
        for name, mode in (('locked', 0o000), ('stray/.git', 0o000)):
            os.chmod(self.project / name, mode)
            self.addCleanup(os.chmod, self.project / name, 0o700)
        for role, place, expected in (('planner', 'loopy/x', ('default', None)), ('reviewer', 'locked/x', ('route', '**')),
                                      ('tester', 'stray/x', ('route', '**'))):
            with self.subTest(place=place):
                joined = team_join(self.project, role, 'probe-' + role, None, path=self.project / place)
                self.assertEqual((joined['selection'], joined['route_path'], joined['foundation']['purpose']),
                                 (*expected, 'Main.'))

    @unittest.skipIf(shutil.which('git') is None, 'git is not installed')
    def test_a_stale_worktree_registration_is_refused_not_routed_by_the_main_checkout(self):
        # The worktree's entry in <main>/.git/worktrees is gone (pruned or moved): its .git file still names this
        # checkout, so the join stops with the reason instead of quietly taking the main checkout's default channel.
        from agent_huddle.discovery import worktree_holding
        from agent_huddle.team import team_join
        self.bind()
        self.assertEqual(self.git('init', '-q').returncode, 0)
        self.assertEqual(self.git('commit', '-q', '--allow-empty', '-m', 'init').returncode, 0)
        lane = self.base / 'git-lane'
        added = self.git('worktree', 'add', '-q', '--detach', str(lane))
        self.assertEqual(added.returncode, 0, added.stderr)
        (lane / 'src').mkdir()
        self.assertEqual(worktree_holding(self.project, lane / 'src'), lane)  # control: registered, it routes there
        metadata = self.project / '.git' / 'worktrees'
        metadata.rename(metadata.with_name('saved-worktrees'))
        with self.assertRaisesRegex(ValueError, 'invalid linked worktree binding'):
            worktree_holding(self.project, lane / 'src')
        with self.assertRaisesRegex(ValueError, 'invalid linked worktree binding'):
            team_join(self.project, 'codex', 'stale-lane', None, path=lane / 'src')

    def test_a_stale_registration_is_refused_however_the_main_checkout_is_spelled(self):
        # The launcher may name the main checkout MAIN/ while git recorded main/: still this checkout's worktree.
        from agent_huddle.discovery import worktree_holding
        from agent_huddle.team import team_join
        self.bind()
        lane, _ = self.worktree()
        main = self.other_spelling(self.project)
        self.assertEqual(worktree_holding(main, lane / 'src'), lane)  # control: registered, it routes there
        metadata = self.project / '.git' / 'worktrees'
        metadata.rename(metadata.with_name('saved-worktrees'))
        with self.assertRaisesRegex(ValueError, 'invalid linked worktree binding'):
            worktree_holding(main, lane / 'src')
        with self.assertRaisesRegex(ValueError, 'invalid linked worktree binding'):
            team_join(main, 'codex', 'stale-spelled', None, path=lane / 'src')

    def test_only_a_pointer_into_this_checkouts_worktrees_is_a_worktree_of_it(self):
        from agent_huddle.discovery import worktree_holding
        for name, relative, inside in (('absolute', False, False), ('relative', True, False), ('inside', False, True)):
            lane, _ = self.worktree(relative, name, inside)
            with self.subTest(worktree=name):
                self.assertEqual(worktree_holding(self.project, lane / 'src'), lane)
        other, pruned = self.base / 'other', self.base / 'pruned'
        (other / '.git' / 'worktrees' / 'x').mkdir(parents=True)
        (pruned / '.git').mkdir(parents=True)  # another checkout whose worktree entries are gone
        (self.project / '.git' / 'modules' / 'sub' / 'worktrees' / 'x').mkdir(parents=True)
        places = {
            "another checkout's worktree": f'{other}/.git/worktrees/x',
            "another checkout's pruned worktree": f'{pruned}/.git/worktrees/x',
            'a missing checkout': f'{self.base}/foreign/.git/worktrees/x',
            "a submodule of this checkout": f'{self.project}/.git/modules/sub',
            "a worktree of this checkout's submodule": f'{self.project}/.git/modules/sub/worktrees/x',
        }
        for index, (case, pointer) in enumerate(places.items()):
            place = self.base / f'place{index}'
            (place / 'src').mkdir(parents=True)
            (place / '.git').write_text(f'gitdir: {pointer}\n')
            with self.subTest(case=case):
                self.assertIsNone(worktree_holding(self.project, place / 'src'))
        # A place whose pointer cannot be examined proves no worktree: routing never refuses a join.
        place = self.base / 'unexaminable'
        (place / 'src').mkdir(parents=True)
        (place / '.git').write_text(f'gitdir: {other}/.git/worktrees/x\n')
        for broken in (other / '.git', other / '.git' / 'worktrees'):
            with self.subTest(broken=broken.name), self.unexaminable(broken):
                self.assertIsNone(worktree_holding(self.project, place / 'src'))

    @unittest.skipIf(shutil.which('git') is None, 'git is not installed')
    def test_real_git_worktrees_reach_the_main_team(self):
        # A hook or `git rebase --exec` exports GIT_DIR and GIT_INDEX_FILE; git must still act only on this repository.
        outer = self.base / 'outer'
        with patch.dict(os.environ, {name: str(outer / name) for name in ('GIT_DIR', 'GIT_INDEX_FILE')}):
            self.real_git_worktrees()
        self.assertFalse(outer.exists())

    def git(self, *args):
        """Run git in the project with no user or system configuration and none of the caller's GIT_ variables."""
        home = self.base / 'git-home'
        home.mkdir(exist_ok=True)
        env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
        env.update(HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args],
                              cwd=self.project, env=env, capture_output=True, text=True)

    def real_git_worktrees(self):
        result = self.bind()
        git = self.git
        self.assertEqual(git('init', '-q').returncode, 0)
        self.assertEqual(git('commit', '-q', '--allow-empty', '-m', 'init').returncode, 0)
        for options in ((), ('--relative-paths',)):
            with self.subTest(options=options):
                lane = self.base / f'git-lane{len(options)}'
                added = git('worktree', 'add', '-q', *options, str(lane))
                if added.returncode and 'relative-paths' in added.stderr:
                    self.skipTest('this git predates --relative-paths (2.48)')
                self.assertEqual(added.returncode, 0, added.stderr)
                self.assertEqual(self.discover(lane), {**result, 'via_worktree': str(lane)})
        # A bare clone stored at <dir>/.git, with a worktree and a binding in <dir>: refused, never <dir>'s team.
        bare, lane = self.base / 'bare', self.base / 'bare-lane'
        self.assertEqual(git('clone', '-q', '--bare', str(self.project), str(bare / '.git')).returncode, 0)
        added = git('-C', str(bare / '.git'), 'worktree', 'add', '-q', str(lane))
        self.assertEqual(added.returncode, 0, added.stderr)
        self.bind(workspace=bare)
        with self.assertRaisesRegex(ValueError, 'invalid linked worktree binding.*bare repository'):
            self.discover(lane)


if __name__ == '__main__':
    unittest.main()
