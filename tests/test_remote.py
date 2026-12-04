"""Client pairing over deterministic in-memory TLS/HTTP fixtures."""
from io import BytesIO
import json
import ssl
from unittest import TestCase, mock

from agent_huddle import pairing, remote


class Reply:
    def __init__(self, body=b"", status=200, *, length=None):
        self.status = status
        self.length = len(body) if length is None else length
        self.stream = BytesIO(body)
        self.read = mock.Mock(wraps=self.stream.read)

    def getheader(self, name):
        return {"Content-Type": "application/json", "X-Huddle-Protocol": "1"}.get(name)

    def close(self):
        self.stream.close()


class RemotePairTests(TestCase):
    def setUp(self):
        self.code = "0000-1111-2222-3333"
        self.line = f"ah1:one.example:8770,two.example:8770:{self.code}"
        self.der = b"offline test DER"
        self.fp = pairing.fingerprint(self.der)
        self.mach = "1" * 32
        self.hub = "2" * 32
        self.credential = "ah1_" + self.mach + "_" + "e" * 64
        self.fields = dict(hub_id=self.hub, machine_id=self.mach, credential=self.credential,
                           project="demo", roles=["builder"], channels=None, aliases={}, default_channel=None,
                           addresses=["two.example:8770", "one.example:8770"], repo_ids=[], send_allowed=True)
        self.conn = mock.Mock()
        self.conn.sock.getpeercert.return_value = self.der
        self.factory = self.enter_patch(mock.patch.object(remote, "HTTPSConnection", return_value=self.conn))
        self.conn.getresponse.side_effect = self.reply

    def enter_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def reply(self, **updates):
        method, path, = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1/pair"))
        request = json.loads(self.conn.request.call_args.kwargs["body"])
        self.assertEqual(set(request), {"nonce", "proof"})
        key, nonce = pairing.invite_key(self.code), bytes.fromhex(request["nonce"])
        self.assertEqual(request["proof"], pairing.client_proof(key, self.fp, nonce).hex())
        fields = {**self.fields, **updates}
        proof = pairing.server_proof(key, self.fp, nonce, fields["credential"]).hex()
        return Reply(json.dumps({"server_proof": proof, **fields}).encode())

    def test_one_connection_verifies_full_pin_and_returns_grant_and_der(self):
        paired = remote.pair_remote(self.line + ":sha256=" + self.fp.hex())
        self.assertEqual(paired.peer_der, self.der)
        self.assertEqual(paired.short_key, pairing.short_key(self.fp))
        self.assertEqual(paired.reply, {**self.fields, "server_proof": paired.reply["server_proof"]})
        self.assertNotIn(self.credential, repr(paired))
        self.assertEqual(self.conn.auto_open, 0)
        self.conn.sock.getpeercert.assert_called_once_with(binary_form=True)
        self.conn.close.assert_called_once()
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["X-Huddle-Protocol"], "1")
        self.assertEqual(self.factory.call_args.kwargs["context"].minimum_version, ssl.TLSVersion.TLSv1_3)

    def test_pin_mismatch_sends_nothing(self):
        with self.assertRaisesRegex(remote.PairingError, "certificate") as caught:
            remote.pair_remote(self.line + ":sha256=" + ("00" * 32))
        self.assertNotIsInstance(caught.exception, remote.PairingOutcomeUnknown)
        self.conn.request.assert_not_called()
        self.conn.close.assert_called_once()
        self.assertEqual(self.factory.call_count, 1)

    def test_only_connect_failure_uses_next_address_and_each_call_gets_a_fresh_nonce(self):
        first = mock.Mock()
        first.connect.side_effect = OSError("offline fixture")
        self.factory.side_effect = [first, self.conn, self.conn]
        remote.pair_remote(self.line)
        remote.pair_remote(self.line)
        self.assertEqual([c.args[:2] for c in self.factory.call_args_list],
                         [("one.example", 8770), ("two.example", 8770), ("one.example", 8770)])
        first.request.assert_not_called()
        first.close.assert_called_once()
        self.assertEqual(len({json.loads(c.kwargs["body"])["nonce"] for c in self.conn.request.call_args_list}), 2)

    def test_all_addresses_unreachable_means_nothing_sent(self):
        self.conn.connect.side_effect = OSError("offline fixture")
        with self.assertRaisesRegex(remote.PairingError, "Nothing sent") as caught:
            remote.pair_remote(self.line)
        self.assertNotIsInstance(caught.exception, remote.PairingOutcomeUnknown)
        self.assertEqual(self.factory.call_count, 2)
        self.conn.request.assert_not_called()

    def test_lost_response_and_failed_submission_have_unknown_outcome(self):
        for stage in ("request", "getresponse"):
            with self.subTest(stage=stage):
                self.factory.reset_mock()
                getattr(self.conn, stage).side_effect = OSError(self.credential)
                with self.assertRaises(remote.PairingOutcomeUnknown) as caught:
                    remote.pair_remote(self.line)
                self.assertIn("new invite", str(caught.exception))
                self.assertIn("remote list", str(caught.exception))
                self.assertNotIn(self.credential, str(caught.exception))
                self.assertEqual(self.factory.call_count, 1)
                getattr(self.conn, stage).side_effect = None

    def test_unusable_200_does_not_return_credentials_or_retry(self):
        cap = 512 * 1024
        oversized = Reply(length=cap + 1)
        def duplicate_field():
            raw = self.reply().stream.getvalue()
            return Reply(raw[:-1] + b', "send_allowed": true}')

        for response in (lambda: oversized, duplicate_field, lambda: Reply(b"broken"),
                         lambda: Reply(b"{}", length=30), lambda: self.reply(server_proof="0" * 64),
                         lambda: self.reply(machine_id="a" * 32), lambda: self.reply(addresses=[""]),
                         lambda: self.reply(send_allowed=1), lambda: self.reply(unexpected="field"),
                         lambda: self.reply(hub_id="0"), lambda: self.reply(credential="ah1_wrong"),
                         lambda: self.reply(default_channel="unset", channels=[]),
                         lambda: self.reply(aliases={"codex": "ungranted"}),
                         lambda: self.reply(channels="all"), lambda: self.reply(roles=[])):
            with self.subTest(response=response):
                self.factory.reset_mock()
                self.conn.getresponse.side_effect = response
                with self.assertRaises(remote.PairingOutcomeUnknown) as caught:
                    remote.pair_remote(self.line)
                self.assertNotIn(self.credential, str(caught.exception))
                self.assertEqual(self.factory.call_count, 1)
        oversized.read.assert_not_called()

    def test_bounded_body_and_exact_frame_limit(self):
        cap = 512 * 1024

        def at_limit(declared=True):
            response = Reply(self.reply().stream.getvalue().ljust(cap, b" "))
            if not declared:
                response.length = None
            self.addCleanup(response.read.assert_called_once_with, cap if declared else cap + 1)
            return response

        self.conn.getresponse.side_effect = at_limit
        self.assertEqual(remote.pair_remote(self.line).reply["project"], "demo")
        self.conn.getresponse.side_effect = lambda: at_limit(declared=False)
        self.assertEqual(remote.pair_remote(self.line).reply["project"], "demo")
        response = Reply(b" " * (cap + 1))
        response.length = None
        self.conn.getresponse.side_effect = lambda: response
        with self.assertRaises(remote.PairingOutcomeUnknown):
            remote.pair_remote(self.line)
        response.read.assert_called_once_with(cap + 1)

    def test_bad_proof_is_refused_before_reading_grant_fields(self):
        self.conn.getresponse.side_effect = lambda: self.reply(server_proof="0" * 64, roles=None)
        with mock.patch.object(remote, "grant_fields") as validate:
            with self.assertRaises(remote.PairingOutcomeUnknown) as caught:
                remote.pair_remote(self.line)
            validate.assert_not_called()
        self.assertIn("prove", str(caught.exception))

    def test_refused_or_redirected_status_does_not_read_body_or_retry(self):
        for status in (301, 400, 401, 429, 503):
            with self.subTest(status=status):
                response = Reply(self.credential.encode(), status)
                self.conn.getresponse.side_effect = lambda: response
                self.factory.reset_mock()
                with self.assertRaises(remote.PairingError) as caught:
                    remote.pair_remote(self.line)
                self.assertNotIsInstance(caught.exception, remote.PairingOutcomeUnknown)
                self.assertNotIn(self.credential, str(caught.exception))
                response.read.assert_not_called()
                self.assertEqual(self.factory.call_count, 1)


