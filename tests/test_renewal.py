# -*- coding: utf-8 -*-
"""离线单元测试：不访问真实账号，验证续期决策、请求参数、CSRF 重试与失败处理。"""

import datetime as dt
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import digitalplat_renew as dr  # noqa: E402


def make_domain(name="feike.dpdns.org", available=False, opens_at="2027-01-06", expiry="20270506"):
    return {
        "domain": name,
        "status": "ok",
        "lifecycle_type": "permanent",
        "expiry_date": expiry,
        "free_renewal": {"available": available, "opens_at": opens_at},
        "slot_type": "free",
    }


class FakeResponse:
    def __init__(self, status_code, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload or {}, ensure_ascii=False)

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeSession:
    def __init__(self, post_responses):
        self.post_responses = list(post_responses)
        self.calls = []
        self.cookies = mock.MagicMock()
        self.cookies.jar = []

    def request(self, method, url, json=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "json": json, "headers": headers or {}})
        if method == "POST":
            if not self.post_responses:
                raise AssertionError("unexpected extra POST")
            return self.post_responses.pop(0)
        raise AssertionError(f"unexpected {method} {url}")

    def get(self, url, headers=None, timeout=None):
        self.calls.append({"method": "GET", "url": url, "headers": headers or {}})
        return FakeResponse(200, {"ok": True, "csrf_token": "fresh-csrf-token"})


class FakeClient:
    def __init__(self, domains, post_handler=None, detail_handler=None):
        self.domains = domains
        self.post_handler = post_handler
        self.detail_handler = detail_handler
        self.calls = []

    def list_domains(self):
        return list(self.domains)

    def request(self, method, path, json=None, json_body=None, idempotency_key=None, timeout=30, allow_csrf_retry=True):
        body = json if json is not None else json_body
        self.calls.append({
            "method": method,
            "path": path,
            "json": body,
            "idempotency_key": idempotency_key,
        })
        if method == "POST" and path.endswith("/renew"):
            if self.post_handler:
                return self.post_handler(path, body, idempotency_key)
            name = path.split("/api/domains/")[1].split("/renew")[0]
            return {"ok": True, "domain": {**make_domain(name, False), "expiry_date": "20280506"}}
        if method == "GET" and path.startswith("/api/domains/"):
            if self.detail_handler:
                return self.detail_handler(path)
            return {"ok": True, "domain": make_domain(expiry="20280506")}
        raise AssertionError(f"unexpected request {method} {path}")

    def get_domain(self, domain):
        data = self.request("GET", f"/api/domains/{domain}")
        return data["domain"]


class RenewerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.log_dir = Path(self.tmp.name) / "logs"
        self.data_dir.mkdir(parents=True)
        self.log_dir.mkdir(parents=True)
        self.cfg = dr.AppConfig(
            email="test@example.com",
            password="pw",
            base_url="https://dashboard.digitalplat.org",
            data_dir=self.data_dir,
            log_dir=self.log_dir,
        )
        self.logger = dr.setup_logger(self.log_dir, verbose=False)

    def tearDown(self):
        for h in list(self.logger.handlers):
            try:
                h.close()
            except Exception:
                pass
        self.logger.handlers.clear()
        self.tmp.cleanup()

    def _renewer(self, client, dry_run=False):
        return dr.Renewer(client, self.cfg, self.logger, dry_run=dry_run, sleep_fn=lambda s: None)

    def test_skips_when_free_renewal_not_available(self):
        client = FakeClient([make_domain(available=False, opens_at="2027-01-06")])
        summary = self._renewer(client).run()
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["renewed"], 0)
        self.assertEqual([c["method"] for c in client.calls], [])
        self.assertEqual(summary["domains"][0]["free_opens_at"], "2027-01-06")

    def test_renews_free_domain_with_expected_payload_and_verifies_expiry(self):
        old = make_domain(available=True, expiry="20270506")
        updated = make_domain(available=False, opens_at="2027-01-06", expiry="20280506")
        client = FakeClient(
            [old],
            post_handler=lambda path, body, idem: {"ok": True, "domain": updated},
            detail_handler=lambda path: {"ok": True, "domain": updated},
        )
        summary = self._renewer(client).run()
        self.assertEqual(summary["renewed"], 1)
        self.assertEqual(summary["failed"], 0)
        entry = summary["domains"][0]
        self.assertEqual(entry["action"], "renewed")
        self.assertEqual(entry["old_expiry"], "2027-05-06")
        self.assertEqual(entry["new_expiry"], "2028-05-06")

        post_calls = [c for c in client.calls if c["method"] == "POST"]
        self.assertEqual(len(post_calls), 1)
        call = post_calls[0]
        self.assertEqual(call["path"], "/api/domains/feike.dpdns.org/renew")
        self.assertEqual(call["json"], {"renewal_type": "free", "years": 1})
        self.assertTrue(call["idempotency_key"])
        self.assertEqual(len(call["idempotency_key"]), 36)

        state = dr.read_json(self.cfg.state_path, {})
        self.assertEqual(state["domains"]["feike.dpdns.org"]["last_result"], "renewed")

    def test_api_error_on_one_domain_does_not_stop_others(self):
        d1 = make_domain("a.dpdns.org", available=True, expiry="20270506")
        d2 = make_domain("b.dpdns.org", available=True, expiry="20270507")

        def post_handler(path, body, idem):
            if "a.dpdns.org" in path:
                raise dr.ApiError(409, "Free renewal is not available", code="renewal_unavailable")
            return {"ok": True, "domain": make_domain("b.dpdns.org", False, expiry="20280507")}

        client = FakeClient(
            [d1, d2],
            post_handler=post_handler,
            detail_handler=lambda path: {"ok": True, "domain": make_domain("b.dpdns.org", False, expiry="20280507")},
        )
        summary = self._renewer(client).run()
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["renewed"], 1)
        self.assertEqual(summary["domains"][0]["action"], "failed")
        self.assertIn("409", summary["domains"][0]["error"])
        self.assertEqual(summary["domains"][1]["action"], "renewed")

    def test_unchanged_expiry_is_reported_as_failure(self):
        d = make_domain(available=True, expiry="20270506")
        same = make_domain(available=False, expiry="20270506")
        client = FakeClient(
            [d],
            post_handler=lambda path, body, idem: {"ok": True, "domain": same},
            detail_handler=lambda path: {"ok": True, "domain": same},
        )
        summary = self._renewer(client).run()
        self.assertEqual(summary["renewed"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertIn("到期日未变化", summary["domains"][0]["error"])

    def test_dry_run_never_posts_renew(self):
        d = make_domain(available=True, expiry="20270506")
        client = FakeClient([d])
        summary = self._renewer(client, dry_run=True).run()
        self.assertEqual(summary["would_renew"], 1)
        self.assertEqual(summary["renewed"], 0)
        self.assertEqual([c for c in client.calls if c["method"] == "POST"], [])

    def test_only_domains_filter(self):
        d1 = make_domain("a.dpdns.org", available=True)
        d2 = make_domain("b.dpdns.org", available=True)
        client = FakeClient([d1, d2])
        renewer = dr.Renewer(client, self.cfg, self.logger, only_domains=["b.dpdns.org"], sleep_fn=lambda s: None)
        summary = renewer.run()
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["domains"][0]["domain"], "b.dpdns.org")


class ClientTests(unittest.TestCase):
    def test_csrf_failure_refreshes_token_and_retries_once(self):
        client = dr.DigitalPlatClient("https://dashboard.digitalplat.org", None, logging.getLogger("test"))
        fake = FakeSession([
            FakeResponse(409, {"ok": False, "code": "csrf_failed", "error": "CSRF token is invalid"}),
            FakeResponse(200, {"ok": True, "domain": {"domain": "feike.dpdns.org"}}),
        ])
        client.session = fake
        client.csrf_token = "stale-csrf-token"
        out = client.request(
            "POST",
            "/api/domains/feike.dpdns.org/renew",
            json_body={"renewal_type": "free", "years": 1},
            idempotency_key="11111111-1111-1111-1111-111111111111",
        )
        self.assertTrue(out["ok"])
        post_calls = [c for c in fake.calls if c["method"] == "POST"]
        self.assertEqual(len(post_calls), 2)
        self.assertEqual(post_calls[0]["headers"]["X-CSRF-Token"], "stale-csrf-token")
        self.assertEqual(post_calls[1]["headers"]["X-CSRF-Token"], "fresh-csrf-token")
        self.assertEqual(post_calls[0]["headers"]["Idempotency-Key"], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(post_calls[0]["json"], {"renewal_type": "free", "years": 1})
        # 第二次请求复用同一个 Idempotency-Key
        self.assertEqual(post_calls[1]["headers"]["Idempotency-Key"], "11111111-1111-1111-1111-111111111111")

    def test_transient_503_retries_with_same_idempotency_key(self):
        client = dr.DigitalPlatClient("https://dashboard.digitalplat.org", None, logging.getLogger("test"))
        fake = FakeSession([
            FakeResponse(503, {"ok": False, "error": "upstream unavailable"}),
            FakeResponse(200, {"ok": True, "domain": {"domain": "feike.dpdns.org"}}),
        ])
        client.session = fake
        client.csrf_token = "x"
        with mock.patch.object(dr.time, "sleep") as sleeper:
            out = client.request(
                "POST",
                "/api/domains/feike.dpdns.org/renew",
                json_body={"renewal_type": "free", "years": 1},
                idempotency_key="22222222-2222-2222-2222-222222222222",
            )
        self.assertTrue(out["ok"])
        post_calls = [c for c in fake.calls if c["method"] == "POST"]
        self.assertEqual(len(post_calls), 2)
        self.assertEqual(post_calls[0]["headers"]["Idempotency-Key"], "22222222-2222-2222-2222-222222222222")
        self.assertEqual(post_calls[1]["headers"]["Idempotency-Key"], "22222222-2222-2222-2222-222222222222")
        sleeper.assert_called_once()

    def test_401_raises_auth_error(self):
        client = dr.DigitalPlatClient("https://dashboard.digitalplat.org", None, logging.getLogger("test"))
        fake = FakeSession([FakeResponse(401, {"ok": False, "error": "Unauthorized"})])
        client.session = fake
        client.csrf_token = "x"
        with self.assertRaises(dr.AuthError):
            client.request("POST", "/api/domains/x/renew", json_body={"renewal_type": "free", "years": 1})


class DateTests(unittest.TestCase):
    def test_parse_formats(self):
        self.assertEqual(dr.parse_date("20270106"), dt.date(2027, 1, 6))
        self.assertEqual(dr.parse_date("2027-01-06"), dt.date(2027, 1, 6))
        self.assertEqual(dr.parse_date("2027-01-06T00:00:00Z"), dt.date(2027, 1, 6))
        self.assertIsNone(dr.parse_date("bogus"))
        self.assertEqual(dr.days_until("2027-01-06", dt.date(2026, 12, 16)), 21)


if __name__ == "__main__":
    unittest.main(verbosity=2)
