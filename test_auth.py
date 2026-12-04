"""Fleet Manager login and customer-link tests. Run: python -m unittest test_auth -v

The page is about to be reachable from the internet, so the property that matters is: no route
except /login answers a visitor who has not logged in. The route list below is read from the
live URL map, so a route added later without @require_admin fails here.
"""
import os
import tempfile
import unittest
from unittest import mock

# Set before importing app: it reads these at import time, and must not create files in the repo.
_TMP = tempfile.mkdtemp(prefix="fleet-test-")
os.environ["FLEET_ADMIN_PASSWORD"] = "correct horse battery"
os.environ["FLEET_SESSION_SECRET"] = "test-secret"
for _name in ("FLEET_COOKIE_DOMAIN", "FLEET_COOKIE_SECURE", "FLEET_PUBLIC_URL_TEMPLATE", "FLEET_GUEST_INSTALLS"):
    os.environ.pop(_name, None)

import app as fleet  # noqa: E402
import instances  # noqa: E402

PASSWORD = "correct horse battery"
DEVICE = {"name": "Living Room", "device_id": "9b3f3dcc669448c2", "token": "t", "relay_host": "r.example",
          "lan_host": "", "web_ui_url": "http://192.168.0.5:5001"}


def logged_in_client():
    client = fleet.app.test_client()
    assert client.post("/login", data={"password": PASSWORD}).status_code == 302
    return client


def page(client, template=""):
    """GET / with the network and disk parts of the page stubbed out."""
    with mock.patch.object(fleet, "reconcile", return_value=0), \
            mock.patch.object(fleet, "load_devices", return_value=[dict(DEVICE)]), \
            mock.patch.object(fleet, "relay_status", return_value={}), \
            mock.patch.object(fleet, "load_removed", return_value={}), \
            mock.patch.object(fleet, "_public_url_template", return_value=template):
        return client.get("/")


class LoginTests(unittest.TestCase):
    def setUp(self):
        fleet.app.config["TESTING"] = True
        fleet._failures.clear()
        self.client = fleet.app.test_client()

    def login(self, client=None, password=PASSWORD, **extra):
        return (client or self.client).post("/login", data={"password": password, **extra})

    def test_every_route_but_login_and_logout_redirects_a_visitor_to_login(self):
        checked = 0
        for rule in fleet.app.url_map.iter_rules():
            if rule.endpoint in ("login", "logout"):
                continue
            path = rule.rule.replace("<device_id>", "9b3f3dcc669448c2")
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                response = self.client.open(path, method=method)
                self.assertEqual(response.status_code, 302, (method, path))
                self.assertTrue(response.headers["Location"].startswith("/login"), (method, path))
                checked += 1
        self.assertGreaterEqual(checked, 7)   # index + rename/remove/restore/brightness/update/factory_reset

    def test_a_visitor_cannot_act_on_a_device(self):
        with mock.patch.object(fleet, "find_device") as find, mock.patch.object(fleet, "_ctl_send") as send, \
                mock.patch.object(fleet.instances, "stop") as stop:
            self.client.post("/device/9b3f3dcc669448c2/factory_reset")
            self.client.post("/device/9b3f3dcc669448c2/remove")
            self.client.post("/device/9b3f3dcc669448c2/brightness", data={"level": "3"})
            self.client.post("/device/9b3f3dcc669448c2/update")
        find.assert_not_called()
        send.assert_not_called()
        stop.assert_not_called()

    def test_no_static_route_exists(self):
        self.assertEqual(self.client.get("/static/app.py").status_code, 404)

    def test_a_wrong_password_is_refused(self):
        self.assertEqual(self.login(password="nope").status_code, 401)
        self.assertEqual(self.client.get("/").status_code, 302)

    def test_the_right_password_logs_in_and_unlocks_the_page(self):
        response = self.login()
        self.assertEqual((response.status_code, response.headers["Location"]), (302, "/"))
        shown = page(self.client)
        self.assertEqual(shown.status_code, 200)
        self.assertIn(b"Living Room", shown.data)

    def test_login_returns_to_the_page_that_was_asked_for(self):
        location = self.client.get("/?notice=hello").headers["Location"]
        response = self.client.post(location, data={"password": PASSWORD})
        self.assertEqual(response.headers["Location"], "/?notice=hello")

    def test_login_never_redirects_off_site(self):
        for target in ("//evil.example", "https://evil.example", "/\\evil.example", "/%2f%2fevil.example",
                       "javascript:alert(1)", "/login"):
            response = self.login(client=fleet.app.test_client(), next=target)
            self.assertEqual(response.headers["Location"], "/", target)

    def test_logout_ends_the_session(self):
        self.login()
        self.assertEqual(self.client.get("/logout").status_code, 302)
        self.assertEqual(self.client.get("/").status_code, 302)

    def test_the_cookie_is_lax_httponly_and_host_only_by_default(self):
        cookie = self.login().headers["Set-Cookie"]
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertNotIn("Secure", cookie)

    def test_a_cookie_signed_with_another_key_is_not_a_login(self):
        from itsdangerous import URLSafeTimedSerializer
        forged = URLSafeTimedSerializer("wrong-key", salt="cookie-session").dumps({"admin": True})
        client = fleet.app.test_client()
        client.set_cookie(fleet.app.config["SESSION_COOKIE_NAME"], forged, domain="localhost")
        self.assertEqual(client.get("/").status_code, 302)

    def test_repeated_wrong_passwords_are_rate_limited(self):
        client = fleet.app.test_client()
        client.environ_base["REMOTE_ADDR"] = "198.51.100.7"
        codes = [client.post("/login", data={"password": "x"}).status_code for _ in range(fleet.LOGIN_ATTEMPTS + 2)]
        self.assertEqual(codes[:fleet.LOGIN_ATTEMPTS], [401] * fleet.LOGIN_ATTEMPTS)
        self.assertEqual(codes[-1], 429)
        self.assertEqual(client.post("/login", data={"password": PASSWORD}).status_code, 429)  # even the right one

    def test_a_forwarded_address_is_believed_only_on_a_loopback_connection(self):
        spoofer = fleet.app.test_client()
        spoofer.environ_base["REMOTE_ADDR"] = "198.51.100.7"
        for index in range(fleet.LOGIN_ATTEMPTS):   # a LAN attacker rotating a fake header gets no fresh budget
            spoofer.post("/login", data={"password": "x"}, headers={"CF-Connecting-IP": f"203.0.113.{index}"})
        again = spoofer.post("/login", data={"password": "x"}, headers={"CF-Connecting-IP": "203.0.113.200"})
        self.assertEqual(again.status_code, 429)

    def test_through_the_tunnel_each_visitor_has_their_own_budget(self):
        tunnel = fleet.app.test_client()          # REMOTE_ADDR is 127.0.0.1: cloudflared on this PC
        for _ in range(fleet.LOGIN_ATTEMPTS):
            tunnel.post("/login", data={"password": "x"}, headers={"CF-Connecting-IP": "203.0.113.1"})
        blocked = tunnel.post("/login", data={"password": "x"}, headers={"CF-Connecting-IP": "203.0.113.1"})
        other = tunnel.post("/login", data={"password": "x"}, headers={"CF-Connecting-IP": "203.0.113.2"})
        self.assertEqual((blocked.status_code, other.status_code), (429, 401))

    def test_responses_are_not_cacheable_or_frameable(self):
        headers = self.client.get("/login").headers
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Frame-Options"], "DENY")