class RemoteStatusTests(TestCase):
    @classmethod
    def setUpClass(cls):
        from agent_huddle import tlspin
        cls.der = tlspin.certificate(bytes(range(32)))

    def setUp(self):
        from agent_huddle import clientconf
        self.hub = "0" * 32
        self.machine = "1" * 32
        self.credential = "ah1_" + self.machine + "_" + "2" * 64
        addresses = ["one.example:8770", "two.example:8770"]
        self.grant = dict(roles=["reader"], channels=["news"], aliases={}, default_channel="news", send_allowed=False)
        self.hello = {"hub_id": self.hub, "project": "demo", "grant": self.grant, "server_version": "0.7.0", "protocol": 1}
        record = dict(hub_id=self.hub, machine_id=self.machine, project="demo", credential=self.credential,
                      roles=["writer"], channels=None, aliases={}, default_channel=None, send_allowed=True,
                      addresses=addresses, repo_ids=[])
        load = mock.patch.object(clientconf, "load_saved_pairing",
                                 return_value=clientconf.SavedPairing(record=record, peer_der=self.der))
        self.load = load.start()
        self.addCleanup(load.stop)
        self.conn = mock.Mock()
        self.conn.sock.getpeercert.return_value = self.der
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(self.hello).encode())
        factory = mock.patch.object(remote, "HTTPSConnection", return_value=self.conn)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def status(self):
        return remote.remote_status(self.hub, home="disposable unused home")

    def test_verified_hello_returns_current_public_grant_and_sends_bearer_only_after_pin_check(self):
        def request(method, path, *, body, headers):
            self.conn.connect.assert_called_once_with()
            self.conn.sock.getpeercert.assert_called_once_with(binary_form=True)
            self.assertEqual((method, path, json.loads(body)), ("POST", "/v1/hello", {}))
            self.assertEqual(headers["Authorization"], "Bearer " + self.credential)
            self.assertEqual(headers["X-Huddle-Protocol"], "1")
        self.conn.request.side_effect = request
        result = self.status()
        self.assertEqual(result, self.hello)
        self.assertNotIn(self.credential, repr(result))
        self.assertFalse(result["grant"]["send_allowed"])
        self.assertEqual(self.factory.call_args.kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.factory.call_args.kwargs["context"].minimum_version, ssl.TLSVersion.TLSv1_3)
        self.assertEqual(self.conn.auto_open, 0)

    def test_unreachable_then_changed_certificate_sends_no_bearer(self):
        first = mock.Mock()
        first.connect.side_effect = OSError("network unavailable")
        self.conn.sock.getpeercert.return_value = b"other fixture"
        self.factory.side_effect = [first, self.conn]
        with self.assertRaisesRegex(ValueError, "certificate") as caught:
            self.status()
        self.assertNotIn(self.credential, str(caught.exception))
        first.request.assert_not_called()
        self.conn.request.assert_not_called()
        self.assertEqual([c.args[:2] for c in self.factory.call_args_list],
                         [("one.example", 8770), ("two.example", 8770)])

    def test_wrong_hub_project_grant_or_version_is_never_returned(self):
        for change in ({"hub_id": "f"*32}, {"project": "elsewhere"}, {"protocol": True}, {"server_version": []},
                       {"grant": {"roles": ["builder"]}}, {"grant": {**self.grant, "send_allowed": "yes"}},
                       {"grant": {**self.grant, "addresses": []}}, {"unexpected": self.credential}):
            self.conn.getresponse.side_effect = lambda: Reply(json.dumps({**self.hello, **change}).encode())
            with self.subTest(keys=list(change)), self.assertRaises(ValueError) as caught:
                self.status()
            self.assertNotIn(self.credential, str(caught.exception))

    def test_refused_or_missing_response_never_returns_stored_grant(self):
        for code in (301, 401, 403, 503):
            response = Reply(self.credential.encode(), code)
            self.conn.getresponse.side_effect = lambda: response
            with self.assertRaisesRegex(ValueError, str(code)) as caught:
                self.status()
            response.read.assert_not_called()
            self.assertNotIn(self.credential, str(caught.exception))
        self.conn.getresponse.side_effect = OSError(self.credential)
        with self.assertRaises(ValueError) as caught:
            self.status()
        self.assertNotIn(self.credential, str(caught.exception))


