"""Duo sign-in (accounts.duo), against a fake Duo that checks what we send and signs what it
answers the way Duo does."""
import time
from unittest import mock
from urllib.parse import parse_qs, urlparse

import httpx
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts import duo, twofactor
from accounts.models import User

HOST = "api-1a2b3c4d.duosecurity.com"
CLIENT = "DIXXXXXXXXXXXXXXXXXX"
SECRET = "s" * 40
PASSWORD = "right-pass-123"


class FakeDuo:
    def __init__(self, status="allow", username=None, up=True):
        self.status, self.username, self.up, self.requests = status, username, up, []
        self.nonce = None

    def post(self, url, data=None, timeout=None):
        self.requests.append((url, data))
        if not self.up:
            raise httpx.ConnectError("down")
        claims = duo.jwt_decode(data["client_assertion"], SECRET)  # signed with our secret
        assert claims["aud"] == url and claims["iss"] == CLIENT
        if url.endswith("/health_check"):
            return httpx.Response(200, json={"stat": "OK"})
        now = int(time.time())
        token = duo.jwt_encode({"aud": CLIENT, "iss": f"https://{HOST}/oauth/v1/token", "exp": now + 300, "iat": now,
                                "nonce": self.nonce, "preferred_username": self.username or "boss",
                                "auth_result": {"status": self.status}}, SECRET)
        return httpx.Response(200, json={"id_token": token, "access_token": "x"})


@override_settings(TWO_FACTOR_REQUIRED="admins", DUO_API_HOST=HOST, DUO_CLIENT_ID=CLIENT, DUO_CLIENT_SECRET=SECRET)
class DuoTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("boss", password=PASSWORD, role=User.Role.ADMIN)

    def to_duo(self, fake):
        self.client.post(reverse("login"), {"username": "boss", "password": PASSWORD})
        page = self.client.get(reverse("login_code"))
        self.assertContains(page, 'http-equiv="refresh"')  # straight on to Duo
        with mock.patch("accounts.duo.httpx.post", fake.post):
            response = self.client.get(reverse("login_duo_start"))
        location = urlparse(response["Location"])
        self.assertEqual((location.scheme, location.netloc, location.path), ("https", HOST, "/oauth/v1/authorize"))
        request = duo.jwt_decode(parse_qs(location.query)["request"][0], SECRET)
        self.assertEqual(request["duo_uname"], "boss")
        self.assertEqual(request["redirect_uri"], "http://testserver/login/duo/")
        fake.nonce = request["nonce"]
        return request["state"]

    def back(self, fake, state, code="duo-code-1"):
        with mock.patch("accounts.duo.httpx.post", fake.post):
            return self.client.get(reverse("login_duo"), {"state": state, "duo_code": code})

    def test_allowed_by_duo_signs_in(self):
        fake = FakeDuo()
        response = self.back(fake, self.to_duo(fake))
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("settings")).status_code, 200)
        url, data = fake.requests[-1]
        self.assertEqual((url, data["code"], data["grant_type"]), (f"https://{HOST}/oauth/v1/token", "duo-code-1",
                                                                   "authorization_code"))

    def test_denied_or_someone_else_or_wrong_state_is_refused(self):
        for fake, why in ((FakeDuo(status="deny"), "deny"), (FakeDuo(username="mallory"), "another person")):
            with self.subTest(why=why):
                self.client = Client()
                response = self.back(fake, self.to_duo(fake))
                self.assertRedirects(response, reverse("login_code"), fetch_redirect_response=False)
                self.assertContains(self.client.get(reverse("login_code")), why)
                self.assertRedirects(self.client.get(reverse("settings")), "/login/?next=/settings/",
                                     fetch_redirect_response=False)
        self.client = Client()
        fake = FakeDuo()
        self.to_duo(fake)
        self.assertRedirects(self.back(fake, "forged-state"), reverse("login"), fetch_redirect_response=False)

    def test_tampered_result_is_refused(self):
        token = duo.jwt_encode({"a": 1}, SECRET)
        head, body, sig = token.split(".")
        with self.assertRaises(duo.DuoError):
            duo.jwt_decode(f"{head}.{body}x.{sig}", SECRET)
        with self.assertRaises(duo.DuoError):
            duo.jwt_decode(duo.jwt_encode({"a": 1}, "another secret"), SECRET)

    def test_duo_down_then_a_recovery_code_still_works(self):
        codes = twofactor.new_recovery_codes(self.admin)
        self.client.post(reverse("login"), {"username": "boss", "password": PASSWORD})
        with mock.patch("accounts.duo.httpx.post", FakeDuo(up=False).post), self.assertLogs("accounts.views", "WARNING"):
            response = self.client.get(reverse("login_duo_start"))
        self.assertRedirects(response, reverse("login_code"), fetch_redirect_response=False)
        page = self.client.get(reverse("login_code"))
        self.assertContains(page, "Duo can")
        self.assertNotContains(page, 'http-equiv="refresh"')  # no loop back to Duo
        response = self.client.post(reverse("login_code"), {"code": codes[0]})
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_a_session_without_duo_is_signed_out(self):
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get("/settings/"), "/login/?next=/settings/", fetch_redirect_response=False)

    def test_not_required_no_duo_step(self):
        tech = User.objects.create_user("tech1", password=PASSWORD, role=User.Role.TECH)
        response = self.client.post(reverse("login"), {"username": "tech1", "password": PASSWORD})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/settings/").status_code, 200)
        self.assertFalse(twofactor.needs_step(tech))

    @override_settings(DUO_USERNAME="email")
    def test_duo_by_email(self):
        self.admin.email = "Boss@Example.com"
        self.assertEqual(duo.username(self.admin), "boss@example.com")

    def test_not_configured_with_a_bad_host(self):
        with override_settings(DUO_API_HOST="evil.example.com"):
            self.assertFalse(duo.configured())
        self.assertTrue(duo.configured())
