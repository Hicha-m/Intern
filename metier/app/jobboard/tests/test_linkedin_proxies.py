import io
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import requests
from django.test import SimpleTestCase
from system_proxy.client import Proxy
from system_proxy.d1_storage import D1Error

from jobboard.integrations.greenhouse_catalogue import CatalogueImportError
from jobboard.integrations.jobspy_catalogue import collect
from jobboard.integrations.jobspy_runner import ProxyPool, UpstreamError, main

CATALOGUE = "jobboard.integrations.jobspy_catalogue."
PROXY = Proxy("8.8.8.8", 8080, "http", True, 50.0, "2026-12-23T00:00:00+00:00")


class ProxySelectionTests(SimpleTestCase):
    def options(self, site="linkedin", enabled="true", **mock):
        with (
            patch.dict(os.environ, {"LINKEDIN_PROXIES": enabled}),
            patch(CATALOGUE + "get_proxies", **mock) as self.lookup,
            patch(CATALOGUE + "subprocess.run") as self.run,
        ):
            self.run.return_value = SimpleNamespace(
                returncode=0, stdout='[{"id": "1"}]'
            )
            collect(site, "FR", "stage")
            return json.loads(self.run.call_args.kwargs["input"])

    def test_verified_proxies_reach_the_runner_for_linkedin_only(self):
        options = self.options(return_value=[PROXY])
        self.assertEqual(options["proxies"], ["http://8.8.8.8:8080"])
        self.assertTrue(self.lookup.call_args.kwargs["only_verified"])
        self.assertEqual(self.run.call_args.kwargs["timeout"], 300)
        self.assertIsNone(self.options(site="glassdoor")["proxies"])
        self.assertIsNone(self.options(enabled="false")["proxies"])
        self.lookup.assert_not_called()

    def test_no_direct_request_when_proxies_are_missing(self):
        for mock, code in [
            ({"return_value": []}, "no_verified_proxy"),
            ({"side_effect": D1Error("down")}, "proxy_store_unavailable"),
        ]:
            with self.subTest(code), self.assertRaises(CatalogueImportError) as error:
                self.options(**mock)
            self.assertEqual(error.exception.code, code)
            self.run.assert_not_called()

    @patch(CATALOGUE + "subprocess.run")
    def test_exhausted_proxies_are_not_an_empty_search(self, run):
        run.return_value = SimpleNamespace(
            returncode=0, stdout='{"error": "jobspy_proxies_exhausted"}'
        )
        with self.assertRaises(CatalogueImportError) as error:
            collect("linkedin", "FR", "stage")
        self.assertEqual(error.exception.code, "jobspy_proxies_exhausted")


class ProxyPoolTests(SimpleTestCase):
    def pool(self, *dead):
        self.used = []

        def send(method, url, **kwargs):
            proxy = kwargs["proxies"]["https"]
            self.used.append(proxy)
            if proxy in dead:
                raise requests.exceptions.ProxyError()
            return proxy

        session = requests.Session()
        session.request = send
        return session, ProxyPool(session, ["a", "b", "c"])

    def test_rotates_and_drops_dead_proxies(self):
        session, pool = self.pool("a")
        answers = [session.get("https://example.org") for _ in range(3)]
        self.assertEqual(answers, ["b", "c", "b"])
        self.assertEqual(self.used.count("a"), 1)

    def test_all_dead(self):
        session, pool = self.pool("a", "b", "c")
        with self.assertRaises(UpstreamError):
            session.get("https://example.org")
        self.assertFalse(pool.urls)

    def test_jobspy_really_uses_the_pool(self):
        options = {
            "site": "linkedin",
            "term": "stage",
            "location": "France",
            "country_name": "France",
            "offset": 0,
            "limit": 5,
            "proxies": ["http://8.8.8.8:8080", "http://8.8.4.4:8080"],
        }
        with (
            patch("sys.stdin", io.StringIO(json.dumps(options))),
            patch.object(
                requests.Session, "request", side_effect=requests.exceptions.ProxyError
            ) as send,
            self.assertRaises(UpstreamError) as error,
        ):
            main()
        self.assertEqual(error.exception.code, "jobspy_proxies_exhausted")
        self.assertEqual(
            [call.kwargs["proxies"]["https"] for call in send.call_args_list],
            options["proxies"],
        )