class RemoteJoinTests(TestCase):
    def setUp(self):
        from agent_huddle import clientconf, tlspin
        self.der = tlspin.certificate(bytes(range(32)))
        self.hub = "a" * 32
        self.machine = "b" * 32
        self.credential = f"ah1_{self.machine}_" + "2" * 64
        self.key = "m1-" + "A2B3C4D5E6F7G2H3I4J5K6L7M2"
        self.receipt = {
            "project": "demo",
            "agent": "builder",
            "channel": "dev",
            "identity": "builder-dev",
            "status": "joined",
            "selection": "waiting",
        }
        record = dict(hub_id=self.hub, machine_id=self.machine, project="demo", credential=self.credential,
                      roles=["builder"], channels=None, aliases={}, default_channel=None, send_allowed=True,
                      addresses=["one.example:8770", "two.example:8770"], repo_ids=[])
        load = mock.patch.object(clientconf, "load_saved_pairing",
                                 return_value=clientconf.SavedPairing(record=record, peer_der=self.der))
        self.load = load.start()
        self.addCleanup(load.stop)
        self.conn = mock.Mock()
        self.conn.sock.getpeercert.return_value = self.der
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(self.receipt).encode())
        factory = mock.patch.object(remote, "HTTPSConnection", return_value=self.conn)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def join(self, **kwargs):
        params = dict(role="builder", key=self.key, home="disposable unused home")
        params.update(kwargs)
        return remote.remote_join(self.hub, **params)

    def assert_no_secrets(self, text):
        self.assertNotIn(self.credential, text)
        self.assertNotIn(self.key, text)

    def test_verified_join_sends_bearer_only_after_pin_check_and_omits_unset_channel(self):
        def request(method, path, *, body, headers):
            self.conn.connect.assert_called_once_with()
            self.conn.sock.getpeercert.assert_called_once_with(binary_form=True)
            self.assertEqual((method, path), ("POST", "/v1/join"))
            self.assertEqual(json.loads(body), {"role": "builder", "key": self.key})
            self.assertEqual(headers["Authorization"], "Bearer " + self.credential)
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(headers["X-Huddle-Protocol"], "1")
            self.assertEqual(headers["Connection"], "close")

        self.conn.request.side_effect = request
        result = self.join()
        self.assertEqual(result, self.receipt)
        self.assert_no_secrets(repr(result))
        self.assertEqual(self.factory.call_args.kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.factory.call_args.kwargs["context"].minimum_version, ssl.TLSVersion.TLSv1_3)
        self.assertEqual(self.conn.auto_open, 0)
        self.conn.close.assert_called_once()

    def test_explicit_channel_routes_existing_and_takeover_shapes(self):
        cases = [
            (dict(channel="ops"), {"role": "builder", "key": self.key, "channel": "ops"},
             {**self.receipt, "channel": "ops", "identity": "builder-ops", "selection": "explicit"}),
            (dict(routes=["ops", "dev"]), {"role": "builder", "key": self.key, "routes": ["ops", "dev"]},
             {**self.receipt, "channel": "ops", "identity": "builder-ops", "selection": "route"}),
            (dict(), {"role": "builder", "key": self.key},
             {**self.receipt, "selection": "default"}),
            (dict(), {"role": "builder", "key": self.key},
             {**self.receipt, "status": "already_joined", "selection": "existing"}),
            (dict(channel="dev"), {"role": "builder", "key": self.key, "channel": "dev"},
             {**self.receipt, "selection": "takeover", "previous_holder_idle_seconds": 0}),
            (dict(), {"role": "builder", "key": self.key},
             {**self.receipt, "selection": "takeover", "previous_holder_idle_seconds": 125}),
        ]
        for kwargs, expected_body, expected_reply in cases:
            self.conn.request.reset_mock()
            self.conn.getresponse.side_effect = lambda r=expected_reply: Reply(json.dumps(r).encode())
            with self.subTest(selection=expected_reply["selection"]):
                got = self.join(**kwargs)
                self.assertEqual(got, expected_reply)
                self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]), expected_body)
                self.assert_no_secrets(repr(got))

    def test_invalid_inputs_and_workspace_project_mismatch_send_nothing(self):
        bad_cases = [
            dict(role=""),
            dict(role="../builder"),
            dict(role=123),
            dict(key="m1-short"),
            dict(key="m1-" + "a" * 26),
            dict(key="m1-" + "0" * 26),
            dict(key="m1-" + "1" * 26),
            dict(key="m1-" + "8" * 26),
            dict(key="m2-" + "A" * 26),
            dict(key=None),
            dict(channel=""),
            dict(channel="DEV"),
            dict(channel="../dev"),
            dict(routes="dev"),
            dict(routes=["src/app"]),
            dict(routes=["dev", "dev"]),
            dict(routes=["BAD"]),
            dict(expected_project="other-project"),
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError) as caught:
                self.join(**kwargs)
            self.assert_no_secrets(str(caught.exception))
            self.factory.assert_not_called()

    def test_oversized_join_body_is_refused_before_connecting(self):
        # Each 40-char channel name plus quotes/comma is 43 bytes -> 13000 routes exceeds 512 KiB.
        huge_routes = [f"c{i:039d}" for i in range(13000)]
        with self.assertRaisesRegex(ValueError, "512 KiB") as caught:
            self.join(routes=huge_routes)
        self.assert_no_secrets(str(caught.exception))
        self.factory.assert_not_called()

    def test_unreachable_then_changed_certificate_sends_no_bearer_or_key(self):
        first = mock.Mock()
        first.connect.side_effect = OSError("network unavailable")
        self.conn.sock.getpeercert.return_value = b"other fixture"
        self.factory.side_effect = [first, self.conn]
        with self.assertRaisesRegex(ValueError, "certificate") as caught:
            self.join()
        self.assert_no_secrets(str(caught.exception))
        first.request.assert_not_called()
        self.conn.request.assert_not_called()
        self.assertEqual([c.args[:2] for c in self.factory.call_args_list],
                         [("one.example", 8770), ("two.example", 8770)])

    def test_no_transparent_retry_after_submission(self):
        secret_err = f"{self.credential} {self.key}"
        for method_name in ("request", "getresponse"):
            conn = mock.Mock()
            conn.sock.getpeercert.return_value = self.der
            getattr(conn, method_name).side_effect = OSError(secret_err)
            second = mock.Mock()
            self.factory.reset_mock()
            self.factory.side_effect = [conn, second]
            with self.subTest(stage=method_name), self.assertRaises(ValueError) as caught:
                self.join()
            self.assertEqual(self.factory.call_count, 1)
            second.connect.assert_not_called()
            self.assertIsNone(caught.exception.__cause__)
            self.assertIsNone(caught.exception.__context__)
            self.assert_no_secrets(str(caught.exception))

    def test_http_error_statuses_never_read_body_retry_or_leak_secrets(self):
        secret_body = f"{self.credential} {self.key}".encode()
        for code in (301, 400, 401, 403, 409, 503):
            response = Reply(secret_body, code)
            self.factory.reset_mock()
            self.conn.getresponse.side_effect = lambda r=response: r
            with self.subTest(status=code), self.assertRaisesRegex(ValueError, str(code)) as caught:
                self.join()
            self.assertEqual(caught.exception.status, code)
            response.read.assert_not_called()
            self.assertEqual(self.factory.call_count, 1)
            self.assert_no_secrets(str(caught.exception))

    def test_malformed_or_mismatched_join_reply_is_refused(self):
        bad_replies = [
            (dict(), {**self.receipt, "project": "other"}),
            (dict(), {**self.receipt, "agent": "reviewer"}),
            (dict(), {**self.receipt, "channel": "BAD"}),
            (dict(channel="ops"), {**self.receipt, "channel": "dev", "identity": "builder-dev"}),
            (dict(), {**self.receipt, "identity": "reviewer-dev"}),
            (dict(), {**self.receipt, "identity": "builder-other"}),
            (dict(), {**self.receipt, "status": "unknown"}),
            (dict(), {**self.receipt, "status": ["joined"]}),
            (dict(), {**self.receipt, "selection": "guess"}),
            (dict(), {**self.receipt, "selection": {"explicit": True}}),
            (dict(), {**self.receipt, "selection": "explicit"}),
            (dict(), {**self.receipt, "selection": "route"}),
            (dict(routes=["ops"]), {**self.receipt, "channel": "dev", "identity": "builder-dev", "selection": "route"}),
            (dict(), {**self.receipt, "selection": "takeover"}),
            (dict(), {**self.receipt, "selection": "takeover", "previous_holder_idle_seconds": -1}),
            (dict(), {**self.receipt, "selection": "takeover", "previous_holder_idle_seconds": True}),
            (dict(), {**self.receipt, "selection": "takeover", "previous_holder_idle_seconds": 1.5}),
            (dict(), {**self.receipt, "selection": "takeover", "previous_holder_idle_seconds": "5"}),
            (dict(), {**self.receipt, "status": "already_joined", "selection": "takeover",
                      "previous_holder_idle_seconds": 5}),
            (dict(), {**self.receipt, "status": "joined", "selection": "existing"}),
            (dict(channel="dev"), {**self.receipt, "status": "already_joined", "selection": "explicit"}),
            (dict(routes=["dev"]), {**self.receipt, "status": "already_joined", "selection": "route"}),
            (dict(), {**self.receipt, "status": "already_joined", "selection": "default"}),
            (dict(), {**self.receipt, "status": "already_joined", "selection": "waiting"}),
            (dict(), {**self.receipt, "previous_holder_idle_seconds": 5}),
            (dict(), {**self.receipt, "extra": self.key}),
            (dict(), {k: v for k, v in self.receipt.items() if k != "identity"}),
            (dict(), ["not", "a", "dict"]),
        ]
        for kwargs, payload in bad_replies:
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            with self.subTest(payload=payload), self.assertRaises(ValueError) as caught:
                self.join(**kwargs)
            self.assert_no_secrets(str(caught.exception))
        # Also verify oversized unframed reply, duplicate keys, bad protocol header, and all-unreachable addresses
        big = Reply(b" " * (512 * 1024 + 1))
        big.length = None
        self.conn.getresponse.side_effect = lambda: big
        with self.assertRaises(ValueError) as caught:
            self.join()
        self.assert_no_secrets(str(caught.exception))

        dup = (b'{"project":"demo","project":"demo","agent":"builder","channel":"dev",'
               b'"identity":"builder-dev","status":"joined","selection":"waiting"}')
        self.conn.getresponse.side_effect = lambda: Reply(dup)
        with self.assertRaises(ValueError) as caught:
            self.join()
        self.assert_no_secrets(str(caught.exception))

        bad_proto = Reply(json.dumps(self.receipt).encode())
        bad_proto.getheader = lambda name: {"Content-Type": "application/json", "X-Huddle-Protocol": "2"}.get(name)
        self.conn.getresponse.side_effect = lambda: bad_proto
        with self.assertRaises(ValueError) as caught:
            self.join()
        self.assert_no_secrets(str(caught.exception))

        offline = mock.Mock()
        offline.connect.side_effect = OSError(f"{self.credential} {self.key}")
        self.factory.side_effect = [offline, offline]
        with self.assertRaisesRegex(ValueError, "unreachable") as caught:
            self.join()
        self.assert_no_secrets(str(caught.exception))
        offline.request.assert_not_called()


