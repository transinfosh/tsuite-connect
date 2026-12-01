"""Exercise the production React/JSON boundary with isolated SQLite and a mocked broker."""

import concurrent.futures
import http.client
import hashlib
import pathlib
import importlib.util
import io
import json
import subprocess
import sys
import threading
from wsgiref.simple_server import make_server
import unittest
import urllib.parse
from dataclasses import replace
from unittest import mock

import test_support_console as support_tests

CONSOLE, ROOT = support_tests.CONSOLE, support_tests.ROOT

SPEC = importlib.util.spec_from_file_location("tsuite_connect_web", ROOT / "console/tsuite_connect_web.py")
WEB = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = WEB
SPEC.loader.exec_module(WEB)


class WebConsoleTest(unittest.TestCase):
    setUp = support_tests.SupportConsoleTest.setUp
    tearDown = support_tests.SupportConsoleTest.tearDown
    local_settings = support_tests.SupportConsoleTest.local_settings

    def app(self, local=False):
        return WEB.WebApplication(
            CONSOLE.Application(self.local_settings() if local else self.settings), CONSOLE
        )

    def call(self, app, path, method="GET", data=None, cookie="", origin=None):
        path, _, query = path.partition("?")
        body = urllib.parse.urlencode(data or {}).encode()
        environ = {
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": method,
            "CONTENT_LENGTH": str(len(body)),
            "wsgi.input": io.BytesIO(body),
            "HTTP_COOKIE": cookie,
            "HTTP_ACCEPT": "application/json",
        }
        if origin:
            environ["HTTP_ORIGIN"] = origin
        captured = {}
        result = b"".join(
            app(environ, lambda status, headers: captured.update(status=status, headers=headers))
        )
        return captured, json.loads(result) if result and dict(captured["headers"])[
            "Content-Type"
        ].startswith("application/json") else result

    def signed_in(self, app, admin=True):
        sid, csrf = app.store.new_session("alice", "Alice", admin)
        return "tsuite_connect_session=" + sid, csrf

    def test_ctl_downloads_only_manifest_entries_and_provides_digest(self):
        directory = pathlib.Path(self.temporary.name) / "dist"
        directory.mkdir()
        filename = "tsuite-ctl-linux-amd64"
        body = b"fixture release"
        digest = hashlib.sha256(body).hexdigest()
        (directory / filename).write_bytes(body)
        (directory / "unexpected.exe").write_bytes(body)
        (directory / "SHA256SUMS").write_text(f"{digest}  {filename}\n{digest}  unexpected.exe\n")
        app = WEB.WebApplication(CONSOLE.Application(replace(self.settings, ctl_artifacts=directory)), CONSOLE)
        _, data = self.call(app, "/api/bootstrap")
        self.assertEqual(data["ctl_artifacts"], {filename: digest})
        response, checksum = self.call(app, "/operator-ctl/SHA256SUMS")
        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(checksum, f"{digest}  {filename}\n".encode())
        for path in ("/operator-ctl/unexpected.exe", "/operator-ctl/../state"):
            response, _ = self.call(app, path)
            self.assertTrue(response["status"].startswith("404"))

    def test_bootstrap_explains_github_requirements_without_exposing_secrets(self):
        response, value = self.call(self.app(), "/api/bootstrap")
        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(value["allowed_org"], "transinfosh")
        self.assertEqual(value["allowed_team"], "support")
        self.assertIsNone(value["user"])
        self.assertNotIn("client_secret", json.dumps(value))
        self.assertEqual(value["session_ttl_seconds"], 7 * 86400)

    def test_console_serves_spa_on_direct_navigation_and_no_store(self):
        app = self.app()
        for path in ("/", "/users", "/session/012345abcdef", "/invite?token=test"):
            response, body = self.call(app, path)
            self.assertIn(b'<div id="app"></div>', body)
            self.assertIn(("Cache-Control", "no-store"), response["headers"])
            self.assertIn("script-src 'self'", dict(response["headers"])["Content-Security-Policy"])
        response, _ = self.call(app, "/")
        self.assertTrue(response["status"].startswith("401"))

    def test_style_nonce_is_unique_and_bound_to_each_html_response(self):
        import re

        app = self.app()
        nonces = []
        for _ in range(2):
            response, body = self.call(app, "/")
            nonce = re.search(rb'<meta name="csp-nonce" content="([A-Za-z0-9_-]+)">', body)[1].decode()
            policy = dict(response["headers"])["Content-Security-Policy"]
            self.assertIn(f"style-src 'self' 'nonce-{nonce}'", policy)
            self.assertNotIn("unsafe-inline", policy)
            nonces.append(nonce)
        self.assertNotEqual(*nonces)

    def test_assets_cannot_read_arbitrary_files(self):
        response, _ = self.call(self.app(), "/assets/../../tsuite_connect_console.py")
        self.assertTrue(response["status"].startswith("404"))

    def test_private_api_has_json_auth_failure(self):
        response, value = self.call(self.app(), "/api/sessions")
        self.assertTrue(response["status"].startswith("401"))
        self.assertEqual(value["error"]["code"], "login_required")

    def test_malformed_public_claim_returns_json_without_calling_broker(self):
        with mock.patch.object(CONSOLE, "manager") as manager:
            response, value = self.call(self.app(), "/operator-claim", "POST", {"invalid": "json"})
        manager.assert_not_called()
        self.assertTrue(response["status"].startswith("400"))
        self.assertEqual(value["error"]["code"], "claim_invalid_request")
        self.assertRegex(value["error"]["request_id"], "^[0-9a-f]{12}$")

    def test_public_claim_classifies_broker_errors_and_keeps_diagnostic(self):
        app = self.app()
        raw = json.dumps({"id": "012345abcdef", "token": "A" * 43, "public_key": "ssh-ed25519 AAAA"}).encode()
        for expected, code in ((400, "claim_invalid_request"), (401, "claim_invalid_token"),
                (409, "claim_already_consumed"), (410, "claim_expired"), (410, "session_ended"),
                (502, "broker_failed"), (504, "operation_timeout")):
            with self.subTest(code=code), mock.patch.object(CONSOLE.subprocess, "run") as child:
                if expected == 504:
                    child.side_effect = subprocess.TimeoutExpired([], 30)
                else:
                    child.return_value = subprocess.CompletedProcess([], 1, "", "TSUITE_ACTION_ERROR " + code + "\nsecret stderr")
                headers = {}
                environ = {"PATH_INFO": "/operator-claim", "REQUEST_METHOD": "POST",
                    "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw)}
                body = b"".join(app(environ, lambda status, _: headers.update(status=status)))
                self.assertTrue(headers["status"].startswith(str(expected)))
                error = json.loads(body)["error"]
                self.assertEqual(error["code"], code)
                self.assertRegex(error["request_id"], "^[0-9a-f]{12}$")
                self.assertNotIn(b"secret stderr", body)

    def test_slow_public_claim_allows_parallel_authenticated_status(self):
        app = self.app()
        cookie, _ = self.signed_in(app)
        started, release = threading.Event(), threading.Event()

        def manager(action, *args, **kwargs):
            if action == "claim":
                started.set()
                if not release.wait(5):
                    raise RuntimeError("test did not release claim")
                return json.dumps({"id": "012345abcdef"})
            return "[]"

        def exchange(server, method, path, body=None):
            client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                client.request(method, path, body=body, headers={"Cookie": cookie})
                response = client.getresponse()
                return response.status, response.read()
            finally:
                client.close()

        with mock.patch.object(CONSOLE, "manager", manager), make_server(
            "127.0.0.1", 0, app, server_class=CONSOLE.BoundedServer, handler_class=CONSOLE.QuietHandler,
        ) as server, concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                raw = json.dumps({"id": "012345abcdef", "token": "A" * 43, "public_key": "ssh-ed25519 AAAA"})
                claim = workers.submit(exchange, server, "POST", "/operator-claim", raw)
                self.assertTrue(started.wait(2))
                self.assertEqual(exchange(server, "GET", "/api/sessions")[0], 200)
                self.assertFalse(claim.done())
                release.set()
                self.assertEqual(claim.result(timeout=3)[0], 200)
            finally:
                release.set()
                server.shutdown()
                thread.join()

    def test_oauth_and_totp_are_single_use_under_concurrent_completion(self):
        app = self.app(local=True)
        state, verifier = app.store.new_oauth_state()
        user = app.store.local_users()[0]["username"]
        login = app.store.local_user(user)
        challenge = app.store.new_local_login_challenge(user)

        def complete_totp(_):
            try:
                return app.store.complete_local_login(challenge, login)
            except CONSOLE.ConsoleError as error:
                self.assertEqual(error.code, "challenge_expired")
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as workers:
            states = list(workers.map(lambda _: app.store.consume_oauth_state(state), range(4)))
            sessions = list(workers.map(complete_totp, range(4)))
        self.assertEqual([item for item in states if item], [verifier])
        self.assertEqual(sum(item is not None for item in sessions), 1)

    def test_force_close_uses_trusted_identity_and_requires_reason(self):
        app = self.app()
        cookie, csrf = self.signed_in(app, admin=False)
        path = "/api/session/012345abcdef/close"
        with mock.patch.object(CONSOLE, "manager", return_value="") as manager:
            response, _ = self.call(app, path, "POST", {"csrf": csrf, "force": "true", "reason": " "}, cookie)
            self.assertTrue(response["status"].startswith("400"))
            manager.assert_not_called()
            response, _ = self.call(app, path, "POST", {
                "csrf": csrf, "force": "true", "reason": "Customer is offline", "is_admin": "true", "login": "other",
            }, cookie)
        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(manager.call_args.args, ("force-close-web", "012345abcdef"))
        actor = json.loads(manager.call_args.kwargs["input_text"])
        self.assertEqual((actor["login"], actor["is_admin"], actor["provider"]), ("alice", False, "github"))
        self.assertEqual(actor["request_id"], manager.call_args.kwargs["request_id"])

    def test_reissue_rejects_other_operator_and_only_returns_new_grant_on_post(self):
        app = self.app()
        cookie, csrf = self.signed_in(app, admin=False)
        path = "/api/session/012345abcdef"
        info = {"id": "012345abcdef", "customer": "customer-one", "status": "enrolled",
            "portable_operator": True, "created_by": "other", "expires_at": int(CONSOLE.time.time()) + 900}
        with mock.patch.object(CONSOLE, "manager", return_value=json.dumps(info)) as manager:
            reply, _ = self.call(app, path + "/reissue-grant", "POST",
                {"csrf": csrf, "expected_generation": 1}, cookie)
        self.assertTrue(reply["status"].startswith("403"))
        manager.assert_called_once_with("show", "012345abcdef")
        info["created_by"] = "alice"
        with mock.patch.object(CONSOLE, "manager", side_effect=[json.dumps(info), json.dumps({
            "available": True, "generation": 1, "status": "claimed", "claim_hash": "never-return-this",
        })]):
            _, detail = self.call(app, path, cookie=cookie)
        self.assertTrue(detail["can_reissue"])
        self.assertNotIn("never-return-this", json.dumps(detail))
        with mock.patch.object(CONSOLE, "manager", side_effect=[json.dumps(info), json.dumps(info | {
            "operator_claim_token": "a" * 43, "platform": "linux", "purpose": "", "grant_generation": 2,
        })]):
            reply, issued = self.call(app, path + "/reissue-grant", "POST",
                {"csrf": csrf, "expected_generation": 1}, cookie)
        self.assertTrue(reply["status"].startswith("200"))
        self.assertEqual(issued["grant_generation"], 2)
        self.assertEqual(issued["customer_command"], "")
        self.assertIn("a" * 43, issued["operator_command"])

    def test_active_sessions_are_structured_without_html(self):
        app = self.app()
        cookie, _ = self.signed_in(app)
        with mock.patch.object(
            CONSOLE,
            "manager",
            return_value=json.dumps([
                {"id": "012345abcdef", "customer": "<customer>", "status": "enrolled", "remote_port": "22000"},
                {"id": "fedcba543210", "customer": "old", "status": "closed", "remote_port": "22001"},
            ]),
        ):
            _, value = self.call(app, "/api/sessions", cookie=cookie)
        self.assertEqual(
            value["sessions"],
            [{"id": "012345abcdef", "customer": "<customer>", "status": "enrolled", "remote_port": "22000"}],
        )

    def test_create_and_close_require_csrf_and_keep_broker_attribution(self):
        app = self.app()
        cookie, csrf = self.signed_in(app)
        with mock.patch.object(CONSOLE, "manager", return_value="") as manager:
            response, _ = self.call(app, "/api/session/012345abcdef/close", "POST", {}, cookie)
            self.assertTrue(response["status"].startswith("403"))
            manager.assert_not_called()
            response, value = self.call(
                app, "/api/session/012345abcdef/close", "POST", {"csrf": csrf}, cookie
            )
        self.assertTrue(value["ok"])
        manager.assert_called_once_with("close", "012345abcdef", "--closed-by", "alice")

    def test_close_json_explains_failure_and_never_includes_raw_stderr(self):
        app = self.app()
        cookie, csrf = self.signed_in(app)
        with mock.patch.object(
            CONSOLE.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                [], 1, "", "客户侧清理未确认 secret-token-must-not-leak"
            ),
        ):
            response, value = self.call(
                app, "/api/session/012345abcdef/close", "POST", {"csrf": csrf}, cookie
            )
        self.assertTrue(response["status"].startswith("409"))
        self.assertEqual(value["error"]["code"], "cleanup_unconfirmed")
        self.assertIn("客户侧清理未确认", value["error"]["message"])
        self.assertNotIn("secret-token", json.dumps(value))
        self.assertRegex(value["error"]["request_id"], "^[0-9a-f]{12}$")

    def test_unknown_broker_error_is_safe_and_has_exit_code(self):
        app = self.app()
        cookie, csrf = self.signed_in(app)
        with mock.patch.object(
            CONSOLE.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 42, "", "Authorization: secret-token"),
        ):
            response, value = self.call(
                app, "/api/session/012345abcdef/close", "POST", {"csrf": csrf}, cookie
            )
        self.assertTrue(response["status"].startswith("502"))
        self.assertIn("42", value["error"]["message"])
        self.assertNotIn("secret-token", json.dumps(value))

    def test_create_returns_both_commands_and_ai_instructions_once(self):
        app = self.app()
        cookie, csrf = self.signed_in(app)
        created = {
            "id": "012345abcdef",
            "platform": "linux",
            "token": "legacy-token",
            "operator_claim_token": "grant-token",
            "customer_command": "customer-command",
        }
        with mock.patch.object(CONSOLE, "manager", return_value=json.dumps(created)) as manager:
            _, value = self.call(
                app, "/api/session", "POST", {"customer": "customer-one", "purpose": "", "csrf": csrf}, cookie
            )
        manager.assert_called_once_with(
            "create", "customer-one", "--created-by", "alice", "--purpose", "", "--platform", "linux"
        )
        self.assertIn("grant-token", value["operator_command"])
        self.assertIn("hostname", value["ai_instructions"])
        self.assertEqual(value["customer_command"], "customer-command")
        self.assertNotIn("legacy-token", json.dumps(value))

    def test_operator_platform_switch_never_changes_customer_platform(self):
        app = self.app()
        cookie, csrf = self.signed_in(app)
        data = {
            "csrf": csrf,
            "platform": "linux",
            "current_platform": "linux",
            "operator_platform": "windows",
            "customer_command": "customer-command",
            "grant": json.dumps({"id": "012345abcdef", "token": "grant", "url": "https://untrusted.invalid"}),
        }
        with mock.patch.object(
            CONSOLE, "manager", return_value='{"id":"012345abcdef","platform":"linux","status":"enrolled"}'
        ) as manager:
            _, value = self.call(app, "/api/session/012345abcdef/platform", "POST", data, cookie)
        manager.assert_called_once_with("show", "012345abcdef")
        self.assertIn("PowerShell", value["ai_instructions"])
        self.assertEqual(value["platform"], "linux")
        self.assertTrue(value["customer_locked"])
        self.assertNotIn("untrusted.invalid", json.dumps(value))

    def test_non_admin_cannot_list_or_invite_users(self):
        app = self.app()
        cookie, csrf = self.signed_in(app, False)
        for path, method in (("/api/users", "GET"), ("/api/users/invite", "POST")):
            response, _ = self.call(app, path, method, {"csrf": csrf}, cookie)
            self.assertTrue(response["status"].startswith("403"))

    def test_local_password_and_totp_share_extended_cookie_and_logout_revokes_it(self):
        app = self.app(True)
        _, value = self.call(
            app,
            "/login/local",
            "POST",
            {"username": "support-admin", "password": "correct horse battery staple"},
        )
        self.assertEqual(value["step"], "totp")
        with app.store.connection() as connection:
            challenge_id = connection.execute("SELECT id FROM local_login_challenge").fetchone()[0]
        with mock.patch.object(CONSOLE, "verify_totp", return_value=True):
            response, value = self.call(
                app, "/login/local/totp", "POST", {"totp": "123456"}, "tsuite_connect_local=" + challenge_id
            )
        cookies = [v for k, v in response["headers"] if k == "Set-Cookie"]
        cookie = next(c for c in cookies if c.startswith("tsuite_connect_session="))
        self.assertIn("Max-Age=604800", cookie)
        for flag in ("Secure", "HttpOnly", "SameSite=Lax"):
            self.assertIn(flag, cookie)
        cookie = cookie.split(";", 1)[0]
        _, value = self.call(app, "/api/bootstrap", cookie=cookie)
        _, value = self.call(app, "/api/logout", "POST", {"csrf": value["user"]["csrf"]}, cookie)
        _, value = self.call(app, "/api/bootstrap", cookie=cookie)
        self.assertIsNone(value["user"])

    def test_cross_origin_post_is_rejected_before_credential_verification(self):
        app = self.app(True)
        with mock.patch.object(CONSOLE, "verify_password") as verify:
            response, _ = self.call(app, "/login/local", "POST", {}, origin="https://untrusted.invalid")
        self.assertTrue(response["status"].startswith("403"))
        verify.assert_not_called()

    def test_configurable_login_lifetime_is_bounded(self):
        for ttl in (True, "604800", -1, 30 * 86400 + 1):
            with self.assertRaises(CONSOLE.ConsoleError):
                replace(self.settings, session_ttl_seconds=ttl).validate()
        replace(self.settings, session_ttl_seconds=8 * 3600).validate()
        replace(self.settings, session_ttl_seconds=30 * 86400).validate()

    def test_detail_filters_credentials_and_user_lists_filter_passwords(self):
        app = self.app(True)
        cookie, _ = self.signed_in(app)
        with mock.patch.object(
            CONSOLE,
            "manager",
            return_value='{"id":"012345abcdef","status":"enrolled","private_key":"secret-private-key"}',
        ):
            _, value = self.call(app, "/api/session/012345abcdef", cookie=cookie)
        self.assertNotIn("private_key", json.dumps(value))
        _, value = self.call(app, "/api/users", cookie=cookie)
        self.assertNotIn("password_hash", json.dumps(value))
        self.assertNotIn("totp_secret", json.dumps(value))