class CustomerLinkTests(unittest.TestCase):
    def test_no_template_means_no_link(self):
        self.assertEqual(fleet.public_url(DEVICE, ""), "")

    def test_placeholders(self):
        with mock.patch.object(fleet, "_instance_port", return_value=5001):
            self.assertEqual(fleet.public_url(DEVICE, "https://{device_id}.example.com/"),
                             "https://9b3f3dcc669448c2.example.com/")
            self.assertEqual(fleet.public_url(DEVICE, "https://{short_id}.example.com/"),
                             "https://9b3f3dcc.example.com/")
            self.assertEqual(fleet.public_url(DEVICE, "https://{name}.example.com/"),
                             "https://living-room.example.com/")
            self.assertEqual(fleet.public_url(DEVICE, "https://example.com:{port}/"), "https://example.com:5001/")

    def test_a_bad_template_makes_no_link_rather_than_a_dangerous_one(self):
        for template in ("javascript:alert({device_id})", "https://{nope}.example.com/", "https://{0}.x/",
                         "https://{device_id.__class__}.x/", "ftp://{device_id}.x/", "{device_id}",
                         "https://a b/{device_id}"):
            self.assertEqual(fleet.public_url(DEVICE, template), "", template)

    def test_a_devices_own_public_url_wins_over_the_template(self):
        device = dict(DEVICE, public_url="https://xfqrdy.example.com/")
        self.assertEqual(fleet.public_url(device, "https://{device_id}.example.com/"), "https://xfqrdy.example.com/")
        self.assertEqual(fleet.public_url(device, ""), "https://xfqrdy.example.com/")

    def test_a_devices_own_public_url_must_be_http(self):
        for bad in ("javascript:alert(1)", "xfqrdy.example.com", "https://a b.example/"):
            self.assertEqual(fleet.public_url(dict(DEVICE, public_url=bad), "https://{device_id}.x/"), "", bad)

    def test_a_hostile_device_name_cannot_inject_into_the_link(self):
        evil = dict(DEVICE, name='x.evil.com/"><script>')
        url = fleet.public_url(evil, "https://{name}.example.com/")
        self.assertRegex(url, r"^https://[a-z0-9-]+\.example\.com/$")

    def test_the_template_comes_from_the_environment_then_devices_json(self):
        with mock.patch.dict(os.environ, {"FLEET_PUBLIC_URL_TEMPLATE": "https://env.example/{short_id}"}):
            self.assertEqual(fleet._public_url_template(), "https://env.example/{short_id}")
        path = fleet.Path(_TMP) / "devices.json"
        path.write_text('{"public_url_template": "https://file.example/{short_id}", "devices": []}')
        with mock.patch.object(fleet, "DEVICES_PATH", path):
            self.assertEqual(fleet._public_url_template(), "https://file.example/{short_id}")

    def test_saving_devices_keeps_the_template(self):
        path = fleet.Path(_TMP) / "keep.json"
        path.write_text('{"public_url_template": "https://file.example/{short_id}", "devices": []}')
        with mock.patch.object(fleet, "DEVICES_PATH", path):
            fleet.save_devices([dict(DEVICE)])
            self.assertEqual(fleet._public_url_template(), "https://file.example/{short_id}")
            self.assertEqual(len(fleet.load_devices()), 1)

    def test_the_page_shows_a_copyable_link_for_a_logged_in_admin(self):
        html = page(logged_in_client(), template="https://{short_id}.example.com/").get_data(as_text=True)
        self.assertIn('value="https://9b3f3dcc.example.com/"', html)
        self.assertIn('data-copy="https://9b3f3dcc.example.com/"', html)
        self.assertIn("navigator.clipboard", html)

    def test_the_page_explains_how_to_set_the_template_up_when_there_is_none(self):
        html = page(logged_in_client(), template="").get_data(as_text=True)
        self.assertIn("public_url_template", html)
        self.assertNotIn('class="copybtn"', html)