class RemoteMailTests(TestCase):
    def setUp(self):
        from agent_huddle import clientconf, tlspin
        self.der = tlspin.certificate(bytes(range(32)))
        self.hub = "a" * 32
        self.machine = "b" * 32
        self.other_machine = "c" * 32
        self.credential = f"ah1_{self.machine}_" + "2" * 64
        self.key = "m1-" + "A2B3C4D5E6F7G2H3I4J5K6L7M2"
        self.send_receipt = {
            "message_id": "msg-01",
            "state": "queued",
            "kind": "handoff",
            "recipient": "reviewer-dev",
            "recipient_seat": "held",
            "created_at": 1000.0,
            "updated_at": 1000.0,
            "expires_at": 87400.0,
        }
        self.inbox_item = {
            "message_id": "msg-01",
            "sender": "builder-dev",
            "state": "queued",
            "kind": "request",
            "created_at": 1000.0,
            "expires_at": 87400.0,
            "from_machine": self.other_machine,
        }
        self.inbox_reply = {"messages": [self.inbox_item], "has_more": False}
        self.show_reply = {
            "project": "demo",
            "message_id": "msg-01",
            "sender": "builder-dev",
            "recipient": "reviewer-dev",
            "reply_to": None,
            "body": "hello from machine b",
            "created_at": 1000.0,
            "expires_at": 87400.0,
            "state": "queued",
            "updated_at": 1000.0,
            "kind": "request",
            "expired": False,
            "from_machine": self.other_machine,
        }
        record = dict(hub_id=self.hub, machine_id=self.machine, project="demo", credential=self.credential,
                      roles=["builder", "reviewer"], channels=None, aliases={}, default_channel=None,
                      send_allowed=True, addresses=["one.example:8770", "two.example:8770"], repo_ids=[])
        load = mock.patch.object(clientconf, "load_saved_pairing",
                                 return_value=clientconf.SavedPairing(record=record, peer_der=self.der))
        self.load = load.start()
        self.addCleanup(load.stop)
        self.conn = mock.Mock()
        self.conn.sock.getpeercert.return_value = self.der
        factory = mock.patch.object(remote, "HTTPSConnection", return_value=self.conn)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def assert_no_secrets(self, text):
        self.assertNotIn(self.credential, text)
        self.assertNotIn(self.key, text)

    def send(self, **kwargs):
        params = dict(key=self.key, sender="builder-dev", recipient="reviewer-dev",
                      message_id="msg-01", body="hello", home="disposable unused home")
        params.update(kwargs)
        return remote.remote_send(self.hub, **params)

    def inbox(self, **kwargs):
        params = dict(key=self.key, agent="reviewer-dev", home="disposable unused home")
        params.update(kwargs)
        return remote.remote_inbox(self.hub, **params)

    def show(self, **kwargs):
        params = dict(key=self.key, agent="reviewer-dev", message_id="msg-01", home="disposable unused home")
        params.update(kwargs)
        return remote.remote_show(self.hub, **params)

    def test_send_inbox_and_show_send_seat_key_header_only_after_pin_check(self):
        # 1. remote_send minimal defaults (omits unset optional fields, sends "id" wire field)
        def check_send(method, path, *, body, headers):
            self.conn.connect.assert_called_once_with()
            self.conn.sock.getpeercert.assert_called_once_with(binary_form=True)
            self.assertEqual((method, path), ("POST", "/v1/send"))
            self.assertEqual(json.loads(body), {"sender": "builder-dev", "recipient": "reviewer-dev",
                                                "id": "msg-01", "body": "hello"})
            self.assertEqual(headers["Authorization"], "Bearer " + self.credential)
            self.assertEqual(headers["X-Huddle-Seat-Key"], self.key)
            self.assertEqual(headers["X-Huddle-Protocol"], "1")
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(headers["Connection"], "close")

        self.conn.request.side_effect = check_send
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(self.send_receipt).encode())
        got_send = self.send()
        self.assertEqual(got_send, self.send_receipt)
        self.assert_no_secrets(repr(got_send))
        self.assertEqual(self.conn.auto_open, 0)
        self.assertEqual(self.factory.call_args.kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.factory.call_args.kwargs["context"].minimum_version, ssl.TLSVersion.TLSv1_3)

        # 2. remote_send with optional fields (reply_to, ttl, kind, complete)
        self.conn.connect.reset_mock()
        self.conn.sock.getpeercert.reset_mock()
        self.conn.request.side_effect = None
        note_receipt = {**self.send_receipt, "kind": "note"}
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(note_receipt).encode())
        got_opt = self.send(reply_to="req-01", ttl=3600, kind="note", complete=True)
        self.assertEqual(got_opt, note_receipt)
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]), {
            "sender": "builder-dev", "recipient": "reviewer-dev", "id": "msg-01", "body": "hello",
            "reply_to": "req-01", "ttl": 3600, "kind": "note", "complete": True,
        })

        # 3. remote_inbox default and paged, with both remote and hub-local (None) from_machine
        local_item = {**self.inbox_item, "message_id": "msg-02", "from_machine": None}
        paged = {"messages": [self.inbox_item, local_item], "has_more": True}
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(paged).encode())
        got_inbox = self.inbox()
        self.assertEqual(got_inbox, paged)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/v1/inbox"))
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]), {"agent": "reviewer-dev"})
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["X-Huddle-Seat-Key"], self.key)
        self.assert_no_secrets(repr(got_inbox))

        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(self.inbox_reply).encode())
        self.inbox(limit=50, offset=1000000)
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]),
                         {"agent": "reviewer-dev", "limit": 50, "offset": 1000000})

        # 4. remote_show with both remote machine ID and hub-local null from_machine
        for origin in (self.other_machine, None):
            reply = {**self.show_reply, "from_machine": origin}
            self.conn.getresponse.side_effect = lambda r=reply: Reply(json.dumps(r).encode())
            got_show = self.show()
            self.assertEqual(got_show, reply)
            self.assertEqual(self.conn.request.call_args.args, ("POST", "/v1/show"))
            self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]),
                             {"agent": "reviewer-dev", "id": "msg-01"})
            self.assertEqual(self.conn.request.call_args.kwargs["headers"]["X-Huddle-Seat-Key"], self.key)
            self.assert_no_secrets(repr(got_show))

    def test_invalid_mail_inputs_send_nothing(self):
        bad_sends = [
            dict(key="bad"),
            dict(sender=""),
            dict(recipient="../x"),
            dict(message_id=""),
            dict(message_id=None),
            dict(body="   "),
            dict(body="a" * 65537),
            dict(body=123),
            dict(reply_to="../bad"),
            dict(ttl=0),
            dict(ttl=-1),
            dict(ttl=86401),
            dict(ttl=True),
            dict(ttl=float("nan")),
            dict(ttl=float("inf")),
            dict(kind="bogus"),
            dict(complete="yes"),
            dict(complete=True),  # missing reply_to
            dict(expected_project="other"),
        ]
        for kwargs in bad_sends:
            with self.subTest(send=kwargs), self.assertRaises(ValueError) as caught:
                self.send(**kwargs)
            self.assert_no_secrets(str(caught.exception))
            self.factory.assert_not_called()

        bad_inboxes = [
            dict(key="m1-short"),
            dict(agent=""),
            dict(limit=0),
            dict(limit=51),
            dict(limit=True),
            dict(limit="20"),
            dict(offset=-1),
            dict(offset=1_000_001),
            dict(offset=False),
            dict(expected_project="other"),
        ]
        for kwargs in bad_inboxes:
            with self.subTest(inbox=kwargs), self.assertRaises(ValueError) as caught:
                self.inbox(**kwargs)
            self.assert_no_secrets(str(caught.exception))
            self.factory.assert_not_called()

        bad_shows = [
            dict(key="m1-" + "a" * 26),
            dict(agent=""),
            dict(message_id=""),
            dict(message_id="../x"),
            dict(expected_project="other"),
        ]
        for kwargs in bad_shows:
            with self.subTest(show=kwargs), self.assertRaises(ValueError) as caught:
                self.show(**kwargs)
            self.assert_no_secrets(str(caught.exception))
            self.factory.assert_not_called()

    def test_mail_never_sends_before_pin_and_never_auto_retries_after_submit(self):
        # Pin mismatch on second address after first fails connect -> no request sent
        for name, call in (("send", self.send), ("inbox", self.inbox), ("show", self.show)):
            first = mock.Mock()
            first.connect.side_effect = OSError("down")
            second = mock.Mock()
            second.sock.getpeercert.return_value = b"wrong der"
            self.factory.reset_mock()
            self.factory.side_effect = [first, second]
            with self.subTest(pin=name), self.assertRaisesRegex(ValueError, "certificate") as caught:
                call()
            first.request.assert_not_called()
            second.request.assert_not_called()
            self.assert_no_secrets(str(caught.exception))

        # Post-submission transport failure -> no retry to second address, no secret in error or __context__
        secret_err = f"{self.credential} {self.key}"
        for name, call in (("send", self.send), ("inbox", self.inbox), ("show", self.show)):
            first = mock.Mock()
            first.sock.getpeercert.return_value = self.der
            first.getresponse.side_effect = OSError(secret_err)
            second = mock.Mock()
            self.factory.reset_mock()
            self.factory.side_effect = [first, second]
            with self.subTest(no_retry=name), self.assertRaises(ValueError) as caught:
                call()
            self.assertEqual(self.factory.call_count, 1)
            second.connect.assert_not_called()
            self.assertIsNone(caught.exception.__cause__)
            self.assertIsNone(caught.exception.__context__)
            self.assert_no_secrets(str(caught.exception))

    def test_mail_http_errors_never_read_body_retry_or_leak_secrets(self):
        secret_body = f"{self.credential} {self.key}".encode()
        cases = [
            ("send", self.send, (301, 400, 401, 403, 409, 413, 503)),
            ("inbox", self.inbox, (301, 400, 401, 403, 503)),
            ("show", self.show, (301, 400, 401, 403, 404, 503)),
        ]
        for name, call, codes in cases:
            for code in codes:
                response = Reply(secret_body, code)
                self.factory.reset_mock()
                self.conn.getresponse.side_effect = lambda r=response: r
                with self.subTest(op=name, status=code), self.assertRaisesRegex(ValueError, str(code)) as caught:
                    call()
                response.read.assert_not_called()
                self.assertEqual(self.factory.call_count, 1)
                self.assert_no_secrets(str(caught.exception))

    def test_malformed_or_mismatched_mail_replies_are_refused(self):
        bad_send_replies = [
            {**self.send_receipt, "message_id": "other"},
            {**self.send_receipt, "recipient": "other-dev"},
            {**self.send_receipt, "state": "bogus"},
            {**self.send_receipt, "kind": "note"},  # default send expected handoff
            {**self.send_receipt, "recipient_seat": "unknown"},
            {**self.send_receipt, "created_at": True},
            {**self.send_receipt, "expires_at": 500.0},
            {**self.send_receipt, "updated_at": 500.0},
            {**self.send_receipt, "extra": self.key},
            {k: v for k, v in self.send_receipt.items() if k != "kind"},
            ["not-a-dict"],
        ]
        for payload in bad_send_replies:
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            with self.subTest(send_reply=payload), self.assertRaises(ValueError) as caught:
                self.send()
            self.assert_no_secrets(str(caught.exception))

        bad_inbox_replies = [
            {"messages": [], "has_more": 0},
            {"messages": "bad", "has_more": False},
            {"messages": [{**self.inbox_item, "from_machine": "A" * 32}], "has_more": False},
            {"messages": [{**self.inbox_item, "from_machine": "short"}], "has_more": False},
            {"messages": [{**self.inbox_item, "state": "bogus"}], "has_more": False},
            {"messages": [{**self.inbox_item, "kind": "bogus"}], "has_more": False},
            {"messages": [{**self.inbox_item, "expires_at": 500.0}], "has_more": False},
            {"messages": [{**self.inbox_item, "extra": 1}], "has_more": False},
            {"messages": [self.inbox_item, self.inbox_item], "has_more": False},  # checked below with limit=1
            {"messages": [], "has_more": False, "extra": self.credential},
        ]
        for i, payload in enumerate(bad_inbox_replies):
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            kwargs = {"limit": 1} if i == 8 else {}
            with self.subTest(inbox_reply=i), self.assertRaises(ValueError) as caught:
                self.inbox(**kwargs)
            self.assert_no_secrets(str(caught.exception))

        bad_show_replies = [
            {**self.show_reply, "project": "other"},
            {**self.show_reply, "message_id": "other"},
            {**self.show_reply, "recipient": "other-dev"},
            {**self.show_reply, "sender": "../bad"},
            {**self.show_reply, "reply_to": "../bad"},
            {**self.show_reply, "body": 123},
            {**self.show_reply, "body": f"leaked {self.key}"},
            {**self.show_reply, "body": f"leaked {self.credential}"},
            {**self.show_reply, "expired": "false"},
            {**self.show_reply, "from_machine": "Z" * 32},
            {**self.show_reply, "from_machine": 123},
            {**self.show_reply, "state": "bogus"},
            {**self.show_reply, "kind": "bogus"},
            {**self.show_reply, "expires_at": 500.0},
            {**self.show_reply, "updated_at": 500.0},
            {**self.show_reply, "extra": 1},
            {k: v for k, v in self.show_reply.items() if k != "from_machine"},
        ]
        for payload in bad_show_replies:
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            with self.subTest(show_reply=payload), self.assertRaises(ValueError) as caught:
                self.show()
            self.assert_no_secrets(str(caught.exception))


