"""Only temporary user config directories and workspace markers are used here."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import ssl
import stat
import tempfile
from unittest import TestCase, mock, skipIf

from agent_huddle import clientconf, pairing, tlspin
from agent_huddle.hostconfig import _STAGED
from agent_huddle.remote import PairedRemote


class ClientConfigTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.der = tlspin.certificate(bytes(range(32)))

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.work = self.home / "checkout"
        self.work.mkdir()
        self.hub = "a" * 32
        self.machine = "b" * 32
        self.secret = "c" * 64
        self.credential = f"ah1_{self.machine}_{self.secret}"
        self.reply = dict(hub_id=self.hub, machine_id=self.machine, credential=self.credential, project="demo",
                          roles=["builder"], channels=None, aliases={"claude": "builder"}, default_channel="review",
                          repo_ids=[], send_allowed=True, addresses=["hub.example:8770"], server_proof="9" * 64)
        self.paired = PairedRemote(self.reply, self.der)
        self.marker = self.work / ".agent-huddle" / "remote.json"

    def save(self, **kwargs):
        return clientconf.save_pairing(self.paired, home=self.home, **kwargs)

    def test_forget_removes_only_the_named_private_record_and_the_old_workspace_serves_a_fresh_pairing(self):
        absent = {"hub_id": self.hub, "forgotten": False}
        self.assertEqual(clientconf.forget_pairing(self.hub, home=self.home), absent)
        with self.assertRaisesRegex(ValueError, "invalid hub identifier"):
            clientconf.forget_pairing("../" + self.hub, home=self.home)
        self.assertEqual(list(self.home.iterdir()), [self.work])
        path = Path(self.save(workspace=self.work)["hub_file"])
        marker = self.marker.read_bytes()
        other = PairedRemote({**self.reply, "hub_id": "d" * 32}, self.der)
        other_file = Path(clientconf.save_pairing(other, home=self.home)["hub_file"])
        other_before = other_file.read_bytes()
        with mock.patch.object(os, "scandir", side_effect=AssertionError("forget must not scan")):
            self.assertEqual(clientconf.forget_pairing(self.hub, home=self.home),
                             {"hub_id": self.hub, "forgotten": True})
            self.assertEqual(clientconf.forget_pairing(self.hub, home=self.home), absent)
        self.assertFalse(path.exists())
        self.assertEqual(other_file.read_bytes(), other_before)
        self.assertEqual(self.marker.read_bytes(), marker)
        self.reply["machine_id"] = "e" * 32
        self.reply["credential"] = "ah1_" + self.reply["machine_id"] + "_" + "f" * 64
        self.save()
        saved = clientconf.load_saved_pairing(clientconf.bound_hub_id(self.work), home=self.home)
        self.assertEqual(saved.record["machine_id"], self.reply["machine_id"])
        self.assertEqual(self.marker.read_bytes(), marker)

    def test_a_forget_waiting_for_the_lock_keeps_a_replacement_pairing(self):
        self.save()
        lock = clientconf.binding_lock

        @contextmanager
        def replace_before_lock(directory):
            with mock.patch.object(clientconf, "binding_lock", lock):
                clientconf.forget_pairing(self.hub, home=self.home)
                self.reply["machine_id"] = "e" * 32
                self.reply["credential"] = "ah1_" + self.reply["machine_id"] + "_" + "f" * 64
                self.save()
            with lock(directory):
                yield

        with mock.patch.object(clientconf, "binding_lock", replace_before_lock):
            with self.assertRaisesRegex(ValueError, "changed"):
                clientconf.forget_pairing(self.hub, home=self.home)
        self.assertEqual(clientconf.load_saved_pairing(self.hub, home=self.home).record["credential"],
                         self.reply["credential"])

    def test_private_save_holds_the_lock_used_by_forget(self):
        held = set()
        lock, publish = clientconf.binding_lock, clientconf._publish

        @contextmanager
        def track_lock(directory):
            with lock(directory):
                held.add(directory)
                try:
                    yield
                finally:
                    held.remove(directory)

        def check_publication(path, data, *, private):
            self.assertIn(path.parent, held)
            return publish(path, data, private=private)

        with mock.patch.object(clientconf, "binding_lock", track_lock):
            with mock.patch.object(clientconf, "_publish", check_publication):
                self.save()

    def test_forget_retry_completes_the_sync_after_an_interrupted_removal(self):
        path = Path(self.save()["hub_file"])
        with mock.patch.object(clientconf, "_sync_dir", side_effect=OSError("interrupted sync")):
            with self.assertRaisesRegex(OSError, "interrupted sync"):
                clientconf.forget_pairing(self.hub, home=self.home)
        self.assertFalse(path.exists())
        with mock.patch.object(clientconf, "_sync_dir", wraps=clientconf._sync_dir) as sync:
            self.assertFalse(clientconf.forget_pairing(self.hub, home=self.home)["forgotten"])
            sync.assert_called_once_with(path.parent)

    def test_forget_refuses_foreign_contents_and_another_link_without_scanning(self):
        record = Path(self.save()["hub_file"])
        other = record.with_name("other")
        try:
            os.link(record, other)
        except OSError:
            self.skipTest("hard links unavailable")
        with mock.patch.object(os, "scandir", side_effect=AssertionError("forget must not scan")):
            with self.assertRaises(ValueError):
                clientconf.forget_pairing(self.hub, home=self.home)
        self.assertTrue(os.path.samefile(record, other))
        other.unlink()
        record.write_text('{"owner_file":true}')
        with self.assertRaises(ValueError):
            clientconf.forget_pairing(self.hub, home=self.home)
        self.assertEqual(record.read_text(), '{"owner_file":true}')

    def test_preview_is_read_only_and_save_keeps_secrets_out_of_the_workspace_and_result(self):
        clientconf.preflight_pairing(home=self.home, workspace=self.work)
        self.assertEqual(list(self.home.iterdir()), [self.work])
        self.assertEqual(list(self.work.iterdir()), [])
        result = self.save(workspace=self.work)
        path = Path(result["hub_file"])
        data = json.loads(path.read_bytes())
        self.assertEqual((data["credential"], data["pin_sha256"], ssl.PEM_cert_to_DER_cert(data["certificate_pem"])),
                         (self.credential, pairing.fingerprint(self.der).hex(), self.der))
        self.assertEqual((data["roles"], data["channels"], data["send_allowed"]), (["builder"], None, True))
        self.assertNotIn("server_proof", data)
        marker = json.loads(self.marker.read_bytes())
        self.assertEqual(marker, {"version": 1, "hub_id": self.hub, "project": "demo", "default_channel": "review",
                                  "aliases": {"claude": "builder"}})
        self.assertEqual(result, dict(hub_id=self.hub, machine_id=self.machine, project="demo",
                                      hub_file=str(path), binding=str(self.marker)))
        self.assertNotIn(self.credential, repr(result))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        times = path.stat().st_mtime_ns, self.marker.stat().st_mtime_ns
        self.assertEqual(self.save(workspace=self.work), result)
        self.assertEqual((path.stat().st_mtime_ns, self.marker.stat().st_mtime_ns), times)

    def test_refuse_local_or_existing_remote_binding_before_consuming_invite(self):
        self.marker.parent.mkdir(mode=0o700)
        for name in ("team.json", "remote.json"):
            p = self.marker.with_name(name)
            p.write_text("owner file")
            try:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    clientconf.preflight_pairing(home=self.home, workspace=self.work)
                self.assertEqual(p.read_text(), "owner file")
            finally:
                p.unlink()
        self.assertEqual(list(self.home.iterdir()), [self.work])

    def test_same_hub_other_credential_never_overwrites_existing_file(self):
        result = self.save()
        path = Path(result["hub_file"])
        old = path.read_bytes()
        self.reply["credential"] = f"ah1_{self.machine}_" + "0" * 64
        with self.assertRaises(ValueError) as caught:
            self.save(workspace=self.work)
        self.assertEqual(path.read_bytes(), old)
        self.assertFalse(self.marker.exists())
        self.assertNotIn(self.credential, str(caught.exception))
        self.assertNotIn(self.reply["credential"], str(caught.exception))
        self.assertIn("revoke", str(caught.exception))

    @skipIf(os.name == "nt", "publication uses rename on Windows")
    def test_saved_record_survives_an_interrupted_link_publication(self):
        result = self.save()
        path = Path(result["hub_file"])
        twin = path.with_name(_STAGED + "interrupted")
        os.link(path, twin)
        saved = clientconf.load_saved_pairing(self.hub, home=self.home)
        self.assertEqual(saved.record["machine_id"], self.machine)
        self.assertTrue(twin.exists())
        self.assertEqual(path.stat().st_nlink, 2)
        self.assertEqual(self.save(), result)
        self.assertFalse(twin.exists())
        self.assertEqual(path.stat().st_nlink, 1)

    def test_destination_failure_after_private_save_recovers_without_repairing(self):
        publish = clientconf._setup_write

        def fail_marker(path, *args, **kwargs):
            if path == self.marker:
                raise OSError("workspace became read-only")
            return publish(path, *args, **kwargs)

        with mock.patch.object(clientconf, "_setup_write", side_effect=fail_marker):
            with self.assertRaisesRegex(ValueError, "saved") as caught:
                self.save(workspace=self.work)
        self.assertNotIn(self.credential, str(caught.exception))
        self.assertFalse(self.marker.exists())
        result = clientconf.bind_saved_pairing(self.hub, workspace=self.work, home=self.home)
        self.assertEqual(result["binding"], str(self.marker))
        self.assertEqual(json.loads(self.marker.read_bytes())["project"], "demo")

    def test_workspace_is_checked_again_after_acquiring_the_binding_lock(self):
        real_lock = clientconf.binding_lock

        @contextmanager
        def local_bound_first(marker_dir):
            if marker_dir == self.marker.parent:
                marker_dir.mkdir(mode=0o700)
                (marker_dir / "team.json").write_text("{}")
            with real_lock(marker_dir):
                yield

        with mock.patch.object(clientconf, "binding_lock", side_effect=local_bound_first):
            with self.assertRaisesRegex(ValueError, "Credential saved privately"):
                self.save(workspace=self.work)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.marker.with_name("team.json").read_text(), "{}")
        self.assertEqual(len(list(self.home.rglob(f"{self.hub}.json"))), 1)

    def test_postpublication_sync_error_does_not_report_success(self):
        publish = clientconf._setup_write

        def fail_after_publication(*args, **kwargs):
            publish(*args, **kwargs)
            raise OSError("directory sync failed")

        with mock.patch.object(clientconf, "_setup_write", side_effect=fail_after_publication):
            with self.assertRaisesRegex(ValueError, "saved.*sync") as caught:
                self.save(workspace=self.work)
        self.assertNotIn(self.secret, str(caught.exception))
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.save(workspace=self.work)["binding"], str(self.marker))

    def test_explicit_home_and_platform_config_override(self):
        from agent_huddle.chatseat import machine_key_path
        custom = self.home / "user-config"
        custom.mkdir(mode=0o700)
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(custom), "LOCALAPPDATA": str(custom)}):
            self.assertEqual(Path(clientconf.save_pairing(self.paired)["hub_file"]).parent, custom / "agent-huddle/hubs")
            private = Path(self.save()["hub_file"])
            self.assertEqual(private.parent, machine_key_path({}, home=self.home).parent / "hubs")

    def test_workspace_must_not_contain_the_private_config(self):
        fake_home = self.work / "home"
        fake_home.mkdir()
        with self.assertRaisesRegex(ValueError, "outside"):
            clientconf.preflight_pairing(home=fake_home, workspace=self.work)
        self.assertEqual(list(fake_home.iterdir()), [])

    def test_concurrent_credentials_never_overwrite_one_another(self):
        def save(i):
            fields = dict(self.reply, credential=f"ah1_{self.machine}_" + str(i) * 64)
            try:
                clientconf.save_pairing(PairedRemote(fields, self.der), home=self.home)
                return fields["credential"]
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            winners = [v for v in pool.map(save, range(4)) if v]
        self.assertEqual(len(winners), 1)
        (path,) = list(self.home.rglob(f"{self.hub}.json"))
        self.assertEqual(json.loads(path.read_bytes())["credential"], winners[0])

    def test_refuse_unsafe_destination_and_unusable_private_file(self):
        result = self.save()
        path = Path(result["hub_file"])
        old = path.read_bytes()
        if os.name != "nt":
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                clientconf.bind_saved_pairing(self.hub, workspace=self.work, home=self.home)
            path.chmod(0o600)
            self.marker.parent.mkdir(mode=0o500)
            try:
                with self.assertRaises(ValueError):
                    clientconf.preflight_pairing(home=self.home, workspace=self.work)
            finally:
                self.marker.parent.chmod(0o700)
        path.write_bytes(old.replace(b'"pin_sha256": "', b'"pin_sha256": "00'))
        with self.assertRaises(ValueError):
            clientconf.bind_saved_pairing(self.hub, workspace=self.work, home=self.home)
        damaged = json.loads(old)
        damaged["certificate_pem"] = None
        path.write_text(json.dumps(damaged))
        with self.assertRaisesRegex(ValueError, "invalid saved"):
            clientconf.bind_saved_pairing(self.hub, workspace=self.work, home=self.home)
        path.write_text(json.dumps(list(json.loads(old).items())))
        with self.assertRaisesRegex(ValueError, "invalid saved"):
            clientconf.bind_saved_pairing(self.hub, workspace=self.work, home=self.home)
        self.assertFalse(self.marker.exists())

    def test_load_returns_secret_only_in_redacted_private_object_and_resolves_public_marker(self):
        result = self.save(workspace=self.work)
        record = clientconf.load_saved_pairing(self.hub, home=self.home)
        self.assertEqual((record.record["credential"], record.peer_der), (self.credential, self.der))
        self.assertNotIn(self.credential, repr(record))
        self.assertNotIn("BEGIN CERTIFICATE", repr(record))
        nested = self.work / "subfolder"
        nested.mkdir()
        self.assertEqual(clientconf.bound_hub_id(nested), self.hub)
        Path(result["hub_file"]).unlink()
        self.assertEqual(clientconf.bound_hub_project(nested), (self.hub, "demo"))
        self.assertEqual(clientconf.bound_hub_id(nested), self.hub)  # no need to open the private file to choose it
        with self.assertRaises(ValueError):
            clientconf.load_saved_pairing(self.hub, home=self.home)

    def test_bound_hub_refuses_mixed_or_malformed_public_descriptor(self):
        self.marker.parent.mkdir(mode=0o700)
        fields = {"version": 1, "hub_id": self.hub, "project": "demo", "default_channel": None, "aliases": {}}
        for changes in ({"credential": self.credential}, {"version": True}, {"hub_id": "../elsewhere"}, {"project": {}},
                        {"default_channel": 41}, {"aliases": []}):
            self.marker.write_text(json.dumps({**fields, **changes}))
            with self.assertRaises(ValueError) as caught:
                clientconf.bound_hub_id(self.work)
            self.assertNotIn(self.credential, str(caught.exception))
        self.marker.write_text(json.dumps(fields))
        self.marker.with_name("team.json").write_text("{}")
        with self.assertRaises(ValueError):
            clientconf.bound_hub_id(self.work)