if __name__ == "__main__":
    unittest.main()

    def test_no_password_configured_means_nothing_can_log_in(self):
        with mock.patch.object(fleet, "ADMIN_PASSWORD", ""):
            client = fleet.app.test_client()
            self.assertEqual(client.post("/login", data={"password": ""}).status_code, 503)
            self.assertEqual(client.post("/login", data={"password": "anything"}).status_code, 503)
            self.assertEqual(client.get("/").status_code, 302)
            self.assertIn(b"set-password", client.get("/login").data)

    def test_a_short_password_is_refused_at_startup(self):
        with mock.patch.dict(os.environ, {"FLEET_ADMIN_PASSWORD": "short"}):
            self.assertEqual(fleet._load_admin_password(), "")


class InstanceEnvironmentTests(unittest.TestCase):
    def test_every_instance_is_started_in_guest_mode_with_the_hash_not_the_password(self):
        env = instances.env_for("9b3f3dcc669448c2", 5001)
        self.assertEqual(env["LEDMATRIX_GUEST_MODE"], "1")
        self.assertEqual(env["LEDMATRIX_GUEST_INSTALLS"], "all")
        self.assertTrue(env["LEDMATRIX_ADMIN_PASSWORD_HASH"].startswith(("scrypt:", "pbkdf2:")))
        self.assertNotIn(PASSWORD, " ".join(env.values()))
        self.assertEqual(env["LEDMATRIX_WEB_PORT"], "5001")   # the per-instance settings still apply

    def test_no_fleet_manager_credential_reaches_an_instance(self):
        """Instances run third-party plugin code: nothing named FLEET_* may be passed down."""
        with mock.patch.dict(os.environ, {"FLEET_ADMIN_SECRET": "relay-admin-secret", "FLEET_HOST_IP": "10.0.0.1"}):
            env = instances.env_for("9b3f3dcc669448c2", 5001)
        self.assertFalse([k for k in env if k.upper().startswith("FLEET_")])
        self.assertNotIn("relay-admin-secret", env.values())
        self.assertNotIn(PASSWORD, env.values())          # the plaintext, which is what FLEET_ADMIN_PASSWORD held

    def test_the_instance_cookie_key_is_derived_not_the_stored_secret(self):
        env = instances.env_for("9b3f3dcc669448c2", 5001)
        self.assertNotIn("test-secret", env.values())
        self.assertEqual(env["LEDMATRIX_SESSION_SECRET"], fleet._derive("shared"))

    def test_changing_the_password_changes_the_signing_key(self):
        before = fleet._derive("fleet")
        with mock.patch.object(fleet, "ADMIN_PASSWORD", "another password entirely"):
            self.assertNotEqual(fleet._derive("fleet"), before)