class RemoteAdapterClientTests(TestCase):
    def test_stop_during_connect_prevents_submission_and_caps_the_preconnection_workers(self):
        cancel = remote.WakeConnection()
        args = dict(key=self.key, agent="builder-dev", after=None, seconds=45, cancel=cancel)
        self.conn.connect.side_effect = cancel.stop
        with self.assertRaises(ConnectionError):
            remote.remote_wake_request(self.hub, **args)
        self.conn.request.assert_not_called()
        with mock.patch.object(remote.WakeConnection, "_connecting") as slots:
            slots.acquire.return_value = False
            with self.assertRaises(ConnectionError):
                remote.remote_wake_request(self.hub, **{**args, "cancel": remote.WakeConnection()})
            self.assertEqual(self.conn.connect.call_count, 1)

    def test_wake_retries_unavailable_hub_but_stops_on_auth_or_incompatible_protocol(self):
        args = dict(key=self.key, agent="builder-dev", after=None, seconds=45)
        for status, error in ((401, ValueError), (403, ValueError), (404, ValueError),
                              (429, ConnectionError), (503, ConnectionError)):
            with self.subTest(status=status), self.assertRaises(error):
                self.conn.getresponse.return_value = Reply(status=status)
                remote.remote_wake_request(self.hub, **args)
        self.conn.getresponse.return_value = Reply(b'{"message_id":null}')
        # A broken peer that immediately replies "no mail" must not turn listening into an HTTP spin.
        with self.assertRaises(ConnectionError):
            remote.remote_wake_request(self.hub, **args)
        self.conn.getresponse.side_effect = ConnectionResetError()
        with self.assertRaises(ConnectionError):
            remote.remote_wake_request(self.hub, **args)

    def test_optional_roster_and_capabilities_fall_back_only_for_an_older_hub(self):
        for fetch in (remote.remote_roster, remote.remote_capabilities):
            self.conn.getresponse.return_value = Reply(status=404)
            self.assertIsNone(fetch(self.hub, expected_project="demo"))
            for status in (401, 403, 503):
                self.conn.getresponse.return_value = Reply(status=status)
                with self.assertRaisesRegex(ValueError, str(status)):
                    fetch(self.hub, expected_project="demo")
            self.conn.getresponse.return_value = Reply(json.dumps({"project": "other"}).encode())
            with self.assertRaises(ValueError):
                fetch(self.hub, expected_project="demo")

    def setUp(self):
        from agent_huddle import clientconf, tlspin
        self.der = tlspin.certificate(bytes(range(32)))
        self.hub = "a" * 32
        self.machine = "b" * 32
        self.other_machine = "c" * 32
        self.credential = f"ah1_{self.machine}_" + "2" * 64
        self.key = "m1-" + "A2B3C4D5E6F7G2H3I4J5K6L7M2"
        self.wait_item = {
            "message_id": "msg-01",
            "sender": "builder-dev",
            "state": "queued",
            "kind": "request",
            "created_at": 1000.0,
            "expires_at": 87400.0,
            "from_machine": self.other_machine,
        }
        self.ack_reply = {"message_id": "msg-01", "state": "received"}
        self.withdraw_reply = {"message_id": "msg-01", "state": "withdrawn"}
        self.leave_reply = {"project": "demo", "identity": "builder-dev", "channel": "dev", "status": "left"}
        self.wait_reply = {"messages": [self.wait_item], "has_more": False, "timed_out": False}
        self.channels_reply = {
            "project": "demo",
            "role": "builder",
            "roles": ["builder", "reviewer"],
            "channels": [{"channel": "dev", "held": True}, {"channel": "ops", "held": False}],
            "default_channel": "dev",
        }
        record = dict(hub_id=self.hub, machine_id=self.machine, project="demo", credential=self.credential,
                      roles=["builder"], channels=None, aliases={}, default_channel=None, send_allowed=True,
                      addresses=["one.example:8770", "two.example:8770"], repo_ids=[])
        load = mock.patch.object(clientconf, "load_saved_pairing",
                                 return_value=clientconf.SavedPairing(record=record, peer_der=self.der))
        self.load = load.start()
        self.addCleanup(load.stop)
        self.conn = mock.Mock()
        self.conn.sock.getpeercert.return_value = self.der
        factory = mock.patch.object(remote, "HTTPSConnection", return_value=self.conn)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def assert_no_secrets(self, text):
        self.assertNotIn(self.credential, text)
        self.assertNotIn(self.key, text)

    def ack(self, **kwargs):
        params = dict(key=self.key, agent="builder-dev", message_id="msg-01", state="received",
                      home="disposable unused home")
        params.update(kwargs)
        return remote.remote_ack(self.hub, **params)

    def withdraw(self, **kwargs):
        params = dict(key=self.key, agent="builder-dev", message_id="msg-01", home="disposable unused home")
        params.update(kwargs)
        return remote.remote_withdraw(self.hub, **params)

    def leave(self, **kwargs):
        params = dict(key=self.key, agent="builder-dev", home="disposable unused home")
        params.update(kwargs)
        return remote.remote_leave(self.hub, **params)

    def wait(self, **kwargs):
        params = dict(key=self.key, agent="builder-dev", seconds=25, home="disposable unused home")
        params.update(kwargs)
        return remote.remote_wait(self.hub, **params)

    def channels(self, **kwargs):
        params = dict(role="builder", home="disposable unused home")
        params.update(kwargs)
        return remote.remote_channels(self.hub, **params)

    def test_ack_withdraw_leave_wait_and_channels_wire_shapes_and_headers(self):
        # 1. remote_ack (all 4 allowed states)
        for state in ("received", "running", "completed", "failed"):
            reply = {"message_id": "msg-01", "state": state}
            self.conn.connect.reset_mock()
            self.conn.sock.getpeercert.reset_mock()
            self.conn.getresponse.side_effect = lambda r=reply: Reply(json.dumps(r).encode())
            got = self.ack(state=state)
            self.assertEqual(got, reply)
            self.conn.connect.assert_called_once_with()
            self.conn.sock.getpeercert.assert_called_once_with(binary_form=True)
            self.assertEqual(self.conn.request.call_args.args, ("POST", "/v1/ack"))
            self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]),
                             {"agent": "builder-dev", "id": "msg-01", "state": state})
            headers = self.conn.request.call_args.kwargs["headers"]
            self.assertEqual(headers["Authorization"], "Bearer " + self.credential)
            self.assertEqual(headers["X-Huddle-Seat-Key"], self.key)
            self.assertEqual(headers["X-Huddle-Protocol"], "1")
            self.assert_no_secrets(repr(got))

        # 2. remote_withdraw
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(self.withdraw_reply).encode())
        got_wd = self.withdraw()
        self.assertEqual(got_wd, self.withdraw_reply)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/v1/withdraw"))
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]),
                         {"agent": "builder-dev", "id": "msg-01"})
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["X-Huddle-Seat-Key"], self.key)
        self.assert_no_secrets(repr(got_wd))

        # 3. remote_leave
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(self.leave_reply).encode())
        got_lv = self.leave()
        self.assertEqual(got_lv, self.leave_reply)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/v1/leave"))
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]), {"agent": "builder-dev"})
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["X-Huddle-Seat-Key"], self.key)
        self.assert_no_secrets(repr(got_lv))

        # 4. remote_wait (woken with mail + timed out, socket timeout strictly > seconds)
        local_item = {**self.wait_item, "message_id": "msg-02", "from_machine": None}
        woken = {"messages": [self.wait_item, local_item], "has_more": True, "timed_out": False}
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(woken).encode())
        got_wt = self.wait(seconds=45)
        self.assertEqual(got_wt, woken)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/v1/wait"))
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]),
                         {"agent": "builder-dev", "seconds": 45})
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["X-Huddle-Seat-Key"], self.key)
        self.assertGreater(self.factory.call_args.kwargs["timeout"], 45)
        self.assert_no_secrets(repr(got_wt))

        quiet = {"messages": [], "has_more": False, "timed_out": True}
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(quiet).encode())
        self.assertEqual(self.wait(seconds=0.5), quiet)
        self.assertGreater(self.factory.call_args.kwargs["timeout"], 0.5)

        # 5. remote_channels (bearer-only: NO X-Huddle-Seat-Key header!)
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(self.channels_reply).encode())
        got_ch = self.channels()
        self.assertEqual(got_ch, self.channels_reply)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/v1/channels"))
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]), {"role": "builder"})
        ch_headers = self.conn.request.call_args.kwargs["headers"]
        self.assertEqual(ch_headers["Authorization"], "Bearer " + self.credential)
        self.assertNotIn("X-Huddle-Seat-Key", ch_headers)
        self.assert_no_secrets(repr(got_ch))

        no_default = {**self.channels_reply, "channels": [], "default_channel": None}
        self.conn.getresponse.side_effect = lambda: Reply(json.dumps(no_default).encode())
        self.assertEqual(self.channels(), no_default)

        # 6. remote_channels with optional seat key sends X-Huddle-Seat-Key and expects `joined` (seat or None)
        for joined in ("builder-dev", None):
            with_joined = {**self.channels_reply, "joined": joined}
            self.conn.getresponse.side_effect = lambda r=with_joined: Reply(json.dumps(r).encode())
            got_owned = self.channels(key=self.key)
            self.assertEqual(got_owned, with_joined)
            self.assertEqual(self.conn.request.call_args.kwargs["headers"]["X-Huddle-Seat-Key"], self.key)
            self.assert_no_secrets(repr(got_owned))

    def test_invalid_inputs_send_nothing(self):
        cases = [
            (self.ack, dict(key="bad")),
            (self.ack, dict(agent="")),
            (self.ack, dict(message_id="../x")),
            (self.ack, dict(state="queued")),
            (self.ack, dict(state="withdrawn")),
            (self.ack, dict(state=123)),
            (self.ack, dict(expected_project="other")),
            (self.withdraw, dict(key="m1-short")),
            (self.withdraw, dict(agent="")),
            (self.withdraw, dict(message_id="")),
            (self.withdraw, dict(expected_project="other")),
            (self.leave, dict(key="m1-" + "a" * 26)),
            (self.leave, dict(agent="")),
            (self.leave, dict(expected_project="other")),
            (self.wait, dict(key="bad")),
            (self.wait, dict(agent="")),
            (self.wait, dict(seconds=0)),
            (self.wait, dict(seconds=-5)),
            (self.wait, dict(seconds=45.1)),
            (self.wait, dict(seconds=True)),
            (self.wait, dict(seconds=float("nan"))),
            (self.wait, dict(seconds=float("inf"))),
            (self.wait, dict(expected_project="other")),
            (self.channels, dict(role="")),
            (self.channels, dict(role="../x")),
            (self.channels, dict(role=123)),
            (self.channels, dict(key="bad")),
            (self.channels, dict(expected_project="other")),
        ]
        for fn, kwargs in cases:
            with self.subTest(fn=fn.__name__, kwargs=kwargs), self.assertRaises(ValueError) as caught:
                fn(**kwargs)
            self.assert_no_secrets(str(caught.exception))
            self.factory.assert_not_called()

    def test_pin_mismatch_and_no_retry_after_submit_and_http_errors(self):
        ops = [
            ("ack", self.ack, (301, 400, 401, 403, 404, 409, 503)),
            ("withdraw", self.withdraw, (301, 400, 401, 403, 404, 409, 503)),
            ("leave", self.leave, (301, 400, 401, 403, 409, 503)),
            ("wait", self.wait, (301, 400, 401, 403, 409, 429, 503)),
            ("channels", self.channels, (301, 400, 401, 403, 503)),
        ]
        secret_err = f"{self.credential} {self.key}"
        for name, fn, codes in ops:
            # Pin mismatch sends nothing
            first = mock.Mock()
            first.connect.side_effect = OSError("down")
            second = mock.Mock()
            second.sock.getpeercert.return_value = b"wrong der"
            self.factory.reset_mock()
            self.factory.side_effect = [first, second]
            with self.subTest(pin=name), self.assertRaisesRegex(ValueError, "certificate") as caught:
                fn()
            first.request.assert_not_called()
            second.request.assert_not_called()
            self.assert_no_secrets(str(caught.exception))

            # Lost response after submit -> no retry, no __cause__/__context__, no secret
            first = mock.Mock()
            first.sock.getpeercert.return_value = self.der
            first.getresponse.side_effect = OSError(secret_err)
            second = mock.Mock()
            self.factory.reset_mock()
            self.factory.side_effect = [first, second]
            with self.subTest(no_retry=name), self.assertRaises(ValueError) as caught:
                fn()
            self.assertEqual(self.factory.call_count, 1)
            second.connect.assert_not_called()
            self.assertIsNone(caught.exception.__cause__)
            self.assertIsNone(caught.exception.__context__)
            self.assert_no_secrets(str(caught.exception))

            # Non-200 HTTP errors never read body or retry
            self.factory.side_effect = None
            self.factory.return_value = self.conn
            for code in codes:
                response = Reply(secret_err.encode(), code)
                self.factory.reset_mock()
                self.conn.getresponse.side_effect = lambda r=response: r
                with self.subTest(op=name, status=code), self.assertRaisesRegex(ValueError, str(code)) as caught:
                    fn()
                response.read.assert_not_called()
                self.assertEqual(self.factory.call_count, 1)
                self.assert_no_secrets(str(caught.exception))

    def test_malformed_or_mismatched_adapter_replies_are_refused(self):
        bad_ack = [
            {"message_id": "other", "state": "received"},
            {"message_id": "msg-01", "state": "running"},
            {"message_id": "msg-01", "state": "received", "extra": self.key},
            {"message_id": "msg-01"},
            ["bad"],
        ]
        for payload in bad_ack:
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            with self.subTest(ack=payload), self.assertRaises(ValueError) as caught:
                self.ack()
            self.assert_no_secrets(str(caught.exception))

        bad_withdraw = [
            {"message_id": "other", "state": "withdrawn"},
            {"message_id": "msg-01", "state": "queued"},
            {"message_id": "msg-01", "state": "withdrawn", "extra": self.credential},
        ]
        for payload in bad_withdraw:
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            with self.subTest(withdraw=payload), self.assertRaises(ValueError) as caught:
                self.withdraw()
            self.assert_no_secrets(str(caught.exception))

        bad_leave = [
            {**self.leave_reply, "project": "other"},
            {**self.leave_reply, "identity": "reviewer-dev"},
            {**self.leave_reply, "channel": "ops"},
            {**self.leave_reply, "channel": "BAD"},
            {**self.leave_reply, "status": "joined"},
            {**self.leave_reply, "extra": self.key},
        ]
        for payload in bad_leave:
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            with self.subTest(leave=payload), self.assertRaises(ValueError) as caught:
                self.leave()
            self.assert_no_secrets(str(caught.exception))

        bad_wait = [
            {"messages": [], "has_more": False, "timed_out": False},
            {"messages": [self.wait_item] * 21, "has_more": True, "timed_out": False},
            {"messages": [{**self.wait_item, "state": "received"}], "has_more": False, "timed_out": False},
            {"messages": [{**self.wait_item, "from_machine": "Z" * 32}], "has_more": False, "timed_out": False},
            {"messages": [self.wait_item], "has_more": False, "timed_out": True},
            {"messages": [], "has_more": True, "timed_out": True},
            {"messages": [], "has_more": False, "timed_out": 1},
            {"messages": [], "has_more": False},
            {"messages": [], "has_more": False, "timed_out": True, "extra": self.key},
        ]
        for payload in bad_wait:
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            with self.subTest(wait=payload), self.assertRaises(ValueError) as caught:
                self.wait()
            self.assert_no_secrets(str(caught.exception))

        bad_channels = [
            {**self.channels_reply, "project": "other"},
            {**self.channels_reply, "role": "reviewer"},
            {**self.channels_reply, "roles": ["reviewer"]},  # missing requested role
            {**self.channels_reply, "roles": ["builder", "builder"]},  # duplicate
            {**self.channels_reply, "roles": ["builder", "../bad"]},
            {**self.channels_reply, "roles": "builder"},
            {**self.channels_reply, "channels": [{"channel": "dev", "held": "yes"}]},
            {**self.channels_reply, "channels": [{"channel": "BAD", "held": False}]},
            {**self.channels_reply, "channels": [{"channel": "dev", "held": True}, {"channel": "dev", "held": False}]},
            {**self.channels_reply, "channels": [{"channel": "dev", "held": True, "session": self.key}]},
            {**self.channels_reply, "default_channel": "BAD"},
            {**self.channels_reply, "extra": self.credential},
            {**self.channels_reply, "joined": "builder-dev"},  # unexpected when key=None
            {k: v for k, v in self.channels_reply.items() if k != "roles"},
        ]
        for payload in bad_channels:
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            with self.subTest(channels=payload), self.assertRaises(ValueError) as caught:
                self.channels()
            self.assert_no_secrets(str(caught.exception))

        bad_channels_with_key = [
            self.channels_reply,  # missing joined
            {**self.channels_reply, "joined": "reviewer-dev"},  # wrong role prefix
            {**self.channels_reply, "joined": "builder"},  # base role, not channel seat
            {**self.channels_reply, "joined": "builder-BAD"},
            {**self.channels_reply, "joined": 123},
            {**self.channels_reply, "joined": None, "extra": self.key},
        ]
        for payload in bad_channels_with_key:
            self.conn.getresponse.side_effect = lambda p=payload: Reply(json.dumps(p).encode())
            with self.subTest(channels_key=payload), self.assertRaises(ValueError) as caught:
                self.channels(key=self.key)
            self.assert_no_secrets(str(caught.exception))

    def test_seat_headers_and_attachment_fencing_header(self):
        att = "d" * 32
        self.assertEqual(remote._seat_headers(self.key), {"X-Huddle-Seat-Key": self.key})
        self.assertEqual(remote._seat_headers(self.key, att),
                         {"X-Huddle-Seat-Key": self.key, "X-Huddle-Attachment": att})
        for bad in ("short", "D" * 32, "g" * 32, 123, ""):
            with self.subTest(bad_attachment=bad), self.assertRaises(ValueError) as caught:
                remote._seat_headers(self.key, bad)
            self.assert_no_secrets(str(caught.exception))

        # Every new call forwards X-Huddle-Attachment when given, and omits it when None
        cases = [
            ("ack", lambda a: self.ack(attachment=a), self.ack_reply),
            ("withdraw", lambda a: self.withdraw(attachment=a), self.withdraw_reply),
            ("leave", lambda a: self.leave(attachment=a), self.leave_reply),
            ("wait", lambda a: self.wait(attachment=a), self.wait_reply),
            ("channels", lambda a: self.channels(key=self.key, attachment=a),
             {**self.channels_reply, "joined": "builder-dev"}),
        ]
        for name, fn, reply in cases:
            self.conn.getresponse.side_effect = lambda r=reply: Reply(json.dumps(r).encode())
            fn(None)
            self.assertNotIn("X-Huddle-Attachment", self.conn.request.call_args.kwargs["headers"])
            fn(att)
            headers = self.conn.request.call_args.kwargs["headers"]
            self.assertEqual(headers["X-Huddle-Seat-Key"], self.key)
            self.assertEqual(headers["X-Huddle-Attachment"], att)

        # channels refuses attachment without key before connecting, and invalid attachment sends nothing
        self.factory.reset_mock()
        with self.assertRaisesRegex(ValueError, "key") as caught:
            self.channels(attachment=att)
        self.assertNotIn(att, str(caught.exception))
        self.factory.assert_not_called()
        for fn in (self.ack, self.withdraw, self.leave, self.wait, lambda **kw: self.channels(key=self.key, **kw)):
            with self.assertRaises(ValueError) as caught:
                fn(attachment="BAD" * 10)
            self.assert_no_secrets(str(caught.exception))
            self.factory.assert_not_called()
