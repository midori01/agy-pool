import base64
import contextlib
import email.message
import errno
import http.client
import http.server
import importlib.machinery
import ssl
import importlib.util
import io
import json
import multiprocessing
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

# Ensure loopback addresses bypass any environment or system proxies during test runs
_orig_test_proxy_bypass = urllib.request.proxy_bypass

def _safe_test_proxy_bypass(host):
    h = host.split(":")[0].strip().lower()
    if h in ("127.0.0.1", "localhost", "::1", "0.0.0.0") or h.startswith("127."):
        return True
    return _orig_test_proxy_bypass(host)

urllib.request.proxy_bypass = _safe_test_proxy_bypass


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "bin", "agy-pool")
loader = importlib.machinery.SourceFileLoader("agy_pool", SCRIPT)
spec = importlib.util.spec_from_loader(loader.name, loader)
agy_pool = importlib.util.module_from_spec(spec)
loader.exec_module(agy_pool)


def account(account_id, token=None):
    return {
        "id": account_id,
        "email": f"{account_id}@example.test",
        "refresh_token": f"refresh-{account_id}",
        "access_token": token or f"token-{account_id}",
        "token_expiry": time.time() + 3600,
        "request_count": 0,
        "error_count": 0,
        "last_quota": {"remaining_fraction": 1.0},
    }


class Scenario:
    def __init__(self, actions):
        self.actions = {key: list(value) for key, value in actions.items()}
        self.calls = []
        self.lock = threading.Lock()

    def take(self, token, request):
        with self.lock:
            self.calls.append((token, request.path, dict(request.headers)))
            choices = self.actions.get(token, self.actions.get("*", []))
            if not choices:
                return (200, b"ok", {})
            return choices.pop(0)


def upstream_handler(scenario):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.respond()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.body = self.rfile.read(length)
            self.respond()

        def respond(self):
            authorization = self.headers.get("Authorization", "")
            token = authorization[7:] if authorization.startswith("Bearer ") else authorization
            action = scenario.take(token, self)
            if callable(action):
                action(self)
                return
            status, body, headers = action
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    return Handler


class AgyPoolTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        gemini = os.path.join(self.temp.name, ".gemini")

        # Capture prior state before configuring isolated environment
        orig_gemini_dir = agy_pool.GEMINI_DIR
        orig_test_mode = agy_pool.is_test_mode()

        self.env_patch = mock.patch.dict(os.environ, {
            "HOME": self.temp.name,
            "AGY_GEMINI_DIR": gemini,
            "AGY_TEST_MODE": "1",
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        # Explicitly configure isolated storage paths and enable fail-closed test guard
        agy_pool.configure_paths(gemini)
        agy_pool.set_test_mode(True)

        def _restore_state():
            agy_pool.set_test_mode(orig_test_mode)
            agy_pool.configure_paths(orig_gemini_dir)
        self.addCleanup(_restore_state)

        agy_pool.FILE_LOCKS.clear()
        agy_pool._QUOTA_REFRESH_IN_FLIGHT.clear()
        agy_pool._QUOTA_REFRESH_RETRY.clear()
        agy_pool._MODEL_UNAVAILABLE.clear()
        agy_pool._ACCOUNT_MODELS.clear()
        agy_pool._ACCOUNT_MODEL_RANKING.clear()
        agy_pool._MODEL_MAX_OUTPUT.clear()
        self.refresh_patch = mock.patch.object(agy_pool, "schedule_quota_refresh")
        self.refresh_mock = self.refresh_patch.start()
        self.addCleanup(self.refresh_patch.stop)

    def save_accounts(self, accounts, active="a"):
        agy_pool.save_pool({
            "version": 1,
            "strategy": "max_quota",
            "active_account_id": active,
            "accounts": accounts,
        })

    def start_server(self, handler):
        server = agy_pool.ThreadedHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def start_proxy(self, scenario):
        upstream = self.start_server(upstream_handler(scenario))
        host, port = upstream.server_address
        agy_pool.BACKEND_HOST = f"{host}:{port}"
        agy_pool.BACKEND_URL_BASE = f"http://{host}:{port}"
        proxy = self.start_server(agy_pool.SmartProxyHandler)
        self.assertEqual(proxy.server_address[0], "127.0.0.1")
        return proxy

    def request(self, proxy, path="/v1/test", body=b"{}", headers=None):
        conn = http.client.HTTPConnection(*proxy.server_address, timeout=3)
        conn.request("POST", path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        result = (response.status, data, dict(response.getheaders()))
        conn.close()
        return result

    def test_fresh_snapshot_needs_no_refresh_and_aging_needs_one(self):
        now = 1_000_000.0
        fresh = {"last_quota": {"updated_at": now - 30}}
        aging = {"last_quota": {"updated_at": now - 120}}
        self.assertFalse(agy_pool.quota_refresh_needed(fresh, now))
        self.assertTrue(agy_pool.quota_refresh_needed(aging, now))
        agy_pool.schedule_quota_refresh(aging)
        self.refresh_mock.assert_called_once_with(aging)

    def test_quota_freshness_classes_and_reset_expiry(self):
        now = 1_000_000.0
        def snapshot(updated, reset=None):
            return {"last_quota": {"updated_at": updated, "gemini_5h": {"fraction": 0.7, "reset_time": reset}}}
        self.assertEqual(agy_pool.quota_freshness(snapshot(now - 30), now)["class"], "fresh")
        self.assertEqual(agy_pool.quota_freshness(snapshot(now - 120), now)["class"], "aging")
        self.assertEqual(agy_pool.quota_freshness(snapshot(now - 600), now)["class"], "stale")
        self.assertEqual(agy_pool.quota_freshness({"last_quota": {}}, now)["class"], "unknown")
        self.assertEqual(agy_pool.quota_freshness(snapshot(now - 1, now - 1), now)["class"], "stale")

    def test_format_quota_age_and_badge(self):
        now = 1_000_000.0
        acc_fresh = {"last_quota": {"updated_at": now - 25}}
        acc_aging = {"last_quota": {"updated_at": now - 125}}
        acc_stale = {"last_quota": {"updated_at": now - 600}}
        acc_unknown = {"last_quota": {}}

        self.assertEqual(agy_pool.format_quota_age(acc_fresh, now), "25s")
        self.assertEqual(agy_pool.format_quota_age(acc_aging, now), "2m05s")
        self.assertEqual(agy_pool.format_quota_age(acc_stale, now), "stale (10m)")
        self.assertEqual(agy_pool.format_quota_age(acc_unknown, now), "unknown")

        self.assertIn("•  Age: 25s", agy_pool.format_quota_age_badge(acc_fresh, now))
        self.assertIn("•  Age: 2m05s", agy_pool.format_quota_age_badge(acc_aging, now))
        self.assertIn("stale (10m)", agy_pool.format_quota_age_badge(acc_stale, now))
        self.assertIn("•  Age: unknown", agy_pool.format_quota_age_badge(acc_unknown, now))

    def test_refresh_failure_uses_bounded_backoff_and_success_resets(self):
        self.refresh_patch.stop()
        acc = account("retry")
        acc["last_quota"] = {"updated_at": 1, "gemini_5h": {"fraction": 0.7}}
        calls = []
        def fail(_):
            calls.append(1)
        with mock.patch.object(agy_pool, "_safe_quota", side_effect=fail):
            self.assertTrue(agy_pool.schedule_quota_refresh(acc, now=1000))
            for _ in range(20):
                if not agy_pool._QUOTA_REFRESH_IN_FLIGHT:
                    break
                time.sleep(0.01)
            self.assertFalse(agy_pool.schedule_quota_refresh(acc, now=1001))
            retry = agy_pool._QUOTA_REFRESH_RETRY["retry"]
            self.assertGreaterEqual(retry["next_at"], time.time() + 29)
            self.assertLessEqual(retry["next_at"], time.time() + 31)
            self.assertEqual(len(calls), 1)
        # Exhaust the sequence deterministically without sleeping.
        for expected in (60, 120, 240, 300, 300):
            retry["next_at"] = 0
            with mock.patch.object(agy_pool, "_safe_quota", return_value=False):
                self.assertTrue(agy_pool.schedule_quota_refresh(acc, now=2000))
            for _ in range(20):
                if not agy_pool._QUOTA_REFRESH_IN_FLIGHT:
                    break
                time.sleep(0.01)
            retry = agy_pool._QUOTA_REFRESH_RETRY["retry"]
            self.assertLessEqual(abs((retry["next_at"] - time.time()) - expected), 1)
        retry["next_at"] = 0
        with mock.patch.object(agy_pool, "_safe_quota", return_value=True):
            self.assertTrue(agy_pool.schedule_quota_refresh(acc, now=3000))
        for _ in range(20):
            if not agy_pool._QUOTA_REFRESH_IN_FLIGHT:
                break
            time.sleep(0.01)
        self.assertNotIn("retry", agy_pool._QUOTA_REFRESH_RETRY)

    def test_fresh_and_aging_capacity_order_by_capacity(self):
        now = time.time()
        low = account("low")
        low["last_quota"] = {"updated_at": now - 30, "gemini_5h": {"fraction": 0.20}, "gemini_weekly": {"fraction": 0.20}}
        high = account("high")
        high["last_quota"] = {"updated_at": now - 61, "gemini_5h": {"fraction": 0.90}, "gemini_weekly": {"fraction": 0.90}}
        ordered = agy_pool.order_candidates([low, high], now=now)
        self.assertEqual(ordered[0]["id"], "high")

    def test_fresh_and_aging_equal_capacity_use_existing_ties(self):
        now = time.time()
        accounts = []
        for account_id, age in (("first", 30), ("second", 61)):
            acc = account(account_id)
            acc["last_quota"] = {"updated_at": now - age, "gemini_5h": {"fraction": 0.8}, "gemini_weekly": {"fraction": 0.8}}
            accounts.append(acc)
        self.assertEqual(agy_pool.order_candidates(accounts, now=now)[0]["id"], "first")

    def test_stale_is_below_fresh_and_unknown_is_lowest_freshness(self):
        now = time.time()
        def make(account_id, updated):
            acc = account(account_id)
            acc["last_quota"] = {"updated_at": updated, "gemini_5h": {"fraction": 0.8}, "gemini_weekly": {"fraction": 0.8}}
            return acc
        fresh = make("fresh", now - 30)
        stale = make("stale", now - 600)
        unknown = make("unknown", None)
        unknown["last_quota"].pop("updated_at")
        ordered = agy_pool.order_candidates([unknown, stale, fresh], now=now)
        self.assertEqual([a["id"] for a in ordered], ["fresh", "stale", "unknown"])

    def test_stale_refresh_is_single_flight(self):
        self.refresh_patch.stop()
        acc = account("single")
        acc["last_quota"] = {"updated_at": 1, "gemini_5h": {"fraction": 0.7}}
        started = threading.Event()
        release = threading.Event()
        calls = []
        def refresh(_):
            calls.append(1)
            started.set()
            release.wait(2)
        with mock.patch.object(agy_pool, "_safe_quota", side_effect=refresh):
            self.assertTrue(agy_pool.schedule_quota_refresh(acc))
            self.assertFalse(agy_pool.schedule_quota_refresh(acc))
            self.assertTrue(started.wait(1))
            release.set()
        for _ in range(20):
            if not agy_pool._QUOTA_REFRESH_IN_FLIGHT:
                break
            time.sleep(0.01)
        self.assertEqual(len(calls), 1)

    def test_safe_quota_success_persists_fresh_timestamp(self):
        acc = account("freshened")
        old = {"updated_at": 1, "gemini_5h": {"fraction": 0.4}}
        acc["last_quota"] = old
        self.save_accounts([acc])
        new = {"updated_at": int(time.time()), "gemini_5h": {"fraction": 0.8}}
        with mock.patch.object(agy_pool, "query_quota", side_effect=lambda a: a.update(last_quota=new) or new):
            self.assertTrue(agy_pool._safe_quota(dict(acc)))
        self.assertEqual(agy_pool.load_pool()["accounts"][0]["last_quota"], new)

    def test_safe_quota_failure_preserves_snapshot(self):
        acc = account("not-freshened")
        old = {"updated_at": 1, "gemini_5h": {"fraction": 0.4}}
        acc["last_quota"] = old
        self.save_accounts([acc])
        with mock.patch.object(agy_pool, "query_quota", side_effect=OSError("offline")):
            self.assertFalse(agy_pool._safe_quota(dict(acc)))
        self.assertEqual(agy_pool.load_pool()["accounts"][0]["last_quota"], old)

    def test_threaded_request_count_transaction_has_no_lost_updates(self):
        self.save_accounts([account("a")])

        def increment():
            def update(pool):
                pool["accounts"][0]["request_count"] += 1
            agy_pool.pool_transaction(update)

        threads = [threading.Thread(target=increment) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(agy_pool.load_pool()["accounts"][0]["request_count"], 20)

    def test_processes_update_different_accounts_without_overwrite(self):
        self.save_accounts([account("a"), account("b")])
        context = multiprocessing.get_context("fork")

        def worker(account_id):
            for _ in range(5):
                def update(pool):
                    next(a for a in pool["accounts"] if a["id"] == account_id)["request_count"] += 1
                agy_pool.pool_transaction(update)

        processes = [context.Process(target=worker, args=(account_id,))
                     for account_id in ("a", "b")]
        for process in processes:
            process.start()
        for process in processes:
            process.join(20)
            self.assertEqual(process.exitcode, 0)
        counts = {a["id"]: a["request_count"] for a in agy_pool.load_pool()["accounts"]}
        self.assertEqual(counts, {"a": 5, "b": 5})

    def test_quota_refresh_and_request_handler_merge_fields(self):
        acc = account("a")
        self.save_accounts([acc])

        def quota_update(snapshot):
            time.sleep(0.02)
            snapshot["last_quota"] = {"remaining_fraction": 0.4, "updated_at": 123}
            return snapshot["last_quota"]

        with mock.patch.object(agy_pool, "query_quota", quota_update):
            refresher = threading.Thread(target=agy_pool._safe_quota, args=(dict(acc),))
            refresher.start()
            for _ in range(25):
                agy_pool.SmartProxyHandler._record_success(None, acc)
            refresher.join()
        stored = agy_pool.load_pool()["accounts"][0]
        self.assertEqual(stored["request_count"], 25)
        self.assertEqual(stored["last_quota"]["remaining_fraction"], 0.4)

    def test_simultaneous_token_refresh_is_single_flight(self):
        acc = account("a")
        acc["token_expiry"] = 0
        self.save_accounts([acc])
        calls = []
        call_lock = threading.Lock()

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                return b'{"access_token":"fresh","expires_in":3600}'

        def urlopen(*args, **kwargs):
            with call_lock:
                calls.append(1)
            time.sleep(0.03)
            return Response()

        snapshots = [dict(acc) for _ in range(12)]
        with mock.patch.object(agy_pool.urllib.request, "urlopen", urlopen):
            threads = [threading.Thread(target=agy_pool.refresh_token, args=(item,))
                       for item in snapshots]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(agy_pool.load_pool()["accounts"][0]["access_token"], "fresh")

    def test_process_token_refresh_is_single_flight(self):
        acc = account("a")
        acc["token_expiry"] = 0
        self.save_accounts([acc])
        context = multiprocessing.get_context("fork")
        calls = context.Value("i", 0)

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                return b'{"access_token":"fresh-process","expires_in":3600}'

        def urlopen(*args, **kwargs):
            with calls.get_lock():
                calls.value += 1
            time.sleep(0.03)
            return Response()

        def refresh():
            agy_pool.refresh_token(dict(acc))

        with mock.patch.object(agy_pool.urllib.request, "urlopen", urlopen):
            processes = [context.Process(target=refresh) for _ in range(4)]
            for process in processes:
                process.start()
            for process in processes:
                process.join(10)
                self.assertEqual(process.exitcode, 0)
        self.assertEqual(calls.value, 1)

    def test_failed_quota_refresh_preserves_cached_quota(self):
        acc = account("a")
        acc["last_quota"] = {"remaining_fraction": 0.25, "updated_at": 10}
        self.save_accounts([acc])
        with mock.patch.object(agy_pool.urllib.request, "urlopen",
                               side_effect=OSError("upstream unavailable")):
            self.assertFalse(agy_pool._safe_quota(dict(acc)))
        self.assertEqual(agy_pool.load_pool()["accounts"][0]["last_quota"],
                         {"remaining_fraction": 0.25, "updated_at": 10})

        class EmptyResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                return b"{}"

        with mock.patch.object(agy_pool.urllib.request, "urlopen", return_value=EmptyResponse()):
            self.assertFalse(agy_pool._safe_quota(dict(acc)))
        self.assertEqual(agy_pool.load_pool()["accounts"][0]["last_quota"],
                         {"remaining_fraction": 0.25, "updated_at": 10})

    def test_429_before_commit_fails_over(self):
        self.save_accounts([account("a"), account("b")])
        agy_pool.write_agy_token_file(account("a"))
        with open(agy_pool.AGY_TOKEN_FILE, "rb") as token_file:
            compatibility_token = token_file.read()
        scenario = Scenario({
            "token-a": [(429, b'{"error":{"status":"RESOURCE_EXHAUSTED"}}', {})],
            "token-b": [(200, b"from-b", {})],
        })
        proxy = self.start_proxy(scenario)
        status, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual((status, body), (200, b"from-b"))
        self.assertEqual([call[0] for call in scenario.calls], ["token-a", "token-b"])
        with open(agy_pool.AGY_TOKEN_FILE, "rb") as token_file:
            self.assertEqual(token_file.read(), compatibility_token)

    def test_quota_403_fails_over_but_permission_403_does_not(self):
        self.save_accounts([account("a"), account("b")])
        quota = Scenario({
            "token-a": [(403, b'{"error":{"status":"RESOURCE_EXHAUSTED"}}', {})],
            "token-b": [(200, b"from-b", {})],
        })
        proxy = self.start_proxy(quota)
        self.assertEqual(self.request(proxy)[0:2], (200, b"from-b"))

        self.save_accounts([account("a"), account("b")])
        denied = Scenario({
            "token-a": [(403, b'{"error":{"status":"PERMISSION_DENIED"}}', {})],
            "token-b": [(200, b"wrong-retry", {})],
        })
        proxy = self.start_proxy(denied)
        self.assertEqual(self.request(proxy)[0:2], (403, b'{"error":{"status":"PERMISSION_DENIED"}}'))
        self.assertEqual([call[0] for call in denied.calls], ["token-a"])

    def test_validation_required_fails_over_and_persists_status(self):
        self.save_accounts([account("a"), account("b")])
        val_error = {
            "error": {
                "code": 403,
                "message": "Verify your account to continue.",
                "status": "PERMISSION_DENIED",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "VALIDATION_REQUIRED",
                        "metadata": {
                            "validation_url": "https://accounts.google.com/signin/continue?foo=bar"
                        }
                    }
                ]
            }
        }
        val_body = json.dumps(val_error).encode()
        scenario = Scenario({
            "token-a": [(403, val_body, {})],
            "token-b": [(200, b"success-from-b", {})],
        })
        proxy = self.start_proxy(scenario)
        status, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual((status, body), (200, b"success-from-b"))
        self.assertEqual([call[0] for call in scenario.calls], ["token-a", "token-b"])

        pool = agy_pool.load_pool()
        acc_a = next(a for a in pool["accounts"] if a["id"] == "a")
        self.assertEqual(acc_a.get("status"), "validation_required")
        self.assertEqual(acc_a.get("validation_url"), "https://accounts.google.com/signin/continue?foo=bar")
        self.assertEqual(acc_a.get("last_quota", {}).get("remaining_fraction"), 0.0)

    def test_validation_required_survives_metadata_success(self):
        self.save_accounts([account("a"), account("b")])
        val_body = b'{"error":{"code":403,"message":"Verify your account to continue.","status":"PERMISSION_DENIED"}}'
        scenario = Scenario({
            "token-a": [(403, val_body, {}), (200, b"user-info", {})],
            "token-b": [(200, b"gen-1", {}), (200, b"gen-2", {})],
        })
        proxy = self.start_proxy(scenario)
        self.assertEqual(self.request(proxy, "/v1internal:streamGenerateContent")[0:2], (200, b"gen-1"))
        pool = agy_pool.load_pool()
        self.assertEqual(pool["active_account_id"], "b")
        # A metadata call that still works on the restricted account must not lift the restriction
        agy_pool.SmartProxyHandler._record_success(None, next(a for a in pool["accounts"] if a["id"] == "a"))
        self.assertEqual(self.request(proxy, "/v1internal:streamGenerateContent")[0:2], (200, b"gen-2"))
        pool = agy_pool.load_pool()
        self.assertEqual(next(a for a in pool["accounts"] if a["id"] == "a").get("status"), "validation_required")
        self.assertEqual(pool["active_account_id"], "b")

    def test_location_error_predicates(self):
        self.assertTrue(agy_pool._is_location_error(400, b'{"error":{"message":"User location is not supported for the API use."}}'))
        self.assertTrue(agy_pool._is_location_error(400, b'{"error":{"status":"FAILED_PRECONDITION","message":"location is not supported"}}'))
        self.assertTrue(agy_pool._is_location_error(403, b'{"error":{"message":"User location is not supported."}}'))
        self.assertTrue(agy_pool._is_location_error(400, "User location is not supported"))
        self.assertFalse(agy_pool._is_location_error(400, b'{"error":{"message":"Invalid JSON argument"}}'))
        self.assertFalse(agy_pool._is_location_error(500, b'{"error":{"message":"User location is not supported"}}'))
        self.assertFalse(agy_pool._is_location_error(200, b'ok'))

    def test_location_400_fails_over_and_auto_recovers(self):
        self.save_accounts([account("a"), account("b")])
        loc_error = json.dumps({
            "error": {
                "code": 400,
                "message": "User location is not supported for the API use.",
                "status": "FAILED_PRECONDITION"
            }
        }).encode()
        scenario = Scenario({
            "token-a": [(400, loc_error, {})],
            "token-b": [(200, b"success-from-b", {})],
        })
        proxy = self.start_proxy(scenario)
        status, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual((status, body), (200, b"success-from-b"))
        self.assertEqual([call[0] for call in scenario.calls], ["token-a", "token-b"])

        pool = agy_pool.load_pool()
        acc_a = next(a for a in pool["accounts"] if a["id"] == "a")
        # Soft cooldown must be set (30s) but NOT marked as permanent validation_required or auth_error
        self.assertIsNone(acc_a.get("status"))
        now = time.time()
        self.assertGreater(acc_a.get("rate_limited_until", 0), now)
        self.assertLessEqual(acc_a.get("rate_limited_until", 0), now + 35)
        # Quota remains intact, not depleted
        self.assertEqual(acc_a.get("last_quota", {}).get("remaining_fraction"), 1.0)

    def test_503_fails_over_and_capacity_sets_cooldown(self):
        self.save_accounts([account("a"), account("b"), account("c")])
        capacity = json.dumps({"error": {"code": 503, "message": "No capacity available for model gemini-4-hydrogen-high on the server",
                                         "status": "UNAVAILABLE", "details": [{"reason": "MODEL_CAPACITY_EXHAUSTED"}]}}).encode()
        unavailable = json.dumps({"error": {"code": 503, "message": "The service is currently unavailable.",
                                            "status": "UNAVAILABLE"}}).encode()
        scenario = Scenario({
            "token-a": [(503, capacity, {})],
            "token-b": [(503, unavailable, {})],
            "token-c": [(200, b"success-from-c", {})],
        })
        proxy = self.start_proxy(scenario)
        status, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual((status, body), (200, b"success-from-c"))
        self.assertEqual([call[0] for call in scenario.calls], ["token-a", "token-b", "token-c"])

        accounts = {a["id"]: a for a in agy_pool.load_pool()["accounts"]}
        now = time.time()
        self.assertGreater(accounts["a"].get("rate_limited_until", 0), now)
        self.assertLessEqual(accounts["a"]["rate_limited_until"], now + agy_pool.CAPACITY_COOLDOWN + 5)
        self.assertIsNone(accounts["a"].get("status"))
        self.assertEqual(accounts["b"].get("rate_limited_until", 0), 0)

    def use_single_strategy(self):
        agy_pool.pool_transaction(lambda pool: pool.update(strategy="single"))

    def test_single_strategy_orders_only_the_active_account(self):
        a, b, c = account("a"), account("b"), account("c")
        b["rate_limited_until"] = time.time() + 600
        b["last_quota"] = {"remaining_fraction": 0.0}
        pool = {"active_account_id": "b"}
        self.assertEqual([x["id"] for x in agy_pool.order_candidates([a, b, c], "single", pool=pool)], ["b"])
        pool["active_account_id"] = "gone"
        self.assertEqual([x["id"] for x in agy_pool.order_candidates([a, b, c], "single", pool=pool)], ["a"])
        self.assertEqual(agy_pool.order_candidates([], "single", pool=pool), [])

    def test_single_strategy_passes_pinned_account_error_through(self):
        self.save_accounts([account("a"), account("b"), account("c")], active="b")
        self.use_single_strategy()
        quota = json.dumps({"error": {"code": 429, "message": "Resource has been exhausted (e.g. check quota).",
                                      "status": "RESOURCE_EXHAUSTED"}}).encode()
        capacity = json.dumps({"error": {"code": 503, "message": "No capacity available for model x on the server",
                                         "status": "UNAVAILABLE"}}).encode()
        scenario = Scenario({
            "token-a": [(200, b"wrong-a", {})],
            "token-b": [(429, quota, {}), (503, capacity, {})],
            "token-c": [(200, b"wrong-c", {})],
        })
        proxy = self.start_proxy(scenario)
        self.assertEqual(self.request(proxy, "/v1internal:streamGenerateContent")[:2], (429, quota))
        self.assertEqual(self.request(proxy, "/v1internal:streamGenerateContent")[:2], (503, capacity))
        self.assertEqual([call[0] for call in scenario.calls], ["token-b", "token-b"])
        self.assertEqual(agy_pool.load_pool()["active_account_id"], "b")

    def test_single_strategy_retries_transport_errors_on_the_same_account(self):
        self.save_accounts([account("a"), account("b")], active="b")
        self.use_single_strategy()
        scenario = Scenario({"token-a": [(200, b"wrong-a", {})], "token-b": [(200, b"from-b", {})]})
        proxy = self.start_proxy(scenario)
        real_urlopen = agy_pool.urllib.request.urlopen
        failures = []

        def flaky(req, *args, **kwargs):
            if "GenerateContent" in req.full_url and len(failures) < agy_pool.SINGLE_TRANSPORT_RETRIES:
                failures.append(req.get_header("Authorization"))
                raise urllib.error.URLError(ssl.SSLError("UNEXPECTED_EOF_WHILE_READING"))
            return real_urlopen(req, *args, **kwargs)

        with mock.patch.object(agy_pool.urllib.request, "urlopen", flaky):
            status, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual((status, body), (200, b"from-b"))
        self.assertEqual(failures, ["Bearer token-b"] * agy_pool.SINGLE_TRANSPORT_RETRIES)
        self.assertEqual([call[0] for call in scenario.calls], ["token-b"])

    def test_single_strategy_keeps_active_account_on_other_successes(self):
        a = account("a")
        a["rate_limited_until"] = time.time() + 600
        self.save_accounts([a, account("b")], active="a")
        self.use_single_strategy()
        proxy = self.start_proxy(Scenario({"token-b": [(200, b"ok-b", {})]}))
        self.assertEqual(self.request(proxy, "/v1internal:loadCodeAssist")[:2], (200, b"ok-b"))
        self.assertEqual(agy_pool.load_pool()["active_account_id"], "a")

    def test_config_accepts_single_strategy(self):
        self.save_accounts([account("a")])
        agy_pool.manage_config("strategy", "single")
        self.assertEqual(agy_pool.load_pool()["strategy"], "single")

    def test_sub_only_config_round_trip_and_promotion(self):
        free = account("a")
        free["last_quota"]["plan"] = "free"
        self.save_accounts([free, account("b")])
        agy_pool.manage_config("strategy", "sub_only")
        pool = agy_pool.load_pool()
        self.assertEqual(pool["strategy"], "sub_only")
        self.assertEqual(pool["active_account_id"], "b")
        self.assertFalse(agy_pool.switch_account("1", silent=True))
        backup = os.path.join(self.temp.name, "backup.json")
        agy_pool.export_pool(backup)
        self.save_accounts([])
        agy_pool.import_pool(backup, replace=True)
        self.assertEqual(agy_pool.load_pool()["strategy"], "sub_only")

    def test_sub_only_uses_max_quota_order_for_non_free_accounts(self):
        free, paid, unknown, depleted, cooling, restricted = map(account, "abcdef")
        free["last_quota"]["plan"] = "free"
        paid["last_quota"]["plan"] = "pro"
        unknown.pop("last_quota")
        depleted["last_quota"]["gemini_5h"] = {"fraction": 0.0}
        cooling["rate_limited_until"] = 2000
        restricted["status"] = "auth_error"
        others = [restricted, cooling, depleted, paid, unknown]
        counts = {"b": 1}
        expected = agy_pool.order_candidates(others, "max_quota", now=1000, in_flight_counts=counts)
        ordered = agy_pool.order_candidates([free] + others, "sub_only", now=1000, in_flight_counts=counts)
        self.assertEqual(ordered, expected)
        self.assertIn(unknown, ordered)
        self.assertIn(free, agy_pool.order_candidates([free], "max_quota"))

    def test_sub_only_exhausts_fallback_tiers_without_using_free(self):
        free, cooling, restricted = map(account, "abc")
        free["last_quota"]["plan"] = "free"
        cooling["rate_limited_until"] = time.time() + 600
        restricted["status"] = "validation_required"
        self.save_accounts([free, restricted, cooling])
        agy_pool.manage_config("strategy", "sub_only")
        scenario = Scenario({"token-b": [(503, b"busy", {})], "token-c": [(503, b"busy", {})]})
        proxy = self.start_proxy(scenario)
        status, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(status, 503)
        self.assertIn(b"sub_only", body)
        self.assertEqual([call[0] for call in scenario.calls], ["token-b", "token-c"])

    def test_sub_only_rechecks_plan_after_quota_refresh(self):
        self.save_accounts([account("a")])
        agy_pool.manage_config("strategy", "sub_only")

        def mark_free(acc):
            agy_pool._persist_account_fields(dict(acc, last_quota={"plan": "free"}), ("last_quota",))

        self.refresh_mock.side_effect = mark_free
        scenario = Scenario({})
        proxy = self.start_proxy(scenario)
        status, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(status, 503)
        self.assertIn(b"sub_only", body)
        self.assertEqual(scenario.calls, [])
        self.assertIsNone(agy_pool.load_pool()["active_account_id"])

    def test_sub_only_license_error_and_runway(self):
        self.save_accounts([account("a"), account("b")])
        agy_pool.manage_config("strategy", "sub_only")
        scenario = Scenario({"token-a": [(403, b"Requires a valid license", {})], "token-b": [(200, b"ok", {})]})
        proxy = self.start_proxy(scenario)
        self.assertEqual(self.request(proxy, "/v1internal:streamGenerateContent")[:2], (200, b"ok"))
        pool = agy_pool.load_pool()
        self.assertEqual(pool["accounts"][0]["last_quota"]["plan"], "free")
        self.assertEqual(pool["active_account_id"], "b")
        self.assertEqual(agy_pool.simulate_quota_runway(pool)["total_accounts"], 1)
        frame = agy_pool.render_top_frame(pool, term_size=(80, 24))
        self.assertIn("skipped (free)", frame)
        self.assertIn("Strat: sub_only", frame)

    def test_generic_400_does_not_failover(self):
        self.save_accounts([account("a"), account("b")])
        bad_req = json.dumps({
            "error": {
                "code": 400,
                "message": "Invalid argument: contents is required",
                "status": "INVALID_ARGUMENT"
            }
        }).encode()
        scenario = Scenario({
            "token-a": [(400, bad_req, {})],
            "token-b": [(200, b"wrong-retry", {})],
        })
        proxy = self.start_proxy(scenario)
        status, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(status, 400)
        self.assertEqual(body, bad_req)
        self.assertEqual([call[0] for call in scenario.calls], ["token-a"])

    def test_started_sse_failure_is_not_replayed(self):
        self.save_accounts([account("a"), account("b")])

        def broken_stream(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            handler.wfile.write(b"B\r\ndata: one\n\n\r\nZZ\r\n")
            handler.wfile.flush()
            handler.close_connection = True

        scenario = Scenario({"token-a": [broken_stream], "token-b": [(200, b"replayed", {})]})
        proxy = self.start_proxy(scenario)
        conn = http.client.HTTPConnection(*proxy.server_address, timeout=3)
        conn.request("POST", "/v1internal:streamGenerateContent", body=b"{}")
        response = conn.getresponse()
        with self.assertRaises(http.client.IncompleteRead) as error:
            response.read()
        self.assertIn(b"data: one", error.exception.partial)
        conn.close()
        self.assertEqual([call[0] for call in scenario.calls], ["token-a"])

    def test_client_disconnect_closes_upstream_response(self):
        self.save_accounts([account("a")])
        closed = threading.Event()

        class Response:
            status = 200
            headers = email.message.Message()
            headers["Content-Type"] = "text/event-stream"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                closed.set()

            def read1(self, size):
                return b"x" * 262144

        proxy = self.start_server(agy_pool.SmartProxyHandler)
        with mock.patch.object(agy_pool.urllib.request, "urlopen", return_value=Response()):
            client = socket.create_connection(proxy.server_address, timeout=2)
            client.sendall(b"POST /stream HTTP/1.1\r\nHost: local\r\nContent-Length: 2\r\n\r\n{}")
            client.recv(1024)
            client.close()
            self.assertTrue(closed.wait(3))

    def test_clean_upstream_eof_finishes_chunked_stream(self):
        self.save_accounts([account("a")])
        scenario = Scenario({"token-a": [(200, b"data: done\n\n", {"Content-Type": "text/event-stream"})]})
        proxy = self.start_proxy(scenario)
        self.assertEqual(self.request(proxy, "/stream")[0:2], (200, b"data: done\n\n"))

    def test_malformed_upstream_chunking_returns_502_before_commit(self):
        self.save_accounts([account("a")])

        def malformed(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            handler.wfile.write(b"5\r\nabc")
            handler.wfile.flush()
            handler.close_connection = True

        proxy = self.start_proxy(Scenario({"token-a": [malformed]}))
        self.assertEqual(self.request(proxy)[0], 502)

    def test_upstream_timeout_returns_504_without_replay(self):
        self.save_accounts([account("a"), account("b")])
        proxy = self.start_server(agy_pool.SmartProxyHandler)
        calls = []

        def timeout(*args, **kwargs):
            calls.append(1)
            raise socket.timeout("timed out")

        with mock.patch.object(agy_pool.urllib.request, "urlopen", timeout):
            self.assertEqual(self.request(proxy)[0], 504)
        self.assertEqual(len(calls), 1)

    def test_malformed_client_chunking_is_rejected(self):
        self.save_accounts([account("a")])
        scenario = Scenario({"token-a": [(200, b"must-not-run", {})]})
        proxy = self.start_proxy(scenario)
        client = socket.create_connection(proxy.server_address, timeout=2)
        client.sendall(b"POST /v1/test HTTP/1.1\r\nHost: local\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\nZ\r\n")
        client.shutdown(socket.SHUT_WR)
        response = b""
        while True:
            part = client.recv(4096)
            if not part:
                break
            response += part
        client.close()
        self.assertIn(b" 400 ", response.split(b"\r\n", 1)[0])
        self.assertEqual(scenario.calls, [])

    def test_valid_chunked_request_is_reassembled(self):
        self.save_accounts([account("a")])
        received = []

        def capture(handler):
            received.append(handler.body)
            handler.send_response(200)
            handler.send_header("Content-Length", "2")
            handler.end_headers()
            handler.wfile.write(b"ok")

        proxy = self.start_proxy(Scenario({"token-a": [capture]}))
        client = socket.create_connection(proxy.server_address, timeout=2)
        client.sendall(b"POST /v1/test HTTP/1.1\r\nHost: local\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n")
        response = b""
        while True:
            part = client.recv(4096)
            if not part:
                break
            response += part
        client.close()
        self.assertIn(b" 200 ", response.split(b"\r\n", 1)[0])
        self.assertEqual(received, [b"abcde"])

    def test_hop_by_hop_headers_removed_and_content_encoding_preserved(self):
        self.save_accounts([account("a")])
        scenario = Scenario({"token-a": [(200, b"encoded", {"Content-Encoding": "test"})]})
        proxy = self.start_proxy(scenario)
        status, _, headers = self.request(proxy, headers={
            "Connection": "X-Remove",
            "X-Remove": "secret",
            "Proxy-Connection": "keep-alive",
        })
        self.assertEqual(status, 200)
        upstream_headers = scenario.calls[0][2]
        self.assertNotIn("X-Remove", upstream_headers)
        self.assertNotIn("Proxy-Connection", upstream_headers)
        self.assertEqual(headers["Content-Encoding"], "test")

    def test_two_concurrent_sessions_update_state_without_corrupting_token_file(self):
        self.save_accounts([account("a")])
        agy_pool.write_agy_token_file(account("a"))
        with open(agy_pool.AGY_TOKEN_FILE, "rb") as token_file:
            before = token_file.read()
        scenario = Scenario({"token-a": [(200, b"one", {}), (200, b"two", {})]})
        proxy = self.start_proxy(scenario)
        results = []

        def session():
            results.append(self.request(proxy, "/v1internal:generateContent")[0])

        threads = [threading.Thread(target=session) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results, [200, 200])
        self.assertEqual(agy_pool.load_pool()["accounts"][0]["request_count"], 2)
        self.assertEqual(agy_pool.load_pool()["accounts"][0]["gen_count"], 2)
        with open(agy_pool.AGY_TOKEN_FILE, "rb") as token_file:
            self.assertEqual(token_file.read(), before)
        self.assertEqual(os.stat(agy_pool.AGY_TOKEN_FILE).st_mode & 0o777, 0o600)

    def test_generation_vs_metadata_request_counts(self):
        self.save_accounts([account("a")])
        scenario = Scenario({"token-a": [(200, b"gen", {}), (200, b"meta", {})]})
        proxy = self.start_proxy(scenario)
        self.request(proxy, "/v1internal:generateContent")
        acc = agy_pool.load_pool()["accounts"][0]
        self.assertEqual(acc.get("gen_count"), 1)
        self.assertEqual(acc.get("request_count"), 1)

        self.request(proxy, "/v1internal:fetchUserInfo")
        acc = agy_pool.load_pool()["accounts"][0]
        self.assertEqual(acc.get("gen_count"), 1)
        self.assertEqual(acc.get("request_count"), 2)

    def test_active_switch_does_not_change_in_flight_account(self):
        self.save_accounts([account("a"), account("b")])
        started = threading.Event()
        release = threading.Event()

        def blocked_stream(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Content-Length", "12")
            handler.end_headers()
            started.set()
            release.wait(2)
            handler.wfile.write(b"data: done\n\n")

        scenario = Scenario({"token-a": [blocked_stream], "token-b": [(200, b"new-active", {})]})
        proxy = self.start_proxy(scenario)
        result = []
        running = threading.Thread(target=lambda: result.append(self.request(proxy, "/stream")[1]))
        running.start()
        self.assertTrue(started.wait(2))
        agy_pool.pool_transaction(lambda pool: pool.update(active_account_id="b"))
        release.set()
        running.join(3)
        self.assertEqual(result, [b"data: done\n\n"])
        self.assertEqual(self.request(proxy, "/metadata")[1], b"new-active")
        self.assertEqual([call[0] for call in scenario.calls], ["token-a", "token-b"])

    def test_state_permissions_and_failed_transaction_preserve_state(self):
        self.save_accounts([account("a")])
        self.assertEqual(os.stat(agy_pool.POOL_CONFIG_FILE).st_mode & 0o777, 0o600)
        with open(agy_pool.POOL_CONFIG_FILE, "rb") as state:
            before = state.read()
        with self.assertRaises(RuntimeError):
            agy_pool.pool_transaction(lambda pool: (_ for _ in ()).throw(RuntimeError("crash")))
        with open(agy_pool.POOL_CONFIG_FILE, "rb") as state:
            self.assertEqual(state.read(), before)

    def test_corrupt_state_is_not_replaced(self):
        agy_pool.ensure_dirs()
        with open(agy_pool.POOL_CONFIG_FILE, "wb") as state:
            state.write(b"{broken")
        with self.assertRaises(json.JSONDecodeError):
            agy_pool.pool_transaction(lambda pool: pool.update(strategy="round_robin"))
        with open(agy_pool.POOL_CONFIG_FILE, "rb") as state:
            self.assertEqual(state.read(), b"{broken")

    def test_daemon_sigterm_closes_listener_and_removes_owned_pid(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        previous_port = agy_pool.DEFAULT_PORT
        agy_pool.DEFAULT_PORT = port
        self.addCleanup(setattr, agy_pool, "DEFAULT_PORT", previous_port)
        process = multiprocessing.get_context("fork").Process(
            target=agy_pool.start_proxy_daemon, args=(True,))
        process.start()
        self.addCleanup(lambda: process.is_alive() and process.terminate())
        for _ in range(50):
            if os.path.exists(agy_pool.PID_FILE):
                break
            time.sleep(0.02)
        self.assertTrue(os.path.exists(agy_pool.PID_FILE))
        process.terminate()
        process.join(5)
        self.assertEqual(process.exitcode, 0)
        self.assertFalse(os.path.exists(agy_pool.PID_FILE))
        with socket.socket() as probe:
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0)

    def test_conversation_continuation_lookup(self):
        workspace = os.path.join(self.temp.name, "project", "subdir")
        os.makedirs(workspace)
        db_dir = os.path.join(self.temp.name, ".gemini", "antigravity-cli")
        os.makedirs(db_dir, exist_ok=True)
        db = os.path.join(db_dir, "conversation_summaries.db")
        with sqlite3.connect(db) as connection:
            connection.execute("CREATE TABLE conversation_summaries (conversation_id, title, workspace_uris, last_modified_time)")
            connection.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                               ("old", "Old", json.dumps(["file://" + workspace]), 1))
            connection.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                               ("new", "New", json.dumps(["file://" + workspace]), 2))
        connection.close()
        self.assertEqual(agy_pool.find_latest_conversation_for_dir(workspace)[0], "new")

    def test_agy_raw_bypasses_proxy_and_preserves_arguments(self):
        native = os.path.join(self.temp.name, "agy-native")
        with open(native, "w", encoding="utf-8") as script:
            script.write('#!/bin/sh\nprintf "%s\\n" "${CLOUD_CODE_URL-unset}" "$@"\n')
        os.chmod(native, 0o700)
        env = dict(os.environ, AGY_BIN=native, CLOUD_CODE_URL="http://127.0.0.1:8899")
        result = subprocess.run(["bash", os.path.join(ROOT, "bin", "agy-raw"), "--model", "x"],
                                env=env, text=True, capture_output=True, check=True)
        self.assertEqual(result.stdout.splitlines(), ["unset", "--model", "x"])

    def test_do_verify_opens_browser_and_clears_status(self):
        acc = account("a")
        acc["status"] = "validation_required"
        acc["validation_url"] = "https://accounts.google.com/verify-test"
        self.save_accounts([acc])

        def fake_query(account_data):
            account_data.pop("status", None)
            account_data.pop("validation_url", None)
            agy_pool._persist_account_fields(account_data, ("status", "validation_url"))
            return {"remaining_fraction": 1.0}

        with mock.patch.object(agy_pool, "query_quota", fake_query):
            res = agy_pool.do_verify("a")
            self.assertTrue(res)
            pool = agy_pool.load_pool()
            self.assertIsNone(pool["accounts"][0].get("status"))

    def test_do_verify_prints_url_and_qr(self):
        acc = account("a")
        acc["status"] = "validation_required"
        acc["validation_url"] = "https://accounts.google.com/verify-qr-test"
        self.save_accounts([acc])

        out = io.StringIO()
        with mock.patch.object(agy_pool, "query_quota", lambda _: None), \
             mock.patch("shutil.which", return_value=None), \
             mock.patch("sys.stdin.isatty", return_value=False), \
             contextlib.redirect_stdout(out):
            res = agy_pool.do_verify("a")

        self.assertTrue(res)
        printed = out.getvalue()
        self.assertIn("https://accounts.google.com/verify-qr-test", printed)
        self.assertIn("Scan to verify on another device:", printed)
        # Ensure QR half-blocks were rendered
        self.assertTrue(any(ch in printed for ch in ("█", "▀", "▄")))

    def _run_interactive_verify(self, outcomes):
        """Run do_verify on a restricted account; each query_quota call plays the next outcome."""
        acc = account("a")
        acc["status"] = "validation_required"
        acc["validation_url"] = "https://accounts.google.com/verify-test"
        self.save_accounts([acc])
        calls = []

        def fake_query(account_data):
            outcome = outcomes[len(calls)]
            calls.append(outcome)
            if outcome == "net":
                raise urllib.error.URLError(ssl.SSLError("UNEXPECTED_EOF_WHILE_READING"))
            if outcome == "ok":
                account_data.pop("status", None)
                agy_pool._persist_account_fields(account_data, ("status",))

        out = io.StringIO()
        with mock.patch.object(agy_pool, "query_quota", fake_query), \
             mock.patch("shutil.which", return_value=None), \
             mock.patch("sys.stdin.isatty", return_value=True), \
             mock.patch("builtins.input", return_value=""), \
             mock.patch.object(agy_pool.time, "sleep"), \
             contextlib.redirect_stdout(out):
            res = agy_pool.do_verify("a")
        return res, calls, out.getvalue()

    def test_do_verify_recheck_survives_network_errors_and_waits_for_google(self):
        res, calls, printed = self._run_interactive_verify(["restricted", "net", "restricted", "ok"])
        self.assertTrue(res)
        self.assertEqual(len(calls), 4)
        self.assertIn("Verification Successful", printed)
        self.assertIsNone(agy_pool.load_pool()["accounts"][0].get("status"))

    def test_do_verify_recheck_reports_unreachable_google_without_traceback(self):
        outcomes = ["restricted"] + ["net"] * agy_pool.VERIFY_RECHECK_ATTEMPTS
        res, calls, printed = self._run_interactive_verify(outcomes)
        self.assertTrue(res)
        self.assertEqual(len(calls), 1 + agy_pool.VERIFY_RECHECK_ATTEMPTS)
        self.assertIn("Could not reach Google to confirm the verification", printed)

    def test_do_verify_initial_probe_error_is_reported(self):
        self.save_accounts([account("a")])
        out = io.StringIO()
        with mock.patch.object(agy_pool, "query_quota", side_effect=urllib.error.URLError("offline")), \
             contextlib.redirect_stdout(out):
            self.assertFalse(agy_pool.do_verify("a"))
        self.assertIn("Could not reach Google to check the account", out.getvalue())

    def test_render_qr_terminal_structure_and_format(self):
        url = "https://accounts.google.com/o/oauth2/auth?client_id=test&redirect_uri=https://example.com"
        grid = agy_pool._qr_encode_matrix(url)
        size = len(grid)
        self.assertEqual((size - 17) % 4, 0)
        version = (size - 17) // 4

        # Verify both format info copies match and pass BCH check
        fmt1 = 0
        fmt2 = 0
        for i in range(15):
            if i < 6:
                b1 = grid[i][8]
            elif i < 8:
                b1 = grid[i + 1][8]
            elif i == 8:
                b1 = grid[8][7]
            else:
                b1 = grid[8][14 - i]
            fmt1 |= (1 if b1 else 0) << i
            b2 = grid[8][size - 1 - i] if i < 8 else grid[size - 15 + i][8]
            fmt2 |= (1 if b2 else 0) << i
        self.assertTrue(grid[size - 8][8])  # dark module
        self.assertEqual(fmt1, fmt2)
        raw_fmt = fmt1 ^ 0x5412
        self.assertEqual(agy_pool._qr_bch(raw_fmt >> 10, 10, 0x537), raw_fmt)
        self.assertEqual((raw_fmt >> 13) & 0x3, 0b01)  # EC Level L
        if version >= 7:
            vb1 = vb2 = 0
            for i in range(18):
                r, c = i // 3, size - 11 + (i % 3)
                vb1 |= (1 if grid[r][c] else 0) << i
                vb2 |= (1 if grid[c][r] else 0) << i
            self.assertEqual(vb1, vb2)
            self.assertEqual(vb1 >> 12, version)

        plain = agy_pool.render_qr_terminal(url, quiet=2, use_color=False)
        for line in plain.splitlines():
            self.assertEqual(len(line), size + 4)

        colored = agy_pool.render_qr_terminal(url, quiet=2, use_color=True)
        for line in colored.splitlines():
            self.assertTrue(line.startswith("\033[107;30m"))
            self.assertTrue(line.endswith("\033[0m"))

    def test_qr_encode_matrix_matches_reference_encoder(self):
        # "hello" in byte mode, version 1-L, mask 7, as produced by a reference QR encoder
        expected = [
            "111111100101101111111",
            "100000101101001000001",
            "101110101100101011101",
            "101110100101001011101",
            "101110101000101011101",
            "100000101001101000001",
            "111111101010101111111",
            "000000001111100000000",
            "110100110110001110110",
            "011111011100001000011",
            "001101111010110001101",
            "000101001001000001011",
            "000010110110101010000",
            "000000001111000110101",
            "111111101110010101110",
            "100000100111110110000",
            "101110100101001110001",
            "101110101011000101111",
            "101110100110100010101",
            "100000101110011000000",
            "111111101011100101010",
        ]
        grid = agy_pool._qr_encode_matrix("hello")
        self.assertEqual(["".join("1" if x else "0" for x in row) for row in grid], expected)

    def test_rotate_log_if_needed_threshold(self):
        log_path = os.path.join(self.temp.name, "test.log")
        with open(log_path, "wb") as f:
            f.write(b"x" * 1000)

        # Below threshold: no rotation
        rotated = agy_pool.rotate_log_if_needed(log_path, max_bytes=2000, backup_count=1)
        self.assertFalse(rotated)
        self.assertEqual(os.path.getsize(log_path), 1000)
        self.assertFalse(os.path.exists(log_path + ".1"))

        # Above threshold: rotate
        rotated = agy_pool.rotate_log_if_needed(log_path, max_bytes=500, backup_count=1)
        self.assertTrue(rotated)
        self.assertEqual(os.path.getsize(log_path), 0)
        self.assertTrue(os.path.exists(log_path + ".1"))
        self.assertEqual(os.path.getsize(log_path + ".1"), 1000)

    def test_rotate_log_copytruncate_preserves_open_fd(self):
        log_path = os.path.join(self.temp.name, "active.log")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("first line\n")
            f.flush()

            # Rotate while file is still held open by a process/daemon
            rotated = agy_pool.rotate_log_if_needed(log_path, force=True, backup_count=1)
            self.assertTrue(rotated)

            # Subsequent writes to open fd continue writing to truncated active log
            f.write("second line\n")
            f.flush()

        with open(log_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "second line\n")
        with open(log_path + ".1", "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "first line\n")

    def test_clear_log(self):
        log_path = os.path.join(self.temp.name, "clear.log")
        with open(log_path, "w", encoding="utf-8") as f:
            f.write("active content\n")
        with open(log_path + ".1", "w", encoding="utf-8") as f:
            f.write("backup content\n")

        agy_pool.clear_log(log_path, backup_count=1)
        self.assertEqual(os.path.getsize(log_path), 0)
        self.assertFalse(os.path.exists(log_path + ".1"))

    def test_show_logs_clear_and_rotate_flags(self):
        log_path = os.path.join(self.temp.name, "cli.log")
        with open(log_path, "w", encoding="utf-8") as f:
            f.write("log line 1\nlog line 2\n")

        with mock.patch.object(agy_pool, "LOG_FILE", log_path):
            with mock.patch("sys.stdout") as mock_stdout:
                agy_pool.show_logs(rotate=True)
                self.assertTrue(os.path.exists(log_path + ".1"))
                self.assertEqual(os.path.getsize(log_path), 0)

                agy_pool.show_logs(clear=True)
                self.assertFalse(os.path.exists(log_path + ".1"))

    def test_list_accounts_exhausted_and_hits(self):
        acc1 = account("a")
        acc1["gen_count"] = 42
        acc1["request_count"] = 100
        acc1["last_quota"] = {
            "gemini_5h": {"fraction": 0.8},
            "gemini_weekly": {"fraction": 0.9},
        }

        acc2 = account("b")
        acc2["gen_count"] = 15
        acc2["request_count"] = 30
        acc2["last_quota"] = {
            "gemini_5h": {"fraction": 1.0},
            "gemini_weekly": {"fraction": 0.0},
        }

        acc3 = account("c")
        acc3["rate_limited_until"] = time.time() + 300  # Cooldown

        self.save_accounts([acc1, acc2, acc3])
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), \
             mock.patch.object(agy_pool, "get_daemon_pid", return_value=None), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts()
        output = buf.getvalue()
        self.assertIn("* Active", output)
        self.assertIn("Hits: 42", output)
        self.assertIn("Exhausted", output)
        self.assertIn("Hits: 15", output)
        self.assertIn("Cooldown", output)
        self.assertIn("Hits: 0", output)
        self.assertIn("CLI Base Token", output)
        self.assertIn("In Rotation Pool", output)
        self.assertNotIn("Total:", output)
        self.assertNotIn("AI Gen:", output)
        self.assertIn("•  Age:", output)
        self.assertNotIn("• Quota age:", output)

    def test_list_accounts_in_flight_replaces_ready_and_active(self):
        acc1 = account("a")
        acc2 = account("b")
        acc3 = account("c")
        self.save_accounts([acc1, acc2, acc3])

        class MockResp:
            def read(self):
                return json.dumps({"in_flight": {acc1["id"]: 1, acc2["id"]: 3}}).encode()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), \
             mock.patch.object(agy_pool, "get_daemon_info", return_value={"pid": 1234, "version": agy_pool.VERSION}), \
             mock.patch.object(agy_pool, "is_port_listening", return_value=True), \
             mock.patch("urllib.request.urlopen", return_value=MockResp()), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts()

        output = buf.getvalue()
        clean = agy_pool._ANSI_ESCAPE_RE.sub("", output)
        account_rows = [l for l in clean.split("\n") if l.startswith("[")]
        self.assertIn("[1] Account  [* ⚡ Running (1)]", account_rows[0])
        self.assertNotIn("[* Active]", account_rows[0])
        self.assertIn("[2] Account  [⚡ Running (3)]", account_rows[1])
        self.assertNotIn("[Ready]", account_rows[1])
        self.assertIn("[3] Account  [Ready]", account_rows[2])

    def test_crypto_bundle_round_trip(self):
        msg = b"secret-oauth-data-12345"
        enc = agy_pool.encrypt_bundle(msg, "pass123")
        self.assertEqual(enc["format"], "agy-pool-encrypted-v1")
        dec = agy_pool.decrypt_bundle(enc, "pass123")
        self.assertEqual(dec, msg)

        with self.assertRaises(ValueError):
            agy_pool.decrypt_bundle(enc, "wrong-pass")

        # Tamper tag
        tampered = dict(enc, tag=base64.b64encode(b"0" * 32).decode("ascii"))
        with self.assertRaises(ValueError):
            agy_pool.decrypt_bundle(tampered, "pass123")

    def test_export_and_import_plain(self):
        acc1 = account("a")
        acc1["name"] = "Alice"
        acc1["gen_count"] = 10
        acc1["request_count"] = 25
        acc2 = account("b")
        acc2["name"] = "Bob"
        self.save_accounts([acc1, acc2])

        export_file = os.path.join(self.temp.name, "backup.json")
        res = agy_pool.export_pool(export_file)
        self.assertTrue(res)
        self.assertTrue(os.path.exists(export_file))
        self.assertEqual(os.stat(export_file).st_mode & 0o777, 0o600)

        with open(export_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data["accounts"]), 2)
        self.assertEqual(data["strategy"], "max_quota")
        self.assertEqual(data["active_account_email"], "a@example.test")

        # Now wipe local pool and import with replace
        self.save_accounts([])
        res = agy_pool.import_pool(export_file, replace=True)
        self.assertTrue(res)
        restored = agy_pool.load_pool()["accounts"]
        self.assertEqual(len(restored), 2)
        self.assertEqual(restored[0]["email"], "a@example.test")
        self.assertEqual(restored[1]["email"], "b@example.test")
        self.assertEqual(restored[0]["name"], "Alice")
        self.assertEqual(restored[0]["gen_count"], 10)

    def test_export_and_import_encrypted(self):
        acc = account("a")
        self.save_accounts([acc])

        enc_file = os.path.join(self.temp.name, "backup.enc")
        res = agy_pool.export_pool(enc_file, encrypt=True, password="mypassword")
        self.assertTrue(res)

        with open(enc_file, "r", encoding="utf-8") as f:
            raw = json.load(f)
        self.assertEqual(raw["format"], "agy-pool-encrypted-v1")

        # Test import wrong password
        buf = io.StringIO()
        with mock.patch("sys.stderr", buf):
            res = agy_pool.import_pool(enc_file, password="badpass")
        self.assertFalse(res)

        # Test import correct password
        self.save_accounts([])
        res = agy_pool.import_pool(enc_file, password="mypassword")
        self.assertTrue(res)
        self.assertEqual(len(agy_pool.load_pool()["accounts"]), 1)

    def test_import_merge_and_skip_existing(self):
        acc1 = account("a", token="old-token")
        acc1["name"] = "Alice Old"
        self.save_accounts([acc1])

        backup_accounts = [
            {
                "email": "a@example.test",
                "name": "Alice Updated",
                "refresh_token": "new-refresh-a",
                "access_token": "new-token-a",
                "token_expiry": time.time() + 7200,
            },
            {
                "email": "b@example.test",
                "name": "Bob",
                "refresh_token": "refresh-b",
            }
        ]
        backup_file = os.path.join(self.temp.name, "merge_backup.json")
        with open(backup_file, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "accounts": backup_accounts}, f)

        agy_pool.import_pool(backup_file)
        pool = agy_pool.load_pool()["accounts"]
        self.assertEqual(len(pool), 2)
        acc_a = next(a for a in pool if a["email"] == "a@example.test")
        self.assertEqual(acc_a["refresh_token"], "new-refresh-a")
        self.assertEqual(acc_a["access_token"], "new-token-a")

        # Test skip-existing
        backup_accounts[0]["refresh_token"] = "should-not-apply"
        with open(backup_file, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "accounts": backup_accounts}, f)
        agy_pool.import_pool(backup_file, skip_existing=True)
        pool = agy_pool.load_pool()["accounts"]
        acc_a = next(a for a in pool if a["email"] == "a@example.test")
        self.assertEqual(acc_a["refresh_token"], "new-refresh-a")

    def test_import_current_dedupes_by_refresh_token_without_id_token(self):
        acc = account("a")
        acc["name"] = "Custom Alias"
        acc["id_token"] = "kept-id-token"
        self.save_accounts([acc])

        def write_token(refresh, id_token=""):
            with open(agy_pool.AGY_TOKEN_FILE, "w", encoding="utf-8") as f:
                json.dump({"token": {"access_token": "fresh-tok", "refresh_token": refresh}, "id_token": id_token}, f)

        write_token("refresh-a")
        with mock.patch.object(agy_pool, "fetch_google_userinfo", return_value={}), \
                mock.patch.object(agy_pool, "query_quota", side_effect=RuntimeError("offline")):
            self.assertTrue(agy_pool.import_current())
            pool = agy_pool.load_pool()["accounts"]
            self.assertEqual(len(pool), 1)
            self.assertEqual(pool[0]["email"], "a@example.test")
            self.assertEqual(pool[0]["id_token"], "kept-id-token")
            self.assertEqual(pool[0]["name"], "Custom Alias")
            self.assertEqual(pool[0]["access_token"], "fresh-tok")

            write_token("refresh-unknown")
            self.assertFalse(agy_pool.import_current())
            self.assertEqual(len(agy_pool.load_pool()["accounts"]), 1)

        with mock.patch.object(agy_pool, "fetch_google_userinfo", return_value={"email": "b@example.test", "name": "Bob"}), \
                mock.patch.object(agy_pool, "query_quota", side_effect=RuntimeError("offline")):
            self.assertTrue(agy_pool.import_current())
            pool = agy_pool.load_pool()["accounts"]
            self.assertEqual([a["email"] for a in pool], ["a@example.test", "b@example.test"])
            self.assertEqual(pool[1]["name"], "Bob")

    def test_daemon_info_and_outdated_detection(self):
        agy_pool.ensure_dirs()
        # 1. Non-existent PID file
        if os.path.exists(agy_pool.PID_FILE):
            os.unlink(agy_pool.PID_FILE)
        self.assertIsNone(agy_pool.get_daemon_info())

        # 2. Legacy integer PID file
        my_pid = os.getpid()
        with open(agy_pool.PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(my_pid))
        info = agy_pool.get_daemon_info()
        self.assertIsNotNone(info)
        self.assertEqual(info["pid"], my_pid)
        self.assertIsNone(info["version"])

        # 3. Structured JSON PID file
        meta = {"pid": my_pid, "version": agy_pool.VERSION, "script_mtime": int(time.time()) + 1000}
        with open(agy_pool.PID_FILE, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        info = agy_pool.get_daemon_info()
        self.assertIsNotNone(info)
        self.assertEqual(info["pid"], my_pid)
        self.assertEqual(info["version"], agy_pool.VERSION)

        # 4. Outdated detection
        with mock.patch.object(agy_pool, "is_port_listening", return_value=True):
            # Same version, future script_mtime -> not outdated
            self.assertFalse(agy_pool.is_daemon_outdated())

            # Older version -> outdated
            meta["version"] = "0.1.0-alpha1"
            with open(agy_pool.PID_FILE, "w", encoding="utf-8") as f:
                json.dump(meta, f)
            self.assertTrue(agy_pool.is_daemon_outdated())

            # Outdated mtime -> outdated
            meta["version"] = agy_pool.VERSION
            meta["script_mtime"] = 100  # long past
            with open(agy_pool.PID_FILE, "w", encoding="utf-8") as f:
                json.dump(meta, f)
            self.assertTrue(agy_pool.is_daemon_outdated())

    def test_ensure_daemon_running_hot_reloads_outdated_daemon(self):
        with mock.patch.object(agy_pool, "is_daemon_running", return_value=True), \
             mock.patch.object(agy_pool, "is_daemon_outdated", return_value=True), \
             mock.patch.object(agy_pool, "get_daemon_pid", return_value=1234), \
             mock.patch.object(agy_pool, "stop_proxy_daemon") as mock_stop, \
             mock.patch.object(agy_pool, "start_proxy_daemon") as mock_start, \
             mock.patch("time.sleep"):
            agy_pool.ensure_daemon_running()
            mock_stop.assert_called_once()
            mock_start.assert_called_once_with(foreground=False)

    def test_cli_version_command(self):
        buf = io.StringIO()
        with mock.patch("sys.argv", ["agy-pool", "version"]), \
             mock.patch("sys.stdout", buf):
            agy_pool.main()
        self.assertIn(f"agy-pool {agy_pool.VERSION}", buf.getvalue())

    def test_production_pool_path_isolation_and_fail_closed_guard(self):
        """
        Regression test: Verify that all pool state operations are strictly
        redirected to isolated test paths, a sentinel file in a protected location
        remains completely untouched, and direct writes to forbidden paths raise
        RuntimeError in test mode.
        """
        with tempfile.TemporaryDirectory() as protected_dir:
            sentinel_path = os.path.join(protected_dir, "agy-pool-accounts.json")
            sentinel_payload = {"version": 1, "accounts": [{"id": "protected_account", "email": "protected@example.com"}]}
            with open(sentinel_path, "w", encoding="utf-8") as f:
                json.dump(sentinel_payload, f)
            initial_mtime = os.path.getmtime(sentinel_path)

            agy_pool.register_forbidden_path(protected_dir)

            # 1. Perform writes using the standard test harness
            self.save_accounts([account("isolated_1"), account("isolated_2")], active="isolated_1")
            agy_pool.pool_transaction(lambda p: p["accounts"].append(account("isolated_3")))

            # Verify isolated pool got updated inside self.temp.name
            pool = agy_pool.load_pool()
            self.assertEqual(len(pool["accounts"]), 3)
            self.assertEqual([a["id"] for a in pool["accounts"]], ["isolated_1", "isolated_2", "isolated_3"])
            self.assertTrue(agy_pool.POOL_CONFIG_FILE.startswith(self.temp.name))

            # Verify sentinel is 100% untouched
            with open(sentinel_path, "r", encoding="utf-8") as f:
                sentinel_after = json.load(f)
            self.assertEqual(sentinel_after, sentinel_payload)
            self.assertEqual(os.path.getmtime(sentinel_path), initial_mtime)

            # 2. Verify fail-closed guard prevents writing to protected paths
            with self.assertRaises(RuntimeError) as cm_write:
                agy_pool._atomic_json_write(sentinel_path, {"hacked": True})
            self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_write.exception))

            # Verify fail-closed guard prevents acquiring lock in protected path
            with self.assertRaises(RuntimeError) as cm_lock:
                with agy_pool._file_lock(os.path.join(protected_dir, "test.lock")):
                    pass
            self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_lock.exception))

            # Verify fail-closed guard prevents log rotation / clear on protected path
            with self.assertRaises(RuntimeError) as cm_log:
                agy_pool.rotate_log_if_needed(os.path.join(protected_dir, "test.log"), force=True)
            self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_log.exception))

            with self.assertRaises(RuntimeError) as cm_clear:
                agy_pool.clear_log(os.path.join(protected_dir, "test.log"))
            self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_clear.exception))

            # Verify fail-closed guard prevents configuring paths to protected path
            with self.assertRaises(RuntimeError) as cm_cfg:
                agy_pool.configure_paths(protected_dir)
            self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_cfg.exception))

            # Verify fail-closed guard strictly protects production GEMINI_DIR
            with self.assertRaises(RuntimeError) as cm_prod:
                agy_pool._assert_safe_write_path(
                    os.path.join(agy_pool._REAL_PRODUCTION_GEMINI_DIR, "agy-pool-accounts.json")
                )
            self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_prod.exception))

            # Verify sentinel was still never modified
            with open(sentinel_path, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), sentinel_payload)

    def test_pid_deletion_fail_closed_guard_and_path_resolution_errors(self):
        """
        Regression test: Verify that PID deletion operations (unlink, remove) are
        blocked in test mode when targeting protected directories, path normalization
        failures fail closed, temporary writes succeed, and production mode is unaffected.
        """
        with tempfile.TemporaryDirectory() as protected_dir:
            agy_pool.register_forbidden_path(protected_dir)
            protected_pid = os.path.join(protected_dir, "agy-pool.pid")
            with open(protected_pid, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid()}, f)

            # A. PID unlink is blocked in test mode when PID_FILE resolves inside a protected directory.
            with mock.patch.object(agy_pool, "PID_FILE", protected_pid):
                with self.assertRaises(RuntimeError) as cm_unlink:
                    with open(agy_pool.PID_FILE, "r", encoding="utf-8") as f:
                        raw = f.read().strip()
                    file_pid = int(json.loads(raw).get("pid", 0))
                    if file_pid == os.getpid():
                        agy_pool._assert_safe_write_path(agy_pool.PID_FILE)
                        os.unlink(agy_pool.PID_FILE)
                self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_unlink.exception))
                self.assertTrue(os.path.exists(protected_pid))

            # B. PID remove is blocked in test mode when PID_FILE resolves inside a protected directory.
            with mock.patch.object(agy_pool, "PID_FILE", protected_pid), \
                 mock.patch.object(agy_pool, "get_daemon_pid", side_effect=[99999, None]):
                with self.assertRaises(RuntimeError) as cm_remove:
                    agy_pool.stop_proxy_daemon()
                self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_remove.exception))
                self.assertTrue(os.path.exists(protected_pid))

        # C. If path normalization/resolution raises an exception while test mode is active,
        # _assert_safe_write_path() raises RuntimeError.
        with mock.patch("os.path.realpath", side_effect=OSError("disk read failure")):
            with self.assertRaises(RuntimeError) as cm_exc:
                agy_pool._assert_safe_write_path("/some/temp/path.json")
            self.assertIn("[FAIL-CLOSED TEST GUARD] Failed to resolve path safely", str(cm_exc.exception))

        # D. Existing valid temporary-state writes still succeed.
        temp_file = os.path.join(self.temp.name, "valid_temp.json")
        agy_pool._atomic_json_write(temp_file, {"valid": True})
        self.assertTrue(os.path.exists(temp_file))
        with open(temp_file, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"valid": True})
        agy_pool._assert_safe_write_path(temp_file)

        # E. Production-mode behavior remains unchanged when AGY_TEST_MODE is unset/false.
        agy_pool.set_test_mode(False)
        try:
            agy_pool._assert_safe_write_path(agy_pool._REAL_PRODUCTION_GEMINI_DIR)
            with mock.patch("os.path.realpath", side_effect=OSError("production-mode realpath error")):
                agy_pool._assert_safe_write_path("/any/path")
        finally:
            agy_pool.set_test_mode(True)

    def test_production_gemini_dir_detection_independent_of_home(self):
        """Verify production home is derived independently of mutable HOME, protecting production while allowing isolated test paths."""
        # 1. Overridden HOME does not change real production home
        with mock.patch.dict(os.environ, {"HOME": "/tmp/test-home"}):
            detected = agy_pool._detect_real_production_gemini_dir()
            self.assertFalse(detected.startswith("/tmp/test-home"))
            fake_pw = mock.Mock(pw_dir="/home/mockuser")
            with mock.patch("pwd.getpwuid", return_value=fake_pw):
                mock_detected = agy_pool._detect_real_production_gemini_dir()
                self.assertEqual(mock_detected, os.path.realpath("/home/mockuser/.gemini"))

        # Fallback when pwd is unavailable
        with mock.patch.dict(os.environ, {"HOME": "/home/fallbackuser"}, clear=False), \
             mock.patch.dict("sys.modules", {"pwd": None}):
            fallback_detected = agy_pool._detect_real_production_gemini_dir()
            self.assertTrue(fallback_detected.endswith(".gemini"))

        # 2. Isolated AGY_GEMINI_DIR remains writable in test mode
        self.assertTrue(agy_pool.is_test_mode())
        isolated_dir = os.path.join(self.temp.name, "isolated_home", ".gemini")
        os.makedirs(isolated_dir, mode=0o700, exist_ok=True)
        isolated_file = os.path.join(isolated_dir, "test.json")
        agy_pool._assert_safe_write_path(isolated_file)
        agy_pool._atomic_json_write(isolated_file, {"isolated": True})
        self.assertTrue(os.path.exists(isolated_file))

        # 3. Actual OS-user ~/.gemini remains blocked
        prod_gemini = agy_pool._REAL_PRODUCTION_GEMINI_DIR
        with self.assertRaises(RuntimeError) as cm_prod:
            agy_pool._assert_safe_write_path(prod_gemini)
        self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_prod.exception))

        with self.assertRaises(RuntimeError) as cm_prod_file:
            agy_pool._assert_safe_write_path(os.path.join(prod_gemini, "agy-pool-accounts.json"))
        self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_prod_file.exception))

        # 4. Symlink into production remains blocked
        symlink_to_prod = os.path.join(self.temp.name, "symlink_to_production")
        if os.path.exists(symlink_to_prod):
            os.unlink(symlink_to_prod)
        os.symlink(prod_gemini, symlink_to_prod)
        with self.assertRaises(RuntimeError) as cm_sym:
            agy_pool._assert_safe_write_path(os.path.join(symlink_to_prod, "accounts.json"))
        self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_sym.exception))
        with self.assertRaises(RuntimeError) as cm_sym_dir:
            agy_pool._assert_safe_write_path(symlink_to_prod)
        self.assertIn("[FAIL-CLOSED TEST GUARD]", str(cm_sym_dir.exception))

        # 5. Prefix collision such as ~/.gemini-backup is not falsely blocked
        parent_dir = os.path.dirname(prod_gemini)
        prefix_backup = os.path.join(parent_dir, ".gemini-backup")
        prefix_file = os.path.join(prefix_backup, "backup.json")
        try:
            agy_pool._assert_safe_write_path(prefix_file)
            agy_pool._assert_safe_write_path(prefix_backup)
        except RuntimeError as e:
            self.fail(f"Prefix collision was falsely blocked: {e}")

        # 6. Test cleanup can restore configure_paths() to its original isolated temporary path without RuntimeError
        temp_outer = os.path.join(self.temp.name, "outer_temp_gemini")
        temp_inner = os.path.join(self.temp.name, "inner_temp_gemini")
        agy_pool.configure_paths(temp_outer)
        self.assertEqual(agy_pool.GEMINI_DIR, temp_outer)
        agy_pool.configure_paths(temp_inner)
        self.assertEqual(agy_pool.GEMINI_DIR, temp_inner)
        agy_pool.configure_paths(temp_outer)
        self.assertEqual(agy_pool.GEMINI_DIR, temp_outer)
        agy_pool.configure_paths(os.path.join(self.temp.name, ".gemini"))

    def test_installer_and_upgrade_lifecycle(self):
        """
        Installer / upgrade gate:
        - Fresh install
        - Upgrade over existing install (idempotent, no duplicate aliases)
        - Uninstall (cleans binaries & aliases, preserves pool data)
        - Reinstall
        """
        fake_home = os.path.join(self.temp.name, "fake_home")
        os.makedirs(fake_home, exist_ok=True)
        bashrc = os.path.join(fake_home, ".bashrc")
        with open(bashrc, "w", encoding="utf-8") as f:
            f.write("# existing bashrc content\nexport FOO=bar\n")

        fake_prefix = os.path.join(fake_home, ".local")
        bin_dir = os.path.join(fake_prefix, "bin")
        os.makedirs(bin_dir, exist_ok=True)

        # Confirm fake HOME contains no native Antigravity credential file
        gemini_token_dir = os.path.join(fake_home, ".gemini", "antigravity-cli")
        self.assertFalse(os.path.exists(os.path.join(gemini_token_dir, "antigravity-oauth-token")))

        # Create dummy pool data before install
        gemini_dir = os.path.join(fake_home, ".gemini")
        os.makedirs(gemini_dir, exist_ok=True)
        pool_file = os.path.join(gemini_dir, "agy-pool-accounts.json")
        with open(pool_file, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "accounts": [{"id": "acc_keep", "email": "keep@example.com"}]}, f)

        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        fixture_dir = os.path.join(self.temp.name, "repo")
        shutil.copytree(repo_dir, fixture_dir, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
        install_script = os.path.join(fixture_dir, "install.sh")
        uninstall_script = os.path.join(fixture_dir, "uninstall.sh")

        env = dict(os.environ, HOME=fake_home, PREFIX=fake_prefix)
        # 1. Fresh install
        proc = subprocess.run(["bash", install_script], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc.returncode, 0, f"install.sh failed: {proc.stderr}")

        self.assertTrue(os.path.islink(os.path.join(bin_dir, "agy-pool")))
        self.assertTrue(os.path.islink(os.path.join(bin_dir, "agy-raw")))
        self.assertTrue(os.path.islink(os.path.join(bin_dir, "agy-orig")))

        with open(bashrc, "r", encoding="utf-8") as f:
            bashrc_content = f.read()
        self.assertIn("# >>> agy-pool integration >>>", bashrc_content)
        self.assertIn("alias agy='agy-pool run'", bashrc_content)

        # 2. Upgrade / Reinstall over existing installation (must be idempotent)
        proc_up = subprocess.run(["bash", install_script], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc_up.returncode, 0, f"install.sh upgrade failed: {proc_up.stderr}")

        with open(bashrc, "r", encoding="utf-8") as f:
            bashrc_up = f.read()
        # Ensure duplicate alias blocks are never appended
        self.assertEqual(bashrc_up.count("# >>> agy-pool integration >>>"), 1)

        # 3. Uninstall (must remove links & shell integration, but PRESERVE pool data)
        proc_un = subprocess.run(["bash", uninstall_script], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc_un.returncode, 0, f"uninstall.sh failed: {proc_un.stderr}")

        self.assertFalse(os.path.exists(os.path.join(bin_dir, "agy-pool")))
        self.assertFalse(os.path.exists(os.path.join(bin_dir, "agy-raw")))
        self.assertFalse(os.path.exists(os.path.join(bin_dir, "agy-orig")))

        with open(bashrc, "r", encoding="utf-8") as f:
            bashrc_un = f.read()
        self.assertNotIn("# >>> agy-pool integration >>>", bashrc_un)
        self.assertNotIn("alias agy='agy-pool run'", bashrc_un)
        self.assertIn("export FOO=bar", bashrc_un)

        # Pool file must be preserved
        self.assertTrue(os.path.exists(pool_file))
        with open(pool_file, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["accounts"][0]["id"], "acc_keep")

        # 4. Reinstall
        proc_re = subprocess.run(["bash", install_script], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc_re.returncode, 0, f"install.sh reinstall failed: {proc_re.stderr}")

        self.assertTrue(os.path.islink(os.path.join(bin_dir, "agy-pool")))
        self.assertTrue(os.path.islink(os.path.join(bin_dir, "agy-raw")))
        self.assertTrue(os.path.islink(os.path.join(bin_dir, "agy-orig")))

        with open(bashrc, "r", encoding="utf-8") as f:
            bashrc_re = f.read()
        self.assertEqual(bashrc_re.count("# >>> agy-pool integration >>>"), 1)
        self.assertIn("alias agy='agy-pool run'", bashrc_re)

        # Pool file must still be preserved after reinstall
        self.assertTrue(os.path.exists(pool_file))
        with open(pool_file, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["accounts"][0]["id"], "acc_keep")

    def test_display_account_name_resolution(self):
        # 1. Explicit friendly name
        self.assertEqual(agy_pool.display_account_name({"name": "Work", "id": "acc_1", "email": "user@secret.com"}), "Work")
        self.assertEqual(agy_pool.display_account_name({"name": "  Project Lead  ", "id": "acc_2"}), "Project Lead")
        # 2. Fallback to id_token JWT payload name if name is None
        jwt_payload = base64.urlsafe_b64encode(json.dumps({"name": "JWT Profile Name"}).encode()).decode().rstrip("=")
        fake_id_token = f"header.{jwt_payload}.signature"
        self.assertEqual(
            agy_pool.display_account_name({"name": None, "id": "acc_1", "email": "user@secret.com", "id_token": fake_id_token}),
            "JWT Profile Name"
        )
        # 3. Safe fallback for acc_N
        self.assertEqual(agy_pool.display_account_name({"name": None, "id": "acc_1", "email": "user@secret.com"}), "Account 1")
        self.assertEqual(agy_pool.display_account_name({"name": "", "id": "acc_42", "email": "user@secret.com"}), "Account 42")
        # 4. Generic safe fallback
        self.assertEqual(agy_pool.display_account_name({"name": None, "id": "custom_uuid", "email": "user@secret.com"}), "Account")
        self.assertEqual(agy_pool.display_account_name({}), "Account")
        self.assertEqual(agy_pool.display_account_name(None), "Account")
        self.assertEqual(agy_pool.display_account_name("invalid"), "Account")

    def test_list_accounts_privacy_and_target_filtering(self):
        acc1 = account("acc_1")
        acc1["email"] = "supersecret_alpha@example.org"
        acc1["name"] = "Production Cloud"
        acc1["gen_count"] = 12

        acc2 = account("acc_2")
        acc2["email"] = "confidential_beta@enterprise.com"
        acc2["name"] = None
        acc2["gen_count"] = 7

        self.save_accounts([acc1, acc2], active="acc_1")

        # Full listing
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), \
             mock.patch.object(agy_pool, "get_daemon_pid", return_value=None), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts()
        output = buf.getvalue()

        self.assertIn("[1] Production Cloud", output)
        self.assertIn("[2] Account 2", output)
        self.assertNotIn("supersecret_alpha@example.org", output)
        self.assertNotIn("supersecret_alpha", output)
        self.assertNotIn("confidential_beta@enterprise.com", output)
        self.assertNotIn("confidential_beta", output)

        # Filtered by target index
        buf_idx = io.StringIO()
        with mock.patch("sys.stdout", buf_idx), \
             mock.patch.object(agy_pool, "get_daemon_pid", return_value=None), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts("1")
        out_idx = buf_idx.getvalue()
        self.assertIn("[1] Production Cloud", out_idx)
        self.assertNotIn("Account 2", out_idx)
        self.assertNotIn("supersecret_alpha", out_idx)

        # Filtered by email target input (matching succeeds, but email is NEVER echoed in output)
        buf_email = io.StringIO()
        with mock.patch("sys.stdout", buf_email), \
             mock.patch.object(agy_pool, "get_daemon_pid", return_value=None), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts("confidential_beta@enterprise.com")
        out_email = buf_email.getvalue()
        self.assertIn("Account 2", out_email)
        self.assertNotIn("Production Cloud", out_email)
        self.assertNotIn("confidential_beta@enterprise.com", out_email)
        self.assertNotIn("confidential_beta", out_email)

        # Filtered by friendly name target input
        buf_name = io.StringIO()
        with mock.patch("sys.stdout", buf_name), \
             mock.patch.object(agy_pool, "get_daemon_pid", return_value=None), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts("Production Cloud")
        out_name = buf_name.getvalue()
        self.assertIn("[1] Production Cloud", out_name)
        self.assertNotIn("Account 2", out_name)
        self.assertNotIn("supersecret_alpha", out_name)

    def test_account_management_privacy_with_real_email_targets(self):
        acc1 = account("acc_1")
        acc1["email"] = "alice_dev@corp.internal"
        acc1["name"] = None

        acc2 = account("acc_2")
        acc2["email"] = "bob_ops@corp.internal"
        acc2["name"] = "Operations Lead"

        self.save_accounts([acc1, acc2], active="acc_1")

        # switch using real email target
        buf_sw = io.StringIO()
        with mock.patch("sys.stdout", buf_sw), mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.switch_account("bob_ops@corp.internal")
        out_sw = buf_sw.getvalue()
        self.assertIn("Operations Lead", out_sw)
        self.assertNotIn("bob_ops@corp.internal", out_sw)
        self.assertNotIn("bob_ops", out_sw)
        self.assertEqual(agy_pool.load_pool()["active_account_id"], "acc_2")

        # switch using friendly name
        buf_sw_name = io.StringIO()
        with mock.patch("sys.stdout", buf_sw_name), mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.switch_account("Operations Lead")
        out_sw_name = buf_sw_name.getvalue()
        self.assertIn("Operations Lead", out_sw_name)
        self.assertNotIn("bob_ops", out_sw_name)

        # remove using real email target
        buf_rm = io.StringIO()
        with mock.patch("sys.stdout", buf_rm):
            agy_pool.remove_account("alice_dev@corp.internal")
        out_rm = buf_rm.getvalue()
        self.assertIn("Account 1", out_rm)
        self.assertNotIn("alice_dev@corp.internal", out_rm)
        self.assertNotIn("alice_dev", out_rm)
        pool = agy_pool.load_pool()
        self.assertEqual(len(pool["accounts"]), 1)
        self.assertEqual(pool["accounts"][0]["name"], "Operations Lead")

        # remove using friendly name
        buf_rm_name = io.StringIO()
        with mock.patch("sys.stdout", buf_rm_name):
            agy_pool.remove_account("Operations Lead")
        out_rm_name = buf_rm_name.getvalue()
        self.assertIn("Operations Lead", out_rm_name)
        self.assertNotIn("bob_ops", out_rm_name)
        self.assertEqual(len(agy_pool.load_pool()["accounts"]), 0)

    def test_uncommitted_transport_error_predicates(self):
        # Provably uncommitted failures
        self.assertTrue(agy_pool._is_uncommitted_transport_error(
            urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))))
        self.assertTrue(agy_pool._is_uncommitted_transport_error(
            urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))))
        self.assertTrue(agy_pool._is_uncommitted_transport_error(
            urllib.error.URLError(ssl.SSLError("TLS handshake failed"))))
        self.assertTrue(agy_pool._is_uncommitted_transport_error(
            urllib.error.URLError(OSError(errno.ENETUNREACH, "Network is unreachable"))))
        self.assertTrue(agy_pool._is_uncommitted_transport_error(
            urllib.error.URLError(OSError(errno.EHOSTUNREACH, "No route to host"))))
        self.assertTrue(agy_pool._is_uncommitted_transport_error(
            ConnectionRefusedError(111, "Connection refused")))
        self.assertTrue(agy_pool._is_uncommitted_transport_error(
            socket.gaierror(-2, "Name or service not known")))
        self.assertTrue(agy_pool._is_uncommitted_transport_error(
            ssl.SSLError("TLS handshake failed")))

        # Ambiguous failures (must NOT qualify as uncommitted)
        self.assertFalse(agy_pool._is_uncommitted_transport_error(
            socket.timeout("timed out")))
        self.assertFalse(agy_pool._is_uncommitted_transport_error(
            TimeoutError("timed out")))
        self.assertFalse(agy_pool._is_uncommitted_transport_error(
            urllib.error.URLError(socket.timeout("timed out"))))
        self.assertFalse(agy_pool._is_uncommitted_transport_error(
            http.client.RemoteDisconnected("Remote end closed connection without response")))
        self.assertFalse(agy_pool._is_uncommitted_transport_error(
            ConnectionResetError("Connection reset by peer")))
        self.assertFalse(agy_pool._is_uncommitted_transport_error(
            http.client.IncompleteRead(b"", 100)))
        self.assertFalse(agy_pool._is_uncommitted_transport_error(
            http.client.BadStatusLine("???")))
        self.assertFalse(agy_pool._is_uncommitted_transport_error(
            urllib.error.HTTPError("http://example.test", 403, "Forbidden", {}, None)))

    def test_uncommitted_transport_failure_fails_over_transparently(self):
        """
        When candidate A encounters a provably uncommitted transport failure,
        the proxy transparently fails over to candidate B and succeeds.
        """
        self.save_accounts([account("a"), account("b")])
        proxy = self.start_server(agy_pool.SmartProxyHandler)
        calls = []

        class DummyResponse:
            status = 200
            def __init__(self, body=b'{"result": "success_b"}'):
                self.headers = email.message.Message()
                self.headers["Content-Type"] = "application/json"
                self._body = io.BytesIO(body)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self, size=-1):
                return self._body.read(size)
            def read1(self, size=-1):
                return self._body.read(size)

        def urlopen_mock(req, *args, **kwargs):
            auth = req.get_header("Authorization")
            calls.append(auth)
            if "token-a" in auth:
                raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
            return DummyResponse()

        with mock.patch.object(agy_pool.urllib.request, "urlopen", urlopen_mock):
            status, body, _ = self.request(proxy, "/v1internal:generateContent")

        self.assertEqual(status, 200)
        self.assertIn(b"success_b", body)
        self.assertEqual(calls, ["Bearer token-a", "Bearer token-b"])

        # Account A recorded transport error but was NOT locked out as auth error
        pool = agy_pool.load_pool()
        acc_a = next(a for a in pool["accounts"] if a["id"] == "a")
        acc_b = next(a for a in pool["accounts"] if a["id"] == "b")
        self.assertEqual(acc_a.get("error_count"), 1)
        self.assertIsNone(acc_a.get("status"))
        self.assertIsNone(acc_a.get("rate_limited_until"))
        self.assertEqual(acc_b.get("gen_count"), 1)

    def test_all_accounts_uncommitted_transport_failure_returns_503(self):
        """
        When all candidate accounts fail with uncommitted transport failures,
        the proxy returns 503 indicating all accounts exhausted/unavailable.
        """
        self.save_accounts([account("a"), account("b")])
        proxy = self.start_server(agy_pool.SmartProxyHandler)
        calls = []

        def urlopen_mock(req, *args, **kwargs):
            calls.append(req.get_header("Authorization"))
            raise urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))

        with mock.patch.object(agy_pool.urllib.request, "urlopen", urlopen_mock):
            status, body, _ = self.request(proxy, "/v1internal:generateContent")

        self.assertEqual(status, 503)
        self.assertIn(b"All accounts in pool exhausted or unavailable", body)
        self.assertEqual(len(calls), 2)

    def test_ambiguous_generation_failure_preserves_no_replay_remote_disconnected(self):
        """
        When a generation request fails with RemoteDisconnected (upstream closed after sending),
        the failure is ambiguous: proxy must NOT replay to candidate B, preserving no-replay semantics.
        """
        self.save_accounts([account("a"), account("b")])
        proxy = self.start_server(agy_pool.SmartProxyHandler)
        calls = []

        def urlopen_mock(req, *args, **kwargs):
            calls.append(req.get_header("Authorization"))
            raise http.client.RemoteDisconnected("Remote end closed connection without response")

        with mock.patch.object(agy_pool.urllib.request, "urlopen", urlopen_mock):
            status, _, _ = self.request(proxy, "/v1internal:streamGenerateContent")

        self.assertEqual(status, 502)
        # Only account A was called; account B was never called
        self.assertEqual(calls, ["Bearer token-a"])

    def test_uncommitted_token_refresh_error_does_not_set_auth_error_status(self):
        """
        When token refresh fails with an uncommitted transport error (e.g. DNS failure),
        the account is NOT marked with status='auth_error' and proxy fails over to next account.
        """
        self.save_accounts([account("a"), account("b")])
        proxy = self.start_server(agy_pool.SmartProxyHandler)

        def refresh_mock(acc):
            if acc["id"] == "a":
                raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
            return "token-b"

        class DummyResponse:
            status = 200
            def __init__(self, body=b'{"ok": true}'):
                self.headers = email.message.Message()
                self.headers["Content-Type"] = "application/json"
                self._body = io.BytesIO(body)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self, size=-1):
                return self._body.read(size)
            def read1(self, size=-1):
                return self._body.read(size)

        with mock.patch.object(agy_pool, "refresh_token", refresh_mock), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=lambda *args, **kwargs: DummyResponse()):
            status, body, _ = self.request(proxy, "/v1internal:generateContent")

        self.assertEqual(status, 200)
        self.assertIn(b"ok", body)

        pool = agy_pool.load_pool()
        acc_a = next(a for a in pool["accounts"] if a["id"] == "a")
        self.assertNotEqual(acc_a.get("status"), "auth_error")
        self.assertIsNone(acc_a.get("rate_limited_until"))

    def test_strategy_least_used_and_round_robin_selection(self):
        acc1 = account("a")
        acc1["gen_count"] = 10
        acc1["last_used_at"] = 1000
        acc1["last_quota"] = {"remaining_fraction": 1.0}

        acc2 = account("b")
        acc2["gen_count"] = 2
        acc2["last_used_at"] = 2000
        acc2["last_quota"] = {"remaining_fraction": 0.5}

        # 1. least_used strategy: b has gen_count=2, a has 10 -> b selected first despite lower quota
        self.save_accounts([acc1, acc2])
        agy_pool.pool_transaction(lambda p: p.update(strategy="least_used"))
        scenario = Scenario({"token-b": [(200, b"ok-b", {})]})
        proxy = self.start_proxy(scenario)
        status, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual((status, body), (200, b"ok-b"))
        self.assertEqual(scenario.calls[0][0], "token-b")

        # 2. round_robin strategy: cursor starts at None, a selected first
        self.save_accounts([acc1, acc2])
        agy_pool.pool_transaction(lambda p: p.update(strategy="round_robin"))
        scenario2 = Scenario({"token-a": [(200, b"ok-a", {})]})
        proxy2 = self.start_proxy(scenario2)
        status, body, _ = self.request(proxy2, "/v1internal:streamGenerateContent")
        self.assertEqual((status, body), (200, b"ok-a"))
        self.assertEqual(scenario2.calls[0][0], "token-a")

    def test_round_robin_rotation_and_cursor_advancement(self):
        acc1 = account("a")
        acc2 = account("b")
        acc3 = account("c")
        self.save_accounts([acc1, acc2, acc3])
        agy_pool.pool_transaction(lambda p: p.update(strategy="round_robin"))

        # Candidate order does not advance cursor
        pool = agy_pool.load_pool()
        ordered = agy_pool.order_candidates(pool["accounts"], strategy="round_robin", pool=pool)
        self.assertEqual([a["id"] for a in ordered], ["a", "b", "c"])
        self.assertIsNone(agy_pool.load_pool().get("round_robin_last_account_id"))

        # Request 1 dispatches to A
        scenario = Scenario({
            "token-a": [(200, b"res-a", {}), (200, b"res-a", {}), (200, b"res-a", {})],
            "token-b": [(200, b"res-b", {})],
            "token-c": [(200, b"res-c", {}), (200, b"res-c", {})],
            "token-d": [(200, b"res-d", {})],
        })
        proxy = self.start_proxy(scenario)
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(body, b"res-a")
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "a")

        # Request 2 dispatches to B
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(body, b"res-b")
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "b")

        # Request 3 dispatches to C
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(body, b"res-c")
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "c")

        # Request 4 wraps around to A
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(body, b"res-a")
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "a")

        # Put account B in cooldown; next request should skip B and dispatch to C
        agy_pool.pool_transaction(lambda p: [a.update(rate_limited_until=time.time() + 300) for a in p["accounts"] if a["id"] == "b"])
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(body, b"res-c")
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "c")

        # Delete account C; cursor was on C; fallback cleanly picks next available (A)
        agy_pool.pool_transaction(lambda p: p.update(accounts=[a for a in p["accounts"] if a["id"] != "c"]))
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(body, b"res-a")

        # Add account D; it joins rotation
        acc4 = account("d")
        agy_pool.pool_transaction(lambda p: p["accounts"].append(acc4))
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(body, b"res-d")
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "d")

    def test_strategy_legacy_pool_and_tie_breaking(self):
        # Legacy pool missing "strategy" field
        self.save_accounts([account("a")])
        agy_pool.pool_transaction(lambda p: p.pop("strategy", None))
        pool = agy_pool.load_pool()
        self.assertNotIn("strategy", pool)

        # Default query returns max_quota
        self.assertEqual(pool.get("strategy", "max_quota"), "max_quota")

        # order_candidates defaults to max_quota
        acc1 = account("a")
        acc1["last_quota"] = {"remaining_fraction": 0.5}
        acc2 = account("b")
        acc2["last_quota"] = {"remaining_fraction": 0.9}
        ordered = agy_pool.order_candidates([acc1, acc2], pool=pool)
        self.assertEqual([x["id"] for x in ordered], ["b", "a"])

        # least_used tie-breaking: equal hits -> highest quota first -> stable ID
        acc1 = account("a")
        acc1["gen_count"] = 5
        acc1["last_quota"] = {"remaining_fraction": 0.50}
        acc2 = account("b")
        acc2["gen_count"] = 5
        acc2["last_quota"] = {"remaining_fraction": 0.80}
        acc3 = account("c")
        acc3["gen_count"] = 5
        acc3["last_quota"] = {"remaining_fraction": 0.80}

        ordered_lu = agy_pool.order_candidates([acc1, acc2, acc3], strategy="least_used")
        # acc2 and acc3 have higher quota (0.80) than acc1 (0.50). Between acc2 and acc3, 'b' < 'c'
        self.assertEqual([x["id"] for x in ordered_lu], ["b", "c", "a"])

    def test_max_quota_fallback_preserves_raw_order(self):
        now = time.time()
        cd1 = account("cd_later")
        cd1["rate_limited_until"] = now + 500
        cd2 = account("cd_sooner")
        cd2["rate_limited_until"] = now + 10

        res1 = account("z_restricted")
        res1["status"] = "validation_required"
        res2 = account("a_restricted")
        res2["status"] = "auth_error"

        # Under max_quota, fallback ordering must preserve exact input order (pre-alpha9 stable sort)
        ordered = agy_pool.order_candidates([cd1, cd2, res1, res2], strategy="max_quota", now=now)
        self.assertEqual([a["id"] for a in ordered], ["cd_later", "cd_sooner", "z_restricted", "a_restricted"])

    def test_round_robin_concurrent_selection_prevents_duplicate_account(self):
        acc1 = account("a")
        acc2 = account("b")
        acc3 = account("c")
        self.save_accounts([acc1, acc2, acc3])
        agy_pool.pool_transaction(lambda p: p.update(strategy="round_robin", round_robin_last_account_id="a"))

        # Upstream coordination: hold both upstream handlers until both have arrived
        barrier = threading.Barrier(2)
        received_tokens = []
        tokens_lock = threading.Lock()

        def make_upstream_handler(token_name):
            def handler(req_handler):
                with tokens_lock:
                    received_tokens.append(token_name)
                barrier.wait(timeout=5)
                req_handler.send_response(200)
                req_handler.send_header("Content-Type", "text/event-stream")
                req_handler.send_header("Connection", "close")
                req_handler.end_headers()
                req_handler.wfile.write(b"data: ok\n\n")
            return handler

        scenario = Scenario({
            "token-b": [make_upstream_handler("token-b")],
            "token-c": [make_upstream_handler("token-c")],
        })
        proxy = self.start_proxy(scenario)

        results = []
        def send_request():
            st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
            results.append((st, body))

        t1 = threading.Thread(target=send_request)
        t2 = threading.Thread(target=send_request)
        t1.start()
        t2.start()
        t1.join(timeout=6)
        t2.join(timeout=6)

        self.assertEqual(len(results), 2)
        self.assertTrue(all(st == 200 for st, _ in results))

        # Both concurrent requests must have selected distinct accounts: {token-b, token-c}
        self.assertEqual(len(received_tokens), 2)
        self.assertEqual(set(received_tokens), {"token-b", "token-c"})
        # Persisted cursor must be 'c'
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "c")

    def test_round_robin_out_of_order_completion_preserves_cursor(self):
        acc1 = account("a")
        acc2 = account("b")
        acc3 = account("c")
        self.save_accounts([acc1, acc2, acc3])
        agy_pool.pool_transaction(lambda p: p.update(strategy="round_robin", round_robin_last_account_id="a"))

        # Request 1 (reserving B) will be held until Request 2 (reserving C) has completely finished
        b_arrived = threading.Event()
        b_can_finish = threading.Event()

        def b_handler(req_handler):
            b_arrived.set()
            b_can_finish.wait(timeout=5)
            req_handler.send_response(200)
            req_handler.send_header("Content-Length", "4")
            req_handler.send_header("Connection", "close")
            req_handler.end_headers()
            req_handler.wfile.write(b"ok-b")

        scenario = Scenario({
            "token-b": [b_handler],
            "token-c": [(200, b"ok-c", {})],
        })
        proxy = self.start_proxy(scenario)

        results = {}
        def run_req1():
            st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
            results["req1"] = (st, body)

        t1 = threading.Thread(target=run_req1)
        t1.start()

        # Wait until Request 1 has reserved B and arrived at upstream
        self.assertTrue(b_arrived.wait(timeout=5))
        # Cursor is now B
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "b")

        # Now execute Request 2 synchronously. It reserves C, dispatches C, and finishes!
        st2, body2, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual((st2, body2), (200, b"ok-c"))
        # Request 2 completed, cursor is C
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "c")

        # Now allow Request 1 (which reserved B) to finish later
        b_can_finish.set()
        t1.join(timeout=5)
        self.assertEqual(results["req1"], (200, b"ok-b"))

        # Late completion of B must NOT move cursor backward to B; cursor remains C
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "c")

    def test_round_robin_failure_does_not_rollback_cursor(self):
        acc1 = account("a")
        acc2 = account("b")
        acc3 = account("c")
        self.save_accounts([acc1, acc2, acc3])
        agy_pool.pool_transaction(lambda p: p.update(strategy="round_robin", round_robin_last_account_id="a"))

        # B returns 500 (non-failover error)
        scenario = Scenario({
            "token-b": [(500, b"internal server error", {})],
            "token-c": [(200, b"ok-c", {})],
        })
        proxy = self.start_proxy(scenario)

        # Request 1 reserves B; upstream returns 500
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(st, 500)
        self.assertEqual(body, b"internal server error")

        # Cursor must NOT rollback to A; it remains B
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "b")

        # Next independent RR request starts after B and chooses C
        st2, body2, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(st2, 200)
        self.assertEqual(body2, b"ok-c")
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "c")

    def test_strategy_isolation_non_rr_does_not_mutate_rr_cursor(self):
        acc1 = account("a")
        acc1["last_quota"] = {"remaining_fraction": 0.9}
        acc2 = account("b")
        acc2["last_quota"] = {"remaining_fraction": 0.5}
        self.save_accounts([acc1, acc2])
        # Set an existing round_robin_last_account_id
        agy_pool.pool_transaction(lambda p: p.update(strategy="max_quota", round_robin_last_account_id="existing_cursor"))

        scenario = Scenario({
            "token-a": [(200, b"res-a", {})],
            "token-b": [(200, b"res-b", {})],
        })
        proxy = self.start_proxy(scenario)

        # 1. max_quota dispatches to highest quota (a)
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(st, 200)
        # Cursor must NOT be overwritten by max_quota
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "existing_cursor")

        # 2. Switch to least_used
        agy_pool.pool_transaction(lambda p: p.update(strategy="least_used"))
        st, body, _ = self.request(proxy, "/v1internal:streamGenerateContent")
        self.assertEqual(st, 200)
        # Cursor must NOT be overwritten by least_used
        self.assertEqual(agy_pool.load_pool().get("round_robin_last_account_id"), "existing_cursor")

    def test_unknown_quota_does_not_beat_known_capacity(self):
        now = time.time()
        known = account("known")
        known["last_quota"] = {
            "gemini_5h": {"fraction": 0.70, "reset_time": now + 3600},
            "gemini_weekly": {"fraction": 0.70, "reset_time": now + 86400},
        }
        unknown = account("unknown")
        unknown["last_quota"] = {}
        ordered = agy_pool.order_candidates([unknown, known], now=now)
        self.assertEqual([a["id"] for a in ordered], ["known", "unknown"])
        self.assertEqual(agy_pool.compute_capacity_state(unknown)["known_window_count"], 0)

    def test_known_full_quota_is_distinct_from_unknown(self):
        full = account("full")
        full["last_quota"] = {
            "gemini_5h": {"fraction": 1.0},
            "gemini_weekly": {"fraction": 1.0},
        }
        unknown = account("unknown")
        unknown["last_quota"] = {}
        state = agy_pool.compute_capacity_state(full)
        self.assertEqual(state["known_window_count"], 2)
        self.assertEqual(agy_pool.compute_capacity_state(unknown)["known_window_count"], 0)

    def test_fallback_5h_refresh_preserves_cached_weekly(self):
        account_data = account("partial")
        account_data["last_quota"] = {
            "gemini_5h": {"fraction": 0.60, "reset_time": "old-5h"},
            "gemini_weekly": {"fraction": 0.20, "reset_time": "old-weekly"},
        }
        fallback = mock.MagicMock()
        fallback.__enter__.return_value = fallback
        fallback.read.return_value = json.dumps({
            "models": {"gemini-3.8-flash-high": {"quotaInfo": {"remainingFraction": 0.80, "resetTime": "new-5h"}}}
        }).encode()
        primary_error = urllib.error.HTTPError("https://quota", 500, "error", {}, io.BytesIO(b"temporary"))
        with mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=[primary_error, fallback]), mock.patch.object(agy_pool, "refresh_token", return_value="token"):
            result = agy_pool.query_quota(account_data)
        self.assertEqual(result["gemini_5h"]["fraction"], 0.80)
        self.assertEqual(result["gemini_weekly"]["fraction"], 0.20)

    def test_partial_quota_merge_preserves_cached_weekly(self):
        account_data = account("partial")
        account_data["last_quota"] = {
            "gemini_5h": {"fraction": 0.60, "reset_time": "old-5h"},
            "gemini_weekly": {"fraction": 0.20, "reset_time": "old-weekly"},
        }
        merged = agy_pool._cached_quota_state(account_data["last_quota"])
        merged["gemini_5h"] = {"fraction": 0.80, "reset_time": "new-5h"}
        agy_pool._recompute_compat_quota(merged)
        self.assertEqual(merged["gemini_5h"]["fraction"], 0.80)
        self.assertEqual(merged["gemini_weekly"]["fraction"], 0.20)

    def test_partial_quota_without_cached_weekly_stays_unknown(self):
        merged = agy_pool._cached_quota_state({})
        merged["gemini_5h"] = {"fraction": 0.80, "reset_time": None}
        agy_pool._recompute_compat_quota(merged)
        self.assertNotIn("gemini_weekly", merged)
        self.assertEqual(merged["remaining_fraction"], 0.80)

    def test_complete_quota_refresh_failure_does_not_replace_cache(self):
        account_data = account("cached")
        cached = {"gemini_5h": {"fraction": 0.40}, "gemini_weekly": {"fraction": 0.30}}
        account_data["last_quota"] = cached
        with mock.patch.object(agy_pool, "refresh_token", return_value="token"), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                agy_pool.query_quota(account_data)
        self.assertEqual(account_data["last_quota"], cached)

    def test_validation_and_auth_are_known_unavailable(self):
        account_data = account("restricted")
        state = agy_pool.compute_capacity_state(account_data)
        self.assertFalse(state["is_depleted"])
        account_data["last_quota"] = {
            "gemini_5h": {"fraction": 0.0}, "gemini_weekly": {"fraction": 0.0}
        }
        self.assertTrue(agy_pool.compute_capacity_state(account_data)["is_depleted"])

    def test_legacy_remaining_fraction_is_supported(self):
        state = agy_pool.compute_capacity_state({"last_quota": {"remaining_fraction": 0.4}})
        self.assertEqual(state["known_window_count"], 1)
        self.assertEqual(state["q5"], 0.4)
        self.assertEqual(state["q7"], 0.4)

    def test_unknown_quota_cli_display_is_not_full(self):
        self.assertIn("N/A", agy_pool.render_progress_bar(None))
        self.assertNotIn("100.0%", agy_pool.render_progress_bar(None))

    def test_compute_capacity_state_math_and_fallbacks(self):
        now = 1726400000.0

        # Positive pace (surplus: 60% remaining with 30m left in 5h window)
        acc_surplus = {
            "last_quota": {
                "gemini_5h": {"fraction": 0.60, "reset_time": now + 1800},
                "gemini_weekly": {"fraction": 0.70, "reset_time": now + 10800},
            }
        }
        cap = agy_pool.compute_capacity_state(acc_surplus, now=now)
        # r5 = 1800 / 18000 = 0.10 -> pace5 = 0.60 - 0.10 = 0.50
        self.assertAlmostEqual(cap["pace5"], 0.50, places=4)
        self.assertAlmostEqual(cap["pace7"], 0.70 - (10800 / 604800.0), places=4)
        self.assertAlmostEqual(cap["worst_pace"], 0.50, places=4)
        self.assertFalse(cap["is_depleted"])

        # Clamping: future reset beyond window clamped to r=1.0
        acc_clamped = {
            "last_quota": {
                "gemini_5h": {"fraction": 0.90, "reset_time": now + 36000},  # 10h > 5h
                "gemini_weekly": {"fraction": 0.90, "reset_time": now + 1000000},  # > 7d
            }
        }
        cap_c = agy_pool.compute_capacity_state(acc_clamped, now=now)
        self.assertEqual(cap_c["r5"], 1.0)
        self.assertEqual(cap_c["r7"], 1.0)
        self.assertAlmostEqual(cap_c["pace5"], -0.10, places=4)
        self.assertAlmostEqual(cap_c["pace7"], -0.10, places=4)

        # Past/stale reset time (t <= 0) falls back to r=1.0
        acc_stale = {
            "last_quota": {
                "gemini_5h": {"fraction": 0.80, "reset_time": now - 100},
                "gemini_weekly": {"fraction": 0.80, "reset_time": now},
            }
        }
        cap_s = agy_pool.compute_capacity_state(acc_stale, now=now)
        self.assertEqual(cap_s["r5"], 1.0)
        self.assertEqual(cap_s["r7"], 1.0)
        self.assertAlmostEqual(cap_s["worst_pace"], -0.20, places=4)

        # Missing reset time falls back to r=1.0
        acc_missing = {"last_quota": {"remaining_fraction": 0.75}}
        cap_m = agy_pool.compute_capacity_state(acc_missing, now=now)
        self.assertEqual(cap_m["r5"], 1.0)
        self.assertEqual(cap_m["r7"], 1.0)
        self.assertAlmostEqual(cap_m["worst_pace"], -0.25, places=4)

        # Hard quota floor: min(q5, q7) <= 0.005 marks is_depleted = True
        acc_depleted = {
            "last_quota": {
                "gemini_5h": {"fraction": 0.003, "reset_time": now + 60},
                "gemini_weekly": {"fraction": 0.90, "reset_time": now + 86400},
            }
        }
        cap_d = agy_pool.compute_capacity_state(acc_depleted, now=now)
        self.assertTrue(cap_d["is_depleted"])
        self.assertAlmostEqual(cap_d["raw_floor"], 0.003, places=4)

    def test_max_quota_reset_aware_scenarios(self):
        now = 1726400000.0

        # Scenario A: Misleading high raw quota vs moderate quota resetting soon
        # Account A: 90% (5h away), 90% (7d away) -> worst pace -0.10
        # Account B: 60% (30m away), 70% (3h away) -> worst pace +0.50
        acc_a = account("acc_a")
        acc_a["last_quota"] = {
            "gemini_5h": {"fraction": 0.90, "reset_time": now + 18000},
            "gemini_weekly": {"fraction": 0.90, "reset_time": now + 604800},
        }
        acc_b = account("acc_b")
        acc_b["last_quota"] = {
            "gemini_5h": {"fraction": 0.60, "reset_time": now + 1800},
            "gemini_weekly": {"fraction": 0.70, "reset_time": now + 10800},
        }
        ordered = agy_pool.order_candidates([acc_a, acc_b], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_b", "acc_a"])

        # Scenario B: Weekly bottleneck protection
        # Account A: 80% 5h (1h away), 10% weekly (6d away) -> worst pace ≈ -0.757
        # Account B: 50% 5h (2.5h away), 50% weekly (3.5d away) -> worst pace 0.0
        acc_a["last_quota"] = {
            "gemini_5h": {"fraction": 0.80, "reset_time": now + 3600},
            "gemini_weekly": {"fraction": 0.10, "reset_time": now + (6 * 86400)},
        }
        acc_b["last_quota"] = {
            "gemini_5h": {"fraction": 0.50, "reset_time": now + 9000},
            "gemini_weekly": {"fraction": 0.50, "reset_time": now + (3.5 * 86400)},
        }
        ordered = agy_pool.order_candidates([acc_a, acc_b], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_b", "acc_a"])

        # Scenario C: 5-Hour bottleneck protection
        # Account A: 15% 5h (4.5h away), 85% weekly (1d away) -> worst pace -0.75
        # Account B: 40% 5h (2h away), 40% weekly (2d away) -> worst pace 0.0
        acc_a["last_quota"] = {
            "gemini_5h": {"fraction": 0.15, "reset_time": now + 16200},
            "gemini_weekly": {"fraction": 0.85, "reset_time": now + 86400},
        }
        acc_b["last_quota"] = {
            "gemini_5h": {"fraction": 0.40, "reset_time": now + 7200},
            "gemini_weekly": {"fraction": 0.40, "reset_time": now + (2 * 86400)},
        }
        ordered = agy_pool.order_candidates([acc_a, acc_b], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_b", "acc_a"])

        # Scenario D: Hard depletion floor overrides pace score
        # Account A: 0.2% quota resetting in 1 minute (depleted)
        # Account B: 20% quota resetting in 4 hours (healthy eligible)
        acc_a["last_quota"] = {
            "gemini_5h": {"fraction": 0.002, "reset_time": now + 60},
            "gemini_weekly": {"fraction": 0.80, "reset_time": now + 86400},
        }
        acc_b["last_quota"] = {
            "gemini_5h": {"fraction": 0.20, "reset_time": now + 14400},
            "gemini_weekly": {"fraction": 0.20, "reset_time": now + (5 * 86400)},
        }
        ordered = agy_pool.order_candidates([acc_a, acc_b], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_b", "acc_a"])

        # Scenario E: Missing reset time fallback
        # Account A has 80% with no reset (worst_pace = -0.20)
        # Account B has 70% with reset in 1h 5h and 1d weekly (worst_pace = +0.50)
        acc_a["last_quota"] = {"remaining_fraction": 0.80}
        acc_b["last_quota"] = {
            "gemini_5h": {"fraction": 0.70, "reset_time": now + 3600},
            "gemini_weekly": {"fraction": 0.70, "reset_time": now + 86400},
        }
        ordered = agy_pool.order_candidates([acc_a, acc_b], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_b", "acc_a"])

        # Both missing reset: raw quota ranking preserved
        acc_b["last_quota"] = {"remaining_fraction": 0.70}
        ordered = agy_pool.order_candidates([acc_a, acc_b], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_a", "acc_b"])

        # Scenario F: Stable exact tie
        acc_1 = account("acc_1")
        acc_1["last_quota"] = {"remaining_fraction": 0.80}
        acc_2 = account("acc_2")
        acc_2["last_quota"] = {"remaining_fraction": 0.80}
        ordered = agy_pool.order_candidates([acc_1, acc_2], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_1", "acc_2"])

    def test_least_used_reset_aware_tie_breaking(self):
        now = 1726400000.0
        # Hits is primary: lower hits account always selected first
        acc_few_hits = account("few_hits")
        acc_few_hits["gen_count"] = 1
        acc_few_hits["last_quota"] = {
            "gemini_5h": {"fraction": 0.20, "reset_time": now + 14400},
            "gemini_weekly": {"fraction": 0.20, "reset_time": now + 400000},
        }
        acc_many_hits = account("many_hits")
        acc_many_hits["gen_count"] = 10
        acc_many_hits["last_quota"] = {
            "gemini_5h": {"fraction": 0.90, "reset_time": now + 1800},
            "gemini_weekly": {"fraction": 0.90, "reset_time": now + 10800},
        }
        ordered = agy_pool.order_candidates([acc_many_hits, acc_few_hits], strategy="least_used", now=now)
        self.assertEqual([x["id"] for x in ordered], ["few_hits", "many_hits"])

        # Equal hits: reset-aware capacity pace tie-breaks
        acc_low_cap = account("low_cap")
        acc_low_cap["gen_count"] = 3
        acc_low_cap["last_quota"] = {
            "gemini_5h": {"fraction": 0.30, "reset_time": now + 14400},  # worst_pace = 0.30 - 0.80 = -0.50
            "gemini_weekly": {"fraction": 0.80, "reset_time": now + 86400},
        }
        acc_high_cap = account("high_cap")
        acc_high_cap["gen_count"] = 3
        acc_high_cap["last_quota"] = {
            "gemini_5h": {"fraction": 0.60, "reset_time": now + 1800},   # worst_pace = 0.60 - 0.10 = +0.50
            "gemini_weekly": {"fraction": 0.80, "reset_time": now + 86400},
        }
        ordered = agy_pool.order_candidates([acc_low_cap, acc_high_cap], strategy="least_used", now=now)
        self.assertEqual([x["id"] for x in ordered], ["high_cap", "low_cap"])

    def test_max_quota_full_precision_beats_hits(self):
        now = 1726400000.0
        # A: worst_pace = 0.014, hits = 100
        # B: worst_pace = 0.011, hits = 0
        # 5h window: W5 = 18000s, reset at now + 9000 (r5 = 0.5)
        # weekly window: W7 = 604800s, reset at now + 302400 (r7 = 0.5)
        acc_a = account("acc_a")
        acc_a["gen_count"] = 100
        acc_a["last_quota"] = {
            "gemini_5h": {"fraction": 0.514, "reset_time": now + 9000},
            "gemini_weekly": {"fraction": 0.514, "reset_time": now + 302400},
        }
        acc_b = account("acc_b")
        acc_b["gen_count"] = 0
        acc_b["last_quota"] = {
            "gemini_5h": {"fraction": 0.511, "reset_time": now + 9000},
            "gemini_weekly": {"fraction": 0.511, "reset_time": now + 302400},
        }
        # A has worst_pace 0.014 > B's 0.011; full precision must not round to 0.01 and let Hits decide
        ordered = agy_pool.order_candidates([acc_b, acc_a], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_a", "acc_b"])

    def test_max_quota_total_pace_beats_hits(self):
        now = 1726400000.0
        # A: worst_pace = 0.10, total_pace = 0.40, hits = 100
        # B: worst_pace = 0.10, total_pace = 0.20, hits = 0
        acc_a = account("acc_a")
        acc_a["gen_count"] = 100
        acc_a["last_quota"] = {
            "gemini_5h": {"fraction": 0.60, "reset_time": now + 9000},       # pace5 = 0.60 - 0.50 = 0.10
            "gemini_weekly": {"fraction": 0.80, "reset_time": now + 302400}, # pace7 = 0.80 - 0.50 = 0.30
        }
        acc_b = account("acc_b")
        acc_b["gen_count"] = 0
        acc_b["last_quota"] = {
            "gemini_5h": {"fraction": 0.60, "reset_time": now + 9000},       # pace5 = 0.60 - 0.50 = 0.10
            "gemini_weekly": {"fraction": 0.60, "reset_time": now + 302400}, # pace7 = 0.60 - 0.50 = 0.10
        }
        # Equal worst_pace (0.10), A has higher total_pace (0.40 > 0.20); must evaluate before Hits
        ordered = agy_pool.order_candidates([acc_b, acc_a], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_a", "acc_b"])

    def test_max_quota_raw_floor_beats_hits(self):
        now = 1726400000.0
        # A: worst_pace = 0.25, total_pace = 0.50, raw_floor = 0.75, hits = 50
        # B: worst_pace = 0.25, total_pace = 0.50, raw_floor = 0.50, hits = 0
        # Using exact dyadic fractions (powers of 2) for zero floating-point representation error:
        acc_a = account("acc_a")
        acc_a["gen_count"] = 50
        acc_a["last_quota"] = {
            "gemini_5h": {"fraction": 0.75, "reset_time": now + 9000},       # r5 = 0.50 -> pace5 = 0.25
            "gemini_weekly": {"fraction": 0.75, "reset_time": now + 302400}, # r7 = 0.50 -> pace7 = 0.25
        }
        acc_b = account("acc_b")
        acc_b["gen_count"] = 0
        acc_b["last_quota"] = {
            "gemini_5h": {"fraction": 0.50, "reset_time": now + 4500},       # r5 = 0.25 -> pace5 = 0.25
            "gemini_weekly": {"fraction": 0.875, "reset_time": now + 378000},# r7 = 0.625 -> pace7 = 0.25
        }
        # Equal worst_pace (0.25) and total_pace (0.50); A has higher raw_floor (0.75 > 0.50); must evaluate before Hits
        ordered = agy_pool.order_candidates([acc_b, acc_a], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_a", "acc_b"])

    def test_max_quota_hits_remains_final_capacity_tie_break(self):
        now = 1726400000.0
        acc_a = account("acc_a")
        acc_a["gen_count"] = 25
        acc_a["last_quota"] = {
            "gemini_5h": {"fraction": 0.70, "reset_time": now + 9000},
            "gemini_weekly": {"fraction": 0.70, "reset_time": now + 302400},
        }
        acc_b = account("acc_b")
        acc_b["gen_count"] = 5
        acc_b["last_quota"] = {
            "gemini_5h": {"fraction": 0.70, "reset_time": now + 9000},
            "gemini_weekly": {"fraction": 0.70, "reset_time": now + 302400},
        }
        # Identical capacity metrics: lower Hits (acc_b with 5 < 25) must rank first
        ordered = agy_pool.order_candidates([acc_a, acc_b], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered], ["acc_b", "acc_a"])

    def test_max_quota_exact_full_tie_preserves_stable_order(self):
        now = 1726400000.0
        acc_1 = account("first")
        acc_1["gen_count"] = 10
        acc_1["last_quota"] = {"remaining_fraction": 0.85}
        acc_2 = account("second")
        acc_2["gen_count"] = 10
        acc_2["last_quota"] = {"remaining_fraction": 0.85}

        # Original order [first, second] preserved
        ordered_1 = agy_pool.order_candidates([acc_1, acc_2], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered_1], ["first", "second"])

        # Original order [second, first] preserved
        ordered_2 = agy_pool.order_candidates([acc_2, acc_1], strategy="max_quota", now=now)
        self.assertEqual([x["id"] for x in ordered_2], ["second", "first"])

    def test_is_show_email_enabled_and_display_account_name(self):
        # 1. Default: disabled
        self.assertFalse(agy_pool.is_show_email_enabled())
        acc = {"name": "Work", "id": "acc_1", "email": "user@example.com"}
        self.assertEqual(agy_pool.display_account_name(acc), "Work")

        # 2. Explicit show_email=True
        self.assertEqual(agy_pool.display_account_name(acc, show_email=True), "user@example.com (Work)")
        self.assertEqual(agy_pool.display_account_name({"id": "acc_2", "email": "plain@example.com"}, show_email=True), "plain@example.com")
        self.assertEqual(agy_pool.display_account_name({"id": "acc_3", "name": "OnlyName"}, show_email=True), "OnlyName")

        # 3. Environment variable AGY_SHOW_EMAIL
        with mock.patch.dict(os.environ, {"AGY_SHOW_EMAIL": "1"}):
            self.assertTrue(agy_pool.is_show_email_enabled())
            self.assertEqual(agy_pool.display_account_name(acc), "user@example.com (Work)")

        # 4. Environment variable AGY_PRIVACY=0
        with mock.patch.dict(os.environ, {"AGY_PRIVACY": "0"}):
            self.assertTrue(agy_pool.is_show_email_enabled())

        # 5. Pool config 'show_email': True
        self.save_accounts([acc])
        def enable_cfg(pool):
            pool["show_email"] = True
        agy_pool.pool_transaction(enable_cfg)
        self.assertTrue(agy_pool.is_show_email_enabled())
        self.assertEqual(agy_pool.display_account_name(acc), "user@example.com (Work)")

    def test_manage_config_and_cli_show_email_flag(self):
        acc = account("acc_1")
        acc["email"] = "visible_user@example.com"
        acc["name"] = "Personal Device"
        self.save_accounts([acc])

        # Test manage_config command
        agy_pool.manage_config("show_email", "true")
        pool = agy_pool.load_pool()
        self.assertTrue(pool.get("show_email"))

        agy_pool.manage_config("strategy", "round_robin")
        pool = agy_pool.load_pool()
        self.assertEqual(pool.get("strategy"), "round_robin")

        # Test list_accounts with show_email=True flag
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), \
             mock.patch.object(agy_pool, "get_daemon_pid", return_value=None), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts(show_email=True)
        out = buf.getvalue()
        self.assertIn("visible_user@example.com (Personal Device)", out)

        # Test list_accounts with show_email=False flag
        buf2 = io.StringIO()
        with mock.patch("sys.stdout", buf2), \
             mock.patch.object(agy_pool, "get_daemon_pid", return_value=None), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts(show_email=False)
        out2 = buf2.getvalue()
        self.assertIn("[1] Personal Device", out2)
        self.assertNotIn("visible_user@example.com", out2)

    def test_burn_rate_calculation_windows_and_idle(self):
        now = 1000000.0
        # 1. Idle pool
        pool = {"generation_events": []}
        rate = agy_pool.get_burn_rate(pool, now=now)
        self.assertTrue(rate["is_idle"])
        self.assertEqual(rate["gens_per_hour"], 0.0)
        self.assertEqual(rate["window_used"], "idle")

        # 2. 15m window (>= 2 events within last 900s)
        pool["generation_events"] = [
            {"ts": now - 300, "id": "acc_1"},
            {"ts": now - 100, "id": "acc_2"},
        ]
        rate15 = agy_pool.get_burn_rate(pool, now=now)
        self.assertFalse(rate15["is_idle"])
        self.assertEqual(rate15["window_used"], "15m")
        self.assertEqual(rate15["gens_per_hour"], 8.0)

        # 3. 1h window (only 1 event in 15m, but 3 within 1h)
        pool["generation_events"] = [
            {"ts": now - 2000, "id": "acc_1"},
            {"ts": now - 1500, "id": "acc_2"},
            {"ts": now - 100, "id": "acc_1"},
        ]
        rate60 = agy_pool.get_burn_rate(pool, now=now)
        self.assertEqual(rate60["window_used"], "1h")
        self.assertEqual(rate60["gens_per_hour"], 3.0)

        # 4. 4h window
        pool["generation_events"] = [
            {"ts": now - 10000, "id": "acc_1"},
            {"ts": now - 8000, "id": "acc_2"},
        ]
        rate240 = agy_pool.get_burn_rate(pool, now=now)
        self.assertEqual(rate240["window_used"], "4h")
        self.assertEqual(rate240["gens_per_hour"], 0.5)

        # 5. Stale events (> 14400s)
        pool["generation_events"] = [
            {"ts": now - 20000, "id": "acc_1"},
        ]
        rate_stale = agy_pool.get_burn_rate(pool, now=now)
        self.assertTrue(rate_stale["is_idle"])
        self.assertEqual(rate_stale["gens_per_hour"], 0.0)

    def test_record_generation_telemetry_window_and_cap(self):
        pool = {}
        now = 50000.0
        for i in range(1100):
            ts = now - 20000 + i * 15
            agy_pool.record_generation_telemetry(pool, f"acc_{i}", now=ts)
        events = pool.get("generation_events", [])
        self.assertLessEqual(len(events), 1000)
        latest_ts = max(e["ts"] for e in events)
        earliest_ts = min(e["ts"] for e in events)
        self.assertGreaterEqual(earliest_ts, latest_ts - 14400)

    def test_simulate_quota_runway_sustainable_staggered_resets(self):
        now = 1000000.0
        acc1 = account("acc_1")
        acc1["last_quota"] = {"gemini_5h": {"fraction": 0.8, "reset_time": now + 3600}, "gemini_weekly": {"fraction": 0.9, "reset_time": now + 500000}}
        acc2 = account("acc_2")
        acc2["last_quota"] = {"gemini_5h": {"fraction": 0.8, "reset_time": now + 9000}, "gemini_weekly": {"fraction": 0.9, "reset_time": now + 500000}}
        acc3 = account("acc_3")
        acc3["last_quota"] = {"gemini_5h": {"fraction": 0.8, "reset_time": now + 14400}, "gemini_weekly": {"fraction": 0.9, "reset_time": now + 500000}}

        pool = {"accounts": [acc1, acc2, acc3], "strategy": "max_quota"}
        # 1. At 5.0 gens/hr: both 5h and weekly are sustainable over 7 days
        res_light = agy_pool.simulate_quota_runway(pool, pace_gens_per_hour=5.0, now=now)
        self.assertEqual(res_light["status"], "ok")
        self.assertTrue(res_light["current_runway"]["is_sustainable_5h"])
        self.assertTrue(res_light["current_runway"]["is_sustainable_weekly"])
        self.assertIsNone(res_light["current_runway"]["first_stall_sec"])

        # 2. At 65.0 gens/hr: 5h is sustainable (net positive reload), but weekly exhausts at ~118h
        res_med = agy_pool.simulate_quota_runway(pool, pace_gens_per_hour=65.0, now=now)
        self.assertEqual(res_med["status"], "ok")
        self.assertEqual(res_med["healthy_count"], 3)
        self.assertEqual(res_med["replenish_rate_pct_hr"], 60.0)
        self.assertGreater(res_med["net_rate_pct_hr"], 0)
        self.assertTrue(res_med["current_runway"]["is_sustainable_5h"])
        self.assertEqual(res_med["current_runway"]["first_stall_cause"], "weekly")
        self.assertIsNotNone(res_med["current_runway"]["weekly_exhaust_sec"])

    def test_simulate_quota_runway_heavy_burn_stall_prediction(self):
        now = 1000000.0
        acc1 = account("acc_1")
        acc1["last_quota"] = {
            "gemini_5h": {"fraction": 0.15, "reset_time": now + 10800},
            "gemini_weekly": {"fraction": 0.90, "reset_time": now + 500000}
        }
        pool = {"accounts": [acc1], "strategy": "max_quota"}
        res = agy_pool.simulate_quota_runway(pool, pace_gens_per_hour=40.0, now=now)
        self.assertEqual(res["status"], "ok")
        self.assertFalse(res["current_runway"]["is_sustainable_5h"])
        stall_sec = res["current_runway"]["first_stall_sec"]
        self.assertIsNotNone(stall_sec)
        self.assertTrue(1800 <= stall_sec <= 3600)
        self.assertEqual(res["current_runway"]["first_stall_cause"], "5h")
        self.assertGreater(res["current_runway"]["stall_duration_sec"], 0)

    def test_simulate_quota_runway_weekly_bottleneck(self):
        now = 1000000.0
        acc1 = account("acc_1")
        acc1["last_quota"] = {
            "gemini_5h": {"fraction": 1.0, "reset_time": now + 3600},
            "gemini_weekly": {"fraction": 0.02, "reset_time": now + 345600}
        }
        pool = {"accounts": [acc1], "strategy": "max_quota"}
        res = agy_pool.simulate_quota_runway(pool, pace_gens_per_hour=20.0, now=now)
        self.assertIsNotNone(res["current_runway"]["first_stall_sec"])
        self.assertEqual(res["current_runway"]["first_stall_cause"], "weekly")
        self.assertFalse(res["current_runway"]["is_sustainable_weekly"])
        self.assertIsNotNone(res["current_runway"]["weekly_exhaust_sec"])

    def test_simulate_quota_runway_cooldown_and_restricted(self):
        now = 1000000.0
        acc1 = account("acc_1")
        acc1["rate_limited_until"] = now + 600
        acc1["last_quota"] = {"gemini_5h": {"fraction": 0.5, "reset_time": now + 5000}}
        acc2 = account("acc_2")
        acc2["status"] = "validation_required"
        pool = {"accounts": [acc1, acc2], "strategy": "max_quota"}

        res = agy_pool.simulate_quota_runway(pool, pace_gens_per_hour=20.0, now=now)
        self.assertEqual(res["healthy_count"], 1)
        self.assertEqual(res["cooling_count"], 1)
        self.assertEqual(res["restricted_count"], 1)
        self.assertEqual(res["current_runway"]["first_stall_cause"], "cooldown")

    def test_simulate_quota_runway_empty_or_all_restricted(self):
        now = 1000000.0
        res_empty = agy_pool.simulate_quota_runway({"accounts": []}, now=now)
        self.assertEqual(res_empty["status"], "no_accounts")

        acc1 = account("acc_1")
        acc1["status"] = "auth_error"
        res_all_rest = agy_pool.simulate_quota_runway({"accounts": [acc1]}, now=now)
        self.assertEqual(res_all_rest["status"], "all_restricted")

    def test_forecast_cli_command_json_and_pace(self):
        now = time.time()
        acc1 = account("acc_1")
        acc1["last_quota"] = {
            "gemini_5h": {"fraction": 0.9, "reset_time": now + 3600},
            "gemini_weekly": {"fraction": 0.95, "reset_time": now + 500000}
        }
        self.save_accounts([acc1])

        # Test show_forecast --json
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            agy_pool.show_forecast(pace=25.0, json_output=True)
        raw = buf.getvalue()
        data = json.loads(raw)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["target_pace"], 25.0)
        self.assertTrue(data["is_custom_pace"])
        self.assertIn("replenish_rate_pct_hr", data)
        self.assertIn("current_runway", data)

        # Test show_forecast with pace=0.0 (custom pace, not idle fallback)
        buf_zero = io.StringIO()
        with mock.patch("sys.stdout", buf_zero):
            agy_pool.show_forecast(pace=0.0, json_output=True)
        data_zero = json.loads(buf_zero.getvalue())
        self.assertEqual(data_zero["target_pace"], 0.0)
        self.assertTrue(data_zero["is_custom_pace"])
        self.assertFalse(data_zero["is_idle"])

        # Test show_forecast formatted text
        buf_txt = io.StringIO()
        with mock.patch("sys.stdout", buf_txt):
            agy_pool.show_forecast(pace=25.0, json_output=False)
        txt = buf_txt.getvalue()
        self.assertIn("Quota Runway & Endurance Forecast", txt)
        self.assertIn("5-Hour Rolling Burst Runway", txt)
        self.assertIn("Weekly Budget Runway", txt)
        self.assertIn("Staggered Reset Timeline", txt)

    def test_list_accounts_renders_runway_summary(self):
        now = time.time()
        acc1 = account("acc_1")
        acc1["last_quota"] = {
            "gemini_5h": {"fraction": 0.85, "reset_time": now + 7200},
            "gemini_weekly": {"fraction": 0.90, "reset_time": now + 500000}
        }
        self.save_accounts([acc1])

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), \
             mock.patch.object(agy_pool, "get_daemon_pid", return_value=None), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts()
        out = buf.getvalue()
        self.assertIn("⚡ Quota Runway & Endurance Forecast:", out)
        self.assertIn("Health & Pace:", out)

    def test_rename_account_updates_and_clears_name(self):
        acc1 = account("acc_1")
        acc1["name"] = "Initial Name"
        self.save_accounts([acc1])

        # Rename by index
        self.assertTrue(agy_pool.rename_account("1", "Custom Alias"))
        pool = agy_pool.load_pool()
        self.assertEqual(pool["accounts"][0]["name"], "Custom Alias")

        # Rename by ID
        self.assertTrue(agy_pool.rename_account("acc_1", "Updated Name"))
        pool = agy_pool.load_pool()
        self.assertEqual(pool["accounts"][0]["name"], "Updated Name")

        # Clear name
        self.assertTrue(agy_pool.rename_account("1", ""))
        pool = agy_pool.load_pool()
        self.assertIsNone(pool["accounts"][0]["name"])

        # Non-existent account
        self.assertFalse(agy_pool.rename_account("999", "Whatever"))

    def test_fetch_google_profile_name_and_backfill_account_names(self):
        # 1. fetch_google_profile_name
        class DummyResponse:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return json.dumps({"name": "Google User", "email": "test@example.com"}).encode()

        with mock.patch("urllib.request.urlopen", return_value=DummyResponse()):
            name = agy_pool.fetch_google_profile_name("mock_access_token")
            self.assertEqual(name, "Google User")

        # 2. backfill_account_names from id_token
        jwt_payload = base64.urlsafe_b64encode(json.dumps({"name": "From JWT"}).encode()).decode().rstrip("=")
        fake_id_token = f"header.{jwt_payload}.signature"
        acc_jwt = account("acc_jwt")
        acc_jwt["name"] = None
        acc_jwt["id_token"] = fake_id_token

        # 3. backfill_account_names from access_token via fetch_google_profile_name
        acc_api = account("acc_api")
        acc_api["name"] = None
        acc_api["access_token"] = "valid_tok"

        pool_state = {"accounts": [acc_jwt, acc_api]}
        with mock.patch.object(agy_pool, "fetch_google_profile_name", return_value="From API"):
            changed = agy_pool.backfill_account_names(pool_state)
            self.assertTrue(changed)
            self.assertEqual(pool_state["accounts"][0]["name"], "From JWT")
            self.assertEqual(pool_state["accounts"][1]["name"], "From API")

    def test_burn_rate_multi_window_smoothing_and_damping(self):
        now = 1000000.0
        # 100 events in 15 minutes (burst of 400 gens/hr)
        events = [{"ts": now - 100 - i * 5, "id": "acc_1"} for i in range(100)]
        pool = {"generation_events": events}
        rate = agy_pool.get_burn_rate(pool, now=now)
        self.assertEqual(rate["window_used"], "smoothed")
        self.assertEqual(rate["gens_last_15m"], 100)
        self.assertEqual(rate["gens_last_1h"], 100)
        self.assertEqual(rate["burst_rate_15m"], 400.0)
        self.assertEqual(rate["sustained_rate_1h"], 100.0)
        self.assertEqual(rate["sustained_rate_4h"], 25.0)
        # Expected smoothed: 0.50*100 + 0.30*min(400, 200) + 0.20*25 = 50 + 60 + 5 = 115.0
        self.assertEqual(rate["gens_per_hour"], 115.0)
        self.assertEqual(rate["daily_pace"], 38.3)

    def test_simulate_quota_runway_telemetry_duty_cycle(self):
        now = 1000000.0
        # Create pool with 3 accounts, 100 generation events in recent window
        acc1 = account("acc_1")
        acc1["last_quota"] = {"gemini_5h": {"fraction": 1.0, "reset_time": now + 18000}, "gemini_weekly": {"fraction": 0.8, "reset_time": now + 500000}}
        acc2 = account("acc_2")
        acc2["last_quota"] = {"gemini_5h": {"fraction": 1.0, "reset_time": now + 18000}, "gemini_weekly": {"fraction": 0.8, "reset_time": now + 500000}}
        acc3 = account("acc_3")
        acc3["last_quota"] = {"gemini_5h": {"fraction": 1.0, "reset_time": now + 18000}, "gemini_weekly": {"fraction": 0.8, "reset_time": now + 500000}}

        events = [{"ts": now - 100 - i * 5, "id": "acc_1"} for i in range(100)]
        pool = {"accounts": [acc1, acc2, acc3], "generation_events": events, "strategy": "max_quota"}

        res = agy_pool.simulate_quota_runway(pool, now=now)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["target_pace"], 115.0)
        self.assertEqual(res["target_weekly_pace"], 38.3)
        self.assertFalse(res["is_custom_pace"])
        self.assertFalse(res["is_idle"])
        self.assertTrue(res["current_runway"]["is_sustainable_weekly"])

    def test_in_flight_generation_tracking_and_max_quota_concurrency_bias(self):
        now = time.time()
        acc1 = account("a")
        acc1["last_quota"] = {"gemini_5h": {"fraction": 1.0, "reset_time": now + 10000}}
        acc2 = account("b")
        acc2["last_quota"] = {"gemini_5h": {"fraction": 1.0, "reset_time": now + 10000}}

        # When no in-flight requests, a and b ordered by default
        ordered_idle = agy_pool.order_candidates([acc1, acc2], strategy="max_quota", now=now)
        self.assertEqual(ordered_idle[0]["id"], "a")

        # When account 'a' has an active in-flight request, 'b' is prioritized
        with agy_pool.track_in_flight_generation("a"):
            self.assertEqual(agy_pool.get_in_flight_count("a"), 1)
            ordered_active = agy_pool.order_candidates([acc1, acc2], strategy="max_quota", now=now)
            self.assertEqual(ordered_active[0]["id"], "b")

            # Under least_used as well
            ordered_lu = agy_pool.order_candidates([acc1, acc2], strategy="least_used", now=now)
            self.assertEqual(ordered_lu[0]["id"], "b")

        self.assertEqual(agy_pool.get_in_flight_count("a"), 0)

    def test_token_refresh_error_classification(self):
        # Transport errors should NOT be classified as auth errors
        self.assertFalse(agy_pool._is_token_auth_error(TimeoutError("timed out")))
        self.assertFalse(agy_pool._is_token_auth_error(socket.timeout("timed out")))
        self.assertFalse(agy_pool._is_token_auth_error(http.client.RemoteDisconnected("Remote end closed connection")))
        self.assertFalse(agy_pool._is_token_auth_error(urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))))

        # True auth errors must be classified as auth errors
        self.assertTrue(agy_pool._is_token_auth_error(ValueError("Missing refresh_token")))

        # HTTPError 400 with invalid_grant is auth error
        err_msg = email.message.Message()
        err_msg["Content-Type"] = "application/json"
        http_err = urllib.error.HTTPError("https://oauth2.googleapis.com/token", 400, "Bad Request", err_msg, io.BytesIO(b'{"error": "invalid_grant"}'))
        self.assertTrue(agy_pool._is_token_auth_error(http_err))

    def test_proxy_token_refresh_timeout_does_not_mark_auth_error(self):
        self.save_accounts([account("a"), account("b")])
        proxy = self.start_server(agy_pool.SmartProxyHandler)

        def refresh_mock(acc):
            if acc["id"] == "a":
                raise socket.timeout("timed out")
            return "token-b"

        class DummyResponse:
            status = 200
            def __init__(self):
                self.headers = email.message.Message()
                self.headers["Content-Type"] = "application/json"
                self._body = io.BytesIO(b'{"ok": true}')
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self, size=-1):
                return self._body.read(size)
            def read1(self, size=-1):
                return self._body.read(size)

        with mock.patch.object(agy_pool, "refresh_token", refresh_mock), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=lambda *args, **kwargs: DummyResponse()):
            status, body, _ = self.request(proxy, "/v1internal:generateContent")

        self.assertEqual(status, 200)
        self.assertIn(b"ok", body)

        pool = agy_pool.load_pool()
        acc_a = next(a for a in pool["accounts"] if a["id"] == "a")
        # Account A must NOT be marked as auth_error and must NOT have rate_limited_until ban
        self.assertNotEqual(acc_a.get("status"), "auth_error")
        self.assertIsNone(acc_a.get("rate_limited_until"))

    def test_uncommitted_transport_error_handles_exception_objects(self):
        e1 = urllib.error.URLError(Exception("nodename nor servname provided"))
        self.assertTrue(agy_pool._is_uncommitted_transport_error(e1))

        e2 = urllib.error.URLError(Exception("network is unreachable"))
        self.assertTrue(agy_pool._is_uncommitted_transport_error(e2))

    def test_simulate_quota_runway_advances_past_resets(self):
        now = 1000000.0
        acc = account("a")
        # Quota recorded 2 hours ago with reset 1 hour ago
        acc["last_quota"] = {
            "gemini_5h": {"fraction": 0.05, "reset_time": now - 3600},
            "gemini_weekly": {"fraction": 0.05, "reset_time": now - 3600},
            "updated_at": now - 7200
        }
        pool = {"accounts": [acc], "strategy": "max_quota"}
        res = agy_pool.simulate_quota_runway(pool, now=now)
        self.assertEqual(res["status"], "ok")
        acc_forecast = res["accounts_forecast"][0]
        # Because reset_time passed since updated_at, quota is recognized as replenished (100%)
        self.assertEqual(acc_forecast["q5_pct"], 100.0)
        self.assertEqual(acc_forecast["qw_pct"], 100.0)
        # Next reset is rolled forward into the future
        self.assertGreater(acc_forecast["reset5_in_sec"], 0)
        self.assertGreater(acc_forecast["resetw_in_sec"], 0)

    def test_visible_width_and_fit_term_string_cjk(self):
        # Pure ASCII
        self.assertEqual(agy_pool._str_visible_width("hello"), 5)
        self.assertEqual(agy_pool._fit_term_string("hello", 8), "hello   ")

        # CJK characters (each takes 2 columns)
        cjk = "吳秀娥"
        self.assertEqual(agy_pool._str_visible_width(cjk), 6)
        self.assertEqual(agy_pool._fit_term_string(cjk, 10), "吳秀娥    ")
        # Truncation with ellipsis
        truncated = agy_pool._fit_term_string(cjk, 5)
        self.assertEqual(agy_pool._str_visible_width(truncated), 5)
        self.assertTrue(truncated.endswith("… ") or truncated.endswith("…"))

        # String with ANSI escape codes (escape codes should have 0 visible width)
        colored = f"{agy_pool.CLR_GREEN}Hello{agy_pool.CLR_RESET}"
        self.assertEqual(agy_pool._str_visible_width(colored), 5)
        self.assertEqual(agy_pool._fit_term_string(colored, 7), colored + "  ")

    def test_render_top_frame_standard_and_compact(self):
        acc1 = account("acc1")
        acc1["name"] = "Alice"
        acc1["last_quota"] = {
            "gemini_5h": {"fraction": 0.85, "reset_time": time.time() + 3600},
            "gemini_weekly": {"fraction": 0.90, "reset_time": time.time() + 86400},
        }
        acc2 = account("acc2")
        acc2["name"] = "ミドリ（緑）"
        acc2["last_quota"] = {
            "gemini_5h": {"fraction": 0.20, "reset_time": time.time() + 1800},
            "gemini_weekly": {"fraction": 0.50, "reset_time": time.time() + 43200},
        }
        pool = {
            "accounts": [acc1, acc2],
            "active_account_id": "acc1",
            "strategy": "max_quota"
        }

        # Standard layout (>= 85 cols)
        frame_std = agy_pool.render_top_frame(
            pool,
            interval=2.0,
            paused=False,
            term_size=(85, 24),
            in_flight_map={"acc1": 1}
        )
        self.assertIn("agy-pool top", frame_std)
        self.assertIn("Alice", frame_std)
        self.assertIn("ミドリ", frame_std)
        self.assertIn("In-Flight:", frame_std)
        self.assertIn("⚡ Running", frame_std)
        self.assertIn("Quit", frame_std)

        # Compact layout (< 85 cols, mobile portrait)
        frame_compact = agy_pool.render_top_frame(
            pool,
            interval=1.5,
            paused=True,
            term_size=(60, 24),
            in_flight_map={}
        )
        self.assertIn("[PAUSED]", frame_compact)
        self.assertIn("Alice", frame_compact)
        self.assertIn("5H QUOTA", frame_compact)

        # Zero-overflow & responsive margin across all terminal widths from 50 to 110
        for cols in (50, 52, 55, 60, 70, 75, 80, 85, 88, 90, 100):
            f = agy_pool.render_top_frame(pool, term_size=(cols, 24), in_flight_map={"acc1": 1})
            lines = f.split("\n")
            for line in lines:
                self.assertLessEqual(agy_pool._str_visible_width(line), cols)
            if cols >= 60:
                self.assertIn("⚡ Running", f)
                self.assertNotIn("Runnin…", f)

        # Empty pool
        empty_frame = agy_pool.render_top_frame({"accounts": []}, term_size=(80, 24))
        self.assertIn("No accounts in pool yet", empty_frame)

    def test_run_top_once_mode(self):
        buf = io.StringIO()
        pool = {"accounts": [account("test")], "strategy": "max_quota"}
        with mock.patch("sys.stdout", buf), mock.patch.object(agy_pool, "load_pool", return_value=pool):
            agy_pool.run_top(once=True, show_email=True)
        out = buf.getvalue()
        self.assertIn("agy-pool top", out)
        self.assertIn("test@example.test", out)

    def test_proxy_internal_stats_endpoint(self):
        proxy = self.start_server(agy_pool.SmartProxyHandler)
        with mock.patch.object(agy_pool, "get_all_in_flight_counts", return_value={"acc1": 2}):
            status, body, _ = self.request(proxy, "/_agy_pool/stats")

        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data.get("status"), "ok")
        self.assertEqual(data.get("version"), agy_pool.VERSION)
        self.assertEqual(data.get("in_flight"), {"acc1": 2})

    def test_status_watch_and_tip(self):
        pool = {"accounts": [account("test")], "strategy": "max_quota"}
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), \
             mock.patch.object(agy_pool, "load_pool", return_value=pool), \
             mock.patch.object(agy_pool, "is_daemon_running", return_value=False), \
             mock.patch.object(agy_pool, "_safe_quota", return_value=True):
            agy_pool.list_accounts()
        out = buf.getvalue()
        self.assertIn("💡 Tip: Run 'agy-pool status -w'", out)

        with mock.patch.object(agy_pool, "run_top") as mock_top, \
             mock.patch("sys.argv", ["agy-pool", "status", "-w", "-i", "1.5"]):
            agy_pool.main()
        mock_top.assert_called_once_with(interval=1.5, show_email=None)

    def test_fit_term_string_ansi_and_cjk(self):
        # ANSI colors should not leak or distort character width
        colored = "\033[32m* Active Extra Long Status\033[0m"
        fitted = agy_pool._fit_term_string(colored, 12)
        self.assertEqual(agy_pool._str_visible_width(fitted), 12)
        self.assertTrue(fitted.endswith(agy_pool.CLR_RESET))

        # CJK characters width truncation
        cjk_str = "吳秀娥（수아・日）"
        fitted_cjk = agy_pool._fit_term_string(cjk_str, 10)
        self.assertEqual(agy_pool._str_visible_width(fitted_cjk), 10)

    def test_render_progress_bar_alignment(self):
        bar_full = agy_pool.render_progress_bar(1.0, width=10)
        bar_none = agy_pool.render_progress_bar(None, width=10)
        self.assertEqual(agy_pool._str_visible_width(bar_full), agy_pool._str_visible_width(bar_none))

    def test_top_interval_config_persistence(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            agy_pool.manage_config("top_interval", "3.5")
        pool = agy_pool.load_pool()
        self.assertEqual(pool.get("top_interval"), 3.5)

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            agy_pool.manage_config("interval", "2.5")
        pool = agy_pool.load_pool()
        self.assertEqual(pool.get("top_interval"), 2.5)

    def test_trigger_background_quota_refresh(self):
        acc = account("t1")
        with mock.patch.object(agy_pool, "_safe_quota", return_value=True) as mock_sq:
            t = agy_pool.trigger_background_quota_refresh(acc)
            t.join(timeout=2.0)
            mock_sq.assert_called_once()

    def test_resolve_account_index(self):
        acc1 = account("acc_1")
        acc1["email"] = "alice@example.com"
        acc1["name"] = "Alice"
        acc2 = account("acc_2")
        acc2["email"] = "bob@example.com"
        acc2["name"] = "Bob"
        acc3 = account("acc_10")
        acc3["email"] = "charlie@example.com"
        acc3["name"] = "Charlie"
        accs = [acc1, acc2, acc3]

        # 1-based index
        self.assertEqual(agy_pool._resolve_account_index("1", accs), 0)
        self.assertEqual(agy_pool._resolve_account_index("2", accs), 1)
        self.assertEqual(agy_pool._resolve_account_index("3", accs), 2)
        self.assertIsNone(agy_pool._resolve_account_index("4", accs))
        self.assertIsNone(agy_pool._resolve_account_index("0", accs))

        # By ID
        self.assertEqual(agy_pool._resolve_account_index("acc_1", accs), 0)
        self.assertEqual(agy_pool._resolve_account_index("acc_10", accs), 2)

        # By exact email
        self.assertEqual(agy_pool._resolve_account_index("alice@example.com", accs), 0)

        # By case-insensitive name
        self.assertEqual(agy_pool._resolve_account_index("alice", accs), 0)
        self.assertEqual(agy_pool._resolve_account_index("BOB", accs), 1)

        # By unique substring
        self.assertEqual(agy_pool._resolve_account_index("char", accs), 2)

        # Non-existent or empty
        self.assertIsNone(agy_pool._resolve_account_index("david", accs))
        self.assertIsNone(agy_pool._resolve_account_index(None, accs))
        self.assertIsNone(agy_pool._resolve_account_index("1", []))

    def test_move_account(self):
        acc1 = account("acc_1")
        acc1["name"] = "Alice"
        acc2 = account("acc_2")
        acc2["name"] = "Bob"
        acc3 = account("acc_3")
        acc3["name"] = "Charlie"
        self.save_accounts([acc1, acc2, acc3], active="acc_1")

        # Move Charlie (3) to top (1)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertTrue(agy_pool.move_account("3", "top"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_3", "acc_1", "acc_2"])
        self.assertEqual(pool["active_account_id"], "acc_1")

        # Move Charlie (now at 1) to bottom
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.move_account("acc_3", "bottom"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_1", "acc_2", "acc_3"])

        # Move Bob (2) up -> position 1
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.move_account("Bob", "up"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_2", "acc_1", "acc_3"])

        # Move Bob (now at 1) down -> position 2
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.move_account("1", "down"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_1", "acc_2", "acc_3"])

        # Move to exact 1-based index (e.g. 1 to 3)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.move_account("1", "3"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_2", "acc_3", "acc_1"])

        # Move to position of another account (move Charlie to Bob's position)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.move_account("Charlie", "Bob"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_3", "acc_2", "acc_1"])

        # Same position no-op
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.move_account("1", "1"))

        # Invalid target
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(agy_pool.move_account("99", "1"))

        # Out of range destination
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(agy_pool.move_account("1", "10"))

        # Invalid destination keyword
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(agy_pool.move_account("1", "invalid_keyword"))

    def test_swap_accounts(self):
        acc1 = account("acc_1")
        acc1["name"] = "Alice"
        acc2 = account("acc_2")
        acc2["name"] = "Bob"
        acc3 = account("acc_3")
        acc3["name"] = "Charlie"
        self.save_accounts([acc1, acc2, acc3], active="acc_2")

        # Swap 1 and 3
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.swap_accounts("1", "3"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_3", "acc_2", "acc_1"])
        self.assertEqual(pool["active_account_id"], "acc_2")

        # Swap by name
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.swap_accounts("Alice", "Bob"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_3", "acc_1", "acc_2"])

        # Swap same account
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.swap_accounts("1", "1"))

        # Target not found
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(agy_pool.swap_accounts("1", "99"))
            self.assertFalse(agy_pool.swap_accounts("99", "1"))

    def test_sort_pool(self):
        acc1 = account("acc_1")
        acc1["name"] = "Charlie"
        acc1["email"] = "c@example.com"
        acc1["gen_count"] = 5
        acc1["last_quota"] = {"remaining_fraction": 0.3, "gemini_5h": {"fraction": 0.3}}

        acc2 = account("acc_2")
        acc2["name"] = "Alice"
        acc2["email"] = "a@example.com"
        acc2["gen_count"] = 20
        acc2["last_quota"] = {"remaining_fraction": 0.9, "gemini_5h": {"fraction": 0.9}}

        acc3 = account("acc_10")
        acc3["name"] = "Bob"
        acc3["email"] = "b@example.com"
        acc3["gen_count"] = 10
        acc3["last_quota"] = {"remaining_fraction": 0.6, "gemini_5h": {"fraction": 0.6}}

        self.save_accounts([acc1, acc2, acc3])

        # Sort by quota (highest first by default)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.sort_pool(by="quota"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_2", "acc_10", "acc_1"])

        # Sort by quota reverse (lowest first)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.sort_pool(by="quota", reverse=True))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_1", "acc_10", "acc_2"])

        # Sort by hits (highest hits first by default)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.sort_pool(by="hits"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_2", "acc_10", "acc_1"])

        # Sort by hits reverse (least hits first)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.sort_pool(by="hits", reverse=True))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_1", "acc_10", "acc_2"])

        # Sort by name (A-Z)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.sort_pool(by="name"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["name"] for a in pool["accounts"]], ["Alice", "Bob", "Charlie"])

        # Sort by email (A-Z)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.sort_pool(by="email"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["email"] for a in pool["accounts"]], ["a@example.com", "b@example.com", "c@example.com"])

        # Sort by natural ID (acc_1, acc_2, acc_10)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.sort_pool(by="id"))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_1", "acc_2", "acc_10"])

        # Unknown criterion
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(agy_pool.sort_pool(by="unknown_criterion"))

    def test_reorder_pool(self):
        acc1 = account("acc_1")
        acc2 = account("acc_2")
        acc3 = account("acc_3")
        self.save_accounts([acc1, acc2, acc3], active="acc_2")

        # No args prints guide
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertTrue(agy_pool.reorder_pool([]))
        self.assertIn("Current Account Pool Order", buf.getvalue())

        # Exact permutation
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.reorder_pool(["3", "1", "2"]))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_3", "acc_1", "acc_2"])

        # Comma separated permutation (reverting back to 1, 2, 3)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertTrue(agy_pool.reorder_pool(["2, 3, 1"]))
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_1", "acc_2", "acc_3"])

        # Count mismatch
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(agy_pool.reorder_pool(["1", "2", "3", "4"]))

        # Duplicate account in sequence
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(agy_pool.reorder_pool(["1", "1", "3"]))

        # Invalid account in sequence
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(agy_pool.reorder_pool(["1", "99", "3"]))

    def test_cli_reordering_commands(self):
        acc1 = account("acc_1")
        acc1["name"] = "Alice"
        acc2 = account("acc_2")
        acc2["name"] = "Bob"
        self.save_accounts([acc1, acc2])

        with mock.patch("sys.stdout", io.StringIO()), \
             mock.patch("sys.argv", ["agy-pool", "swap", "1", "2"]):
            agy_pool.main()
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_2", "acc_1"])

        with mock.patch("sys.stdout", io.StringIO()), \
             mock.patch("sys.argv", ["agy-pool", "move", "2", "1"]):
            agy_pool.main()
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_1", "acc_2"])

        with mock.patch("sys.stdout", io.StringIO()), \
             mock.patch("sys.argv", ["agy-pool", "sort", "id", "-r"]):
            agy_pool.main()
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_2", "acc_1"])

        with mock.patch("sys.stdout", io.StringIO()), \
             mock.patch("sys.argv", ["agy-pool", "reorder", "2", "1"]):
            agy_pool.main()
        pool = agy_pool.load_pool()
        self.assertEqual([a["id"] for a in pool["accounts"]], ["acc_1", "acc_2"])

    def test_query_quota_fallback_clears_validation_and_auth_restrictions(self):
        acc = account("acc_restricted")
        acc["status"] = "validation_required"
        acc["validation_url"] = "https://accounts.google.com/signin/continue?test=1"
        acc["rate_limited_until"] = time.time() + 86400
        self.save_accounts([acc])

        primary_err = urllib.error.HTTPError(
            "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
            403, "Forbidden", {},
            io.BytesIO(b'{"error": {"code": 403, "message": "SUBSCRIPTION_REQUIRED"}}')
        )
        fallback_resp = mock.MagicMock()
        fallback_resp.__enter__.return_value = fallback_resp
        fallback_resp.read.return_value = json.dumps({
            "models": {
                "gemini-3.8-flash-high": {
                    "quotaInfo": {"remainingFraction": 0.95, "resetTime": "2026-10-08T10:00:00Z"}
                }
            }
        }).encode()

        with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=[primary_err, fallback_resp]):
            res = agy_pool.query_quota(acc)

        self.assertEqual(res["gemini_5h"]["fraction"], 0.95)
        self.assertNotIn("status", acc)
        self.assertNotIn("validation_url", acc)
        self.assertNotIn("rate_limited_until", acc)

        stored = agy_pool.load_pool()["accounts"][0]
        self.assertIsNone(stored.get("status"))
        self.assertIsNone(stored.get("validation_url"))
        self.assertIsNone(stored.get("rate_limited_until"))

    def test_query_quota_free_plan_keeps_restriction_until_cooldown_ends(self):
        def run(acc):
            license_err = urllib.error.HTTPError(
                "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary", 403, "Forbidden", {},
                io.BytesIO(b'{"error": {"code": 403, "message": "You do not have a valid license of this product."}}'))
            models = mock.MagicMock()
            models.__enter__.return_value = models
            models.read.return_value = json.dumps({"models": {"gemini-4-hydrogen-high": {
                "quotaInfo": {"remainingFraction": 1.0, "resetTime": "2026-12-15T10:00:00Z"}}}}).encode()
            with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
                 mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=[license_err, models]):
                return agy_pool.query_quota(acc)

        acc = account("acc_free")
        acc["status"] = "validation_required"
        acc["rate_limited_until"] = time.time() + 86400
        self.save_accounts([acc])
        res = run(acc)
        self.assertEqual(res.get("plan"), "free")
        self.assertEqual(acc["status"], "validation_required")
        self.assertEqual(agy_pool.load_pool()["accounts"][0].get("status"), "validation_required")

        acc["rate_limited_until"] = time.time() - 1
        run(acc)
        self.assertNotIn("status", acc)
        self.assertIsNone(agy_pool.load_pool()["accounts"][0].get("status"))

    def _free_quota_urlopen(self, load_code_assist):
        def respond(body):
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps(body).encode()
            return resp

        def fake(req, timeout=10):
            endpoint = req.full_url.rsplit(":", 1)[-1]
            if endpoint == "retrieveUserQuotaSummary":
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(
                    b'{"error": {"code": 403, "message": "You do not have a valid license of this product."}}'))
            if endpoint == "fetchAvailableModels":
                return respond({"models": {"gemini-4-hydrogen-high": {
                    "quotaInfo": {"remainingFraction": 1.0, "resetTime": "2026-12-26T10:00:00Z"}}}})
            if endpoint == "loadCodeAssist":
                return respond(load_code_assist)
            raise AssertionError(endpoint)
        return fake

    def test_fetch_validation_state(self):
        def run(body=None, error=None):
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps(body).encode()
            with mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=error or [resp]):
                return agy_pool.fetch_validation_state({})

        self.assertEqual(run({"cloudaicompanionProject": "p-1", "ineligibleTiers": []}), (False, None))
        self.assertEqual(run({"ineligibleTiers": [{"tierId": "free-tier", "reasonCode": "VALIDATION_REQUIRED",
                                                   "validationUrl": "https://accounts.google.com/v"}]}),
                         (True, "https://accounts.google.com/v"))
        self.assertIsNone(run({"ineligibleTiers": [{"tierId": "free-tier", "reasonCode": "SOMETHING_ELSE"}]}))
        self.assertIsNone(run(error=urllib.error.URLError("offline")))

    def test_query_quota_marks_free_account_google_holds_for_validation(self):
        acc = account("acc_free")
        self.save_accounts([acc])
        held = {"ineligibleTiers": [{"tierId": "free-tier", "reasonCode": "VALIDATION_REQUIRED",
                                     "validationUrl": "https://accounts.google.com/verify-me"}]}
        with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=self._free_quota_urlopen(held)):
            res = agy_pool.query_quota(acc)
        self.assertEqual(res.get("plan"), "free")
        stored = agy_pool.load_pool()["accounts"][0]
        self.assertEqual(stored.get("status"), "validation_required")
        self.assertEqual(stored.get("validation_url"), "https://accounts.google.com/verify-me")
        self.assertGreater(stored.get("rate_limited_until", 0), time.time() + 86000)
        self.assertEqual(stored["last_quota"].get("plan"), "free")

    def test_query_quota_lifts_validation_once_google_accepts_account(self):
        acc = account("acc_free")
        acc["status"] = "validation_required"
        acc["validation_url"] = "https://accounts.google.com/old"
        acc["rate_limited_until"] = time.time() + 86400
        self.save_accounts([acc])
        usable = {"cloudaicompanionProject": "p-1", "ineligibleTiers": []}
        with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=self._free_quota_urlopen(usable)):
            agy_pool.query_quota(acc)
        stored = agy_pool.load_pool()["accounts"][0]
        self.assertIsNone(stored.get("status"))
        self.assertIsNone(stored.get("validation_url"))
        self.assertIsNone(stored.get("rate_limited_until"))

    def test_query_quota_fallback_validation_error_classified(self):
        acc = account("acc_unrestricted")
        self.save_accounts([acc])

        primary_err = urllib.error.HTTPError(
            "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
            403, "Forbidden", {},
            io.BytesIO(b'{"error": {"code": 403, "message": "SUBSCRIPTION_REQUIRED"}}')
        )
        fallback_err = urllib.error.HTTPError(
            "https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels",
            403, "Forbidden", {},
            io.BytesIO(json.dumps({
                "error": {
                    "code": 403,
                    "message": "validation_required: verify your account",
                    "details": [{
                        "metadata": {"validation_url": "https://accounts.google.com/test-verify"}
                    }]
                }
            }).encode())
        )

        with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=[primary_err, fallback_err]):
            res = agy_pool.query_quota(acc)

        self.assertEqual(res["gemini_5h"]["fraction"], 0.0)
        self.assertEqual(acc.get("status"), "validation_required")
        self.assertEqual(acc.get("validation_url"), "https://accounts.google.com/test-verify")

        stored = agy_pool.load_pool()["accounts"][0]
        self.assertEqual(stored.get("status"), "validation_required")
        self.assertEqual(stored.get("validation_url"), "https://accounts.google.com/test-verify")

    def test_agy_version_is_queried_lazily_and_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = os.path.join(tmp, "calls")
            fake_agy = os.path.join(tmp, "agy")
            with open(fake_agy, "w") as f:
                f.write(f'#!/bin/sh\necho x >> "{calls}"\necho 9.8.7\n')
            os.chmod(fake_agy, 0o755)
            env = dict(os.environ, AGY_BIN=fake_agy)
            subprocess.run(["python3", SCRIPT, "--version"], env=env, check=True, capture_output=True)
            self.assertFalse(os.path.exists(calls))

            with mock.patch.dict(os.environ, {"AGY_BIN": fake_agy}), \
                    mock.patch.object(agy_pool, "_DEFAULT_UA", None):
                results = []
                threads = [threading.Thread(target=lambda: results.append(agy_pool.default_user_agent()))
                           for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            self.assertEqual(len(results), 4)
            self.assertEqual(len(set(results)), 1)
            self.assertTrue(results[0].startswith("antigravity/cli/9.8.7 "))
            with open(calls) as f:
                self.assertEqual(f.read(), "x\n")

    def test_user_agent_constants_and_arch(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_USER_AGENT", None)
            self.assertEqual(agy_pool.AGY_CLI_CL, "1005129088")
            self.assertEqual(agy_pool.DESKTOP_HUB_VERSION, "2.26.0")
            self.assertEqual(agy_pool.DESKTOP_HUB_CL, "1005016104")
            self.assertIn("cl=1005129088", agy_pool.default_user_agent())
            self.assertIn("cl=1005016104", agy_pool.DESKTOP_UA)
            self.assertNotIn("os_type=android", agy_pool.default_user_agent())
            self.assertNotIn("os_type=android", agy_pool.DESKTOP_UA)
            self.assertTrue(agy_pool.default_user_agent().startswith("antigravity/cli/"))
            self.assertTrue(agy_pool.DESKTOP_UA.startswith("antigravity/hub/2.26.0"))
            self.assertEqual(agy_pool.USER_AGENT_ENV, "AGY_USER_AGENT")
            self.assertEqual(agy_pool.USER_AGENT_MAX_LEN, 512)

    def test_normalize_user_agent_setting(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_USER_AGENT", None)
            # auto aliases -> None
            for alias in (None, "", "  ", "auto", "AUTO", "default", "DEFAULT", "reset", "none", "off", "clear"):
                self.assertIsNone(agy_pool.normalize_user_agent_setting(alias))

            # desktop / hub -> "desktop"
            self.assertEqual(agy_pool.normalize_user_agent_setting("desktop"), "desktop")
            self.assertEqual(agy_pool.normalize_user_agent_setting("Desktop"), "desktop")
            self.assertEqual(agy_pool.normalize_user_agent_setting("hub"), "desktop")
            self.assertEqual(agy_pool.normalize_user_agent_setting("HUB"), "desktop")

            # custom passes stripped
            self.assertEqual(agy_pool.normalize_user_agent_setting("  MyAgent/1.0  "), "MyAgent/1.0")

            # invalid strings raise ValueError
            with self.assertRaises(ValueError):
                agy_pool.normalize_user_agent_setting("a\r\nX: y")
            with self.assertRaises(ValueError):
                agy_pool.normalize_user_agent_setting("uaé")
            with self.assertRaises(ValueError):
                agy_pool.normalize_user_agent_setting("a" * 513)

            # valid max length string (512 chars) does not raise
            self.assertEqual(len(agy_pool.normalize_user_agent_setting("a" * 512)), 512)

    def test_resolve_user_agent(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_USER_AGENT", None)
            # auto passes through "antigravity/cli/9.9.9 (x)"
            self.assertEqual(
                agy_pool.resolve_user_agent("antigravity/cli/9.9.9 (x)", pool={}),
                "antigravity/cli/9.9.9 (x)"
            )
            # auto with "python-requests/2" or "" or None -> DEFAULT_UA
            self.assertEqual(
                agy_pool.resolve_user_agent("python-requests/2", pool={}),
                agy_pool.default_user_agent()
            )
            self.assertEqual(
                agy_pool.resolve_user_agent("", pool={}),
                agy_pool.default_user_agent()
            )
            self.assertEqual(
                agy_pool.resolve_user_agent(None, pool={}),
                agy_pool.default_user_agent()
            )

            # desktop -> DESKTOP_UA even if client sent an antigravity UA
            desktop_pool = {"user_agent": "desktop"}
            self.assertEqual(
                agy_pool.resolve_user_agent("antigravity/cli/1.4.6", pool=desktop_pool),
                agy_pool.DESKTOP_UA
            )

            # custom -> custom even if client sent an antigravity UA
            custom_pool = {"user_agent": "CustomAgent/2.0"}
            self.assertEqual(
                agy_pool.resolve_user_agent("antigravity/cli/1.4.6", pool=custom_pool),
                "CustomAgent/2.0"
            )

            # env AGY_USER_AGENT="desktop" overrides pool custom
            os.environ["AGY_USER_AGENT"] = "desktop"
            self.assertEqual(
                agy_pool.resolve_user_agent("antigravity/cli/1.4.6", pool=custom_pool),
                agy_pool.DESKTOP_UA
            )

            # invalid env value falls back to pool value
            os.environ["AGY_USER_AGENT"] = "bad\r\ninjection"
            self.assertEqual(
                agy_pool.resolve_user_agent("antigravity/cli/1.4.6", pool=custom_pool),
                "CustomAgent/2.0"
            )

    def test_manage_config_user_agent(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_USER_AGENT", None)
            self.save_accounts([account("a")])

            # manage_config("user_agent", "desktop") persists "desktop"
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                agy_pool.manage_config("user_agent", "desktop")
            self.assertIn("user_agent = desktop", buf.getvalue())
            pool = agy_pool.load_pool()
            self.assertEqual(pool.get("user_agent"), "desktop")

            # manage_config("ua", "auto") removes the key
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                agy_pool.manage_config("ua", "auto")
            self.assertIn("user_agent = auto", buf.getvalue())
            pool = agy_pool.load_pool()
            self.assertNotIn("user_agent", pool)

            # manage_config("ua", "bad\r\nvalue") raises SystemExit and leaves pool unchanged
            pool_before = agy_pool.load_pool()
            buf = io.StringIO()
            err_buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch("sys.stderr", err_buf):
                with self.assertRaises(SystemExit) as cm:
                    agy_pool.manage_config("ua", "bad\r\nvalue")
                self.assertEqual(cm.exception.code, 1)
            self.assertIn("[Error] Invalid User-Agent:", buf.getvalue())
            pool_after = agy_pool.load_pool()
            self.assertEqual(pool_before, pool_after)

            # query user_agent setting without value
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                agy_pool.manage_config("user_agent", None)
            self.assertIn("user_agent: auto", buf.getvalue())

    def test_proxy_user_agent_end_to_end(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_USER_AGENT", None)
            self.save_accounts([account("a")])

            # 1. Pool with user_agent="MyAgent/1.0"
            agy_pool.pool_transaction(lambda p: p.update(user_agent="MyAgent/1.0"))
            scenario = Scenario({"token-a": [(200, b"ok-a", {})]})
            proxy = self.start_proxy(scenario)
            status, _, _ = self.request(
                proxy,
                path="/v1internal:streamGenerateContent",
                headers={"User-Agent": "antigravity/cli/1.4.6 (aidev_client)"}
            )
            self.assertEqual(status, 200)
            self.assertEqual(len(scenario.calls), 1)
            upstream_headers = scenario.calls[0][2]
            self.assertEqual(upstream_headers.get("User-Agent"), "MyAgent/1.0")

            # 2. Without setting (auto mode): upstream receives client antigravity UA unchanged
            agy_pool.pool_transaction(lambda p: p.pop("user_agent", None))
            scenario2 = Scenario({"token-a": [(200, b"ok-a", {})]})
            proxy2 = self.start_proxy(scenario2)
            status, _, _ = self.request(
                proxy2,
                path="/v1internal:streamGenerateContent",
                headers={"User-Agent": "antigravity/cli/1.4.6 (aidev_client)"}
            )
            self.assertEqual(status, 200)
            self.assertEqual(len(scenario2.calls), 1)
            upstream_headers2 = scenario2.calls[0][2]
            self.assertEqual(upstream_headers2.get("User-Agent"), "antigravity/cli/1.4.6 (aidev_client)")

    def test_query_quota_sends_configured_user_agent(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_USER_AGENT", None)
            acc = account("q_acc")
            self.save_accounts([acc])

            captured_requests = []
            def fake_urlopen(req, timeout=10):
                captured_requests.append(req)
                resp_data = json.dumps({
                    "groups": [{
                        "buckets": [
                            {"bucketId": "gemini_5h", "remainingFraction": 0.85, "resetTime": "2026-10-23T20:00:00Z"},
                            {"bucketId": "gemini_weekly", "remainingFraction": 0.90, "resetTime": "2026-10-30T00:00:00Z"}
                        ]
                    }]
                }).encode()
                return io.BytesIO(resp_data)

            # 1. With desktop config in pool
            agy_pool.pool_transaction(lambda p: p.update(user_agent="desktop"))
            with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
                 mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=fake_urlopen):
                agy_pool.query_quota(acc)

            self.assertEqual([r.full_url.rsplit(":", 1)[-1] for r in captured_requests], ["retrieveUserQuotaSummary", "loadCodeAssist"])
            self.assertEqual({r.get_header("User-agent") for r in captured_requests}, {agy_pool.DESKTOP_UA})

            # 2. With env AGY_USER_AGENT override
            captured_requests.clear()
            os.environ["AGY_USER_AGENT"] = "EnvOverrideAgent/3.0"
            with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
                 mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=fake_urlopen):
                agy_pool.query_quota(acc)

            self.assertEqual([r.full_url.rsplit(":", 1)[-1] for r in captured_requests], ["retrieveUserQuotaSummary", "loadCodeAssist"])
            self.assertEqual({r.get_header("User-agent") for r in captured_requests}, {"EnvOverrideAgent/3.0"})

            # 3. Default / auto fallback
            captured_requests.clear()
            os.environ.pop("AGY_USER_AGENT", None)
            agy_pool.pool_transaction(lambda p: p.pop("user_agent", None))
            with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
                 mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=fake_urlopen):
                agy_pool.query_quota(acc)

            self.assertEqual([r.full_url.rsplit(":", 1)[-1] for r in captured_requests], ["retrieveUserQuotaSummary", "loadCodeAssist"])
            self.assertEqual({r.get_header("User-agent") for r in captured_requests}, {agy_pool.default_user_agent()})


    def _gen_payload(self, model="gemini-4-neon-medium", level="MEDIUM", max_tokens=262144):
        return {
            "model": model,
            "project": "p",
            "requestId": "r",
            "request": {
                "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                "generationConfig": {
                    "maxOutputTokens": max_tokens,
                    "thinkingConfig": {"includeThoughts": True, "thinkingLevel": level},
                },
            },
        }

    def test_build_fallback_request_auto_follows_account_ranking(self):
        auto = agy_pool.FALLBACK_AUTO
        high = json.dumps(self._gen_payload("gemini-4-neon-high", "HIGH")).encode()
        ranking = ("gemini-4-neon-high", "gemini-helium-high", "gemini-helium-xhigh",
                   "gemini-helium-medium", "gemini-helium-low", "gemini-4-hydrogen-high")
        new_body, original, target = agy_pool.build_fallback_request(high, auto, ranking=ranking)
        self.assertEqual((original, target), ("gemini-4-neon-high", "gemini-helium-high"))
        self.assertEqual(json.loads(new_body)["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")

        xhigh = json.dumps(self._gen_payload("gemini-4-neon-xhigh", "XHIGH")).encode()
        new_body, _, target = agy_pool.build_fallback_request(
            xhigh, auto, ranking=("gemini-helium-high", "gemini-helium-medium"))
        self.assertEqual(target, "gemini-helium-high")
        self.assertEqual(json.loads(new_body)["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")
        self.assertEqual(agy_pool.build_fallback_request(
            high, auto, ranking=("gemini-helium-medium", "gemini-helium-low"))[2], "gemini-helium-medium")
        low = json.dumps(self._gen_payload("gemini-4-neon-low", "LOW")).encode()
        self.assertEqual(agy_pool.build_fallback_request(
            low, auto, ranking=("gemini-helium-xhigh", "gemini-helium-high"))[2], "gemini-helium-high")

        self.assertIsNone(agy_pool.build_fallback_request(high, auto))
        self.assertIsNone(agy_pool.build_fallback_request(high, auto, ranking=("gemini-4-neon-medium",)))

        main = {"models": {m: {} for m in ("gemini-4-neon-high", "gemini-4-carbon-high", "gemini-helium-high",
                                           "gemini-helium-medium", "gemini-4-hydrogen-high")},
                "agentModelSorts": [{"groups": [{"modelIds": ["gemini-4-neon-high", "gemini-4-carbon-high",
                                                              "gemini-helium-high", "gemini-helium-medium",
                                                              "gemini-4-hydrogen-high"]}]}]}
        free = {"models": {"gemini-4-neon-disabled": {"disabled": True}, "gemini-4-carbon-high": {"disabled": True},
                           "gemini-helium-high": {}, "gemini-helium-medium": {}, "gemini-4-hydrogen-high": {}},
                "agentModelSorts": [{"groups": [{"modelIds": ["gemini-helium-high", "gemini-helium-medium",
                                                              "gemini-4-hydrogen-high", "gemini-4-carbon-high",
                                                              "gemini-4-neon-disabled"]}]}]}
        agy_pool._remember_account_models(account("main"), main)
        agy_pool._remember_account_models(account("free"), free)
        self.assertEqual(agy_pool.cached_account_ranking(account("free")),
                         ("gemini-helium-high", "gemini-helium-medium", "gemini-4-hydrogen-high"))
        self.assertEqual(agy_pool.shared_model_ranking(),
                         ("gemini-helium-high", "gemini-helium-medium", "gemini-4-hydrogen-high"))
        self.assertEqual(agy_pool.build_fallback_request(high, auto)[2], "gemini-helium-high")
        helium = json.dumps(self._gen_payload("gemini-helium-high", "HIGH")).encode()
        self.assertEqual(agy_pool.build_fallback_request(helium, auto)[2], "gemini-4-hydrogen-high")

    def test_proxy_model_404_without_any_model_list_passes_through(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_FALLBACK_MODEL", None)
            self.save_accounts([account("a")], active="a")
            bodies = []

            def by_path(handler):
                if "fetchAvailableModels" in handler.path:
                    handler.send_response(500)
                    handler.send_header("Content-Length", "3")
                    handler.send_header("Connection", "close")
                    handler.end_headers()
                    handler.wfile.write(b"err")
                else:
                    self._capture(bodies, 404, b"nf")(handler)

            proxy = self.start_proxy(Scenario({"*": [by_path for _ in range(4)]}))
            req = json.dumps(self._gen_payload()).encode()
            with mock.patch("sys.stderr", io.StringIO()):
                status, data, _ = self.request(proxy, path="/v1internal:streamGenerateContent?alt=sse", body=req)
            self.assertEqual((status, data), (404, b"nf"))
            self.assertEqual([b["model"] for b in bodies], ["gemini-4-neon-medium"])

    def test_build_fallback_request(self):
        body = json.dumps(self._gen_payload()).encode()
        new_body, original, target = agy_pool.build_fallback_request(body, "gemini-4-hydrogen")
        self.assertEqual((original, target), ("gemini-4-neon-medium", "gemini-4-hydrogen-medium"))
        data = json.loads(new_body)
        self.assertEqual(data["model"], "gemini-4-hydrogen-medium")
        self.assertEqual(data["request"]["generationConfig"]["maxOutputTokens"], 262144)
        self.assertEqual(data["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "MEDIUM")
        self.assertEqual(data["request"]["contents"], self._gen_payload()["request"]["contents"])

        agy_pool._MODEL_MAX_OUTPUT["gemini-4-hydrogen-medium"] = 1000
        capped_body, _, _ = agy_pool.build_fallback_request(body, "gemini-4-hydrogen")
        self.assertEqual(json.loads(capped_body)["request"]["generationConfig"]["maxOutputTokens"], 1000)
        agy_pool._MODEL_MAX_OUTPUT.clear()

        xhigh = json.dumps(self._gen_payload("gemini-4-neon-xhigh", "XHIGH", 1000)).encode()
        new_body, _, target = agy_pool.build_fallback_request(xhigh, "gemini-4-hydrogen")
        self.assertEqual(target, "gemini-4-hydrogen-xhigh")
        data = json.loads(new_body)
        self.assertEqual(data["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "XHIGH")
        self.assertEqual(data["request"]["generationConfig"]["maxOutputTokens"], 1000)

        new_body_dropped, _, target_dropped = agy_pool.build_fallback_request(
            xhigh, "gemini-4-hydrogen", available=frozenset({"gemini-4-hydrogen-high"})
        )
        self.assertEqual(target_dropped, "gemini-4-hydrogen-high")
        self.assertEqual(json.loads(new_body_dropped)["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")

        explicit_low = agy_pool.build_fallback_request(body, "gemini-4-hydrogen-low")
        self.assertEqual(explicit_low[2], "gemini-4-hydrogen-low")
        self.assertEqual(json.loads(explicit_low[0])["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "LOW")

        explicit_xhigh = agy_pool.build_fallback_request(body, "gemini-4-hydrogen-xhigh")
        self.assertEqual(explicit_xhigh[2], "gemini-4-hydrogen-xhigh")
        self.assertEqual(json.loads(explicit_xhigh[0])["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "XHIGH")

        hydrogen = json.dumps(self._gen_payload("gemini-4-hydrogen-high", "HIGH")).encode()
        self.assertIsNone(agy_pool.build_fallback_request(hydrogen, "gemini-4-hydrogen"))
        self.assertIsNone(agy_pool.build_fallback_request(hydrogen, "gemini-4-hydrogen-medium"))

        flash_body, _, flash_target = agy_pool.build_fallback_request(body, "gemini-3.8-flash")
        self.assertEqual(flash_target, "gemini-3.8-flash-medium")
        self.assertEqual(json.loads(flash_body)["model"], "gemini-3.8-flash-medium")

        self.assertIsNone(agy_pool.build_fallback_request(b"not json", "gemini-4-hydrogen"))
        self.assertIsNone(agy_pool.build_fallback_request(b'{"request": {}}', "gemini-4-hydrogen"))
        self.assertIsNone(agy_pool.build_fallback_request(body, None))

    def test_fallback_model_setting(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_FALLBACK_MODEL", None)
            self.save_accounts([account("a")])
            self.assertEqual(agy_pool.resolve_fallback_model(), agy_pool.FALLBACK_AUTO)

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                agy_pool.manage_config("fallback_model", "off")
            self.assertEqual(agy_pool.load_pool().get("fallback_model"), "off")
            self.assertIsNone(agy_pool.resolve_fallback_model())

            with mock.patch("sys.stdout", io.StringIO()):
                agy_pool.manage_config("fallback", "gemini-helium-high")
            self.assertEqual(agy_pool.resolve_fallback_model(), "gemini-helium-high")

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                with self.assertRaises(SystemExit):
                    agy_pool.manage_config("fallback_model", "bad model\r\n")
            self.assertIn("[Error] Invalid fallback model", buf.getvalue())
            self.assertEqual(agy_pool.load_pool().get("fallback_model"), "gemini-helium-high")

            with mock.patch("sys.stdout", io.StringIO()):
                agy_pool.manage_config("fallback_model", "auto")
            self.assertNotIn("fallback_model", agy_pool.load_pool())

            os.environ["AGY_FALLBACK_MODEL"] = "off"
            self.assertIsNone(agy_pool.resolve_fallback_model())

    def _capture(self, bodies, status, payload=b"ok"):
        def action(handler):
            bodies.append(json.loads(handler.body))
            handler.send_response(status)
            handler.send_header("Content-Length", str(len(payload)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(payload)
        return action

    def test_proxy_model_404_falls_back_on_same_account_and_caches(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_FALLBACK_MODEL", None)
            self.save_accounts([account("b")], active="b")
            agy_pool._ACCOUNT_MODELS["b"] = (
                time.time() + 600,
                frozenset({"gemini-4-neon-disabled", "gemini-helium-medium"}),
            )
            agy_pool._ACCOUNT_MODEL_RANKING["b"] = (time.time() + 600, ("gemini-helium-medium",))
            bodies = []
            not_found = b'{"error":{"code":404,"message":"Requested entity was not found.","status":"NOT_FOUND"}}'
            scenario = Scenario({"token-b": [
                self._capture(bodies, 404, not_found),
                self._capture(bodies, 200, b"helium-1"),
                self._capture(bodies, 200, b"helium-2"),
            ]})
            proxy = self.start_proxy(scenario)
            path = "/v1internal:streamGenerateContent?alt=sse"
            req = json.dumps(self._gen_payload()).encode()

            status, data, _ = self.request(proxy, path=path, body=req)
            self.assertEqual((status, data), (200, b"helium-1"))
            self.assertEqual([b["model"] for b in bodies], ["gemini-4-neon-medium", "gemini-helium-medium"])
            self.assertEqual(bodies[1]["request"]["generationConfig"]["maxOutputTokens"], 262144)
            self.assertTrue(agy_pool.is_model_unavailable(account("b"), "gemini-4-neon-medium"))

            status, data, _ = self.request(proxy, path=path, body=req)
            self.assertEqual((status, data), (200, b"helium-2"))
            self.assertEqual(len(bodies), 3)
            self.assertEqual(bodies[2]["model"], "gemini-helium-medium")

            self.assertFalse(agy_pool.is_model_unavailable(account("b"), "gemini-4-neon-medium",
                                                            now=time.time() + agy_pool.MODEL_UNAVAILABLE_TTL + 1))

    def test_proxy_model_fallback_keeps_capable_account_and_respects_off(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_FALLBACK_MODEL", None)
            self.save_accounts([account("a")])
            bodies = []
            scenario = Scenario({"token-a": [self._capture(bodies, 200, b"neon")]})
            proxy = self.start_proxy(scenario)
            req = json.dumps(self._gen_payload()).encode()
            status, data, _ = self.request(proxy, path="/v1internal:streamGenerateContent?alt=sse", body=req)
            self.assertEqual((status, data), (200, b"neon"))
            self.assertEqual([b["model"] for b in bodies], ["gemini-4-neon-medium"])

            agy_pool._ACCOUNT_MODELS["a"] = (time.time() + 600, frozenset({"gemini-4-neon-disabled"}))
            agy_pool.pool_transaction(lambda p: p.update(fallback_model="off"))
            bodies2 = []
            scenario2 = Scenario({"token-a": [self._capture(bodies2, 404, b"nf"), self._capture(bodies2, 200, b"x")]})
            proxy2 = self.start_proxy(scenario2)
            status, data, _ = self.request(proxy2, path="/v1internal:streamGenerateContent?alt=sse", body=req)
            self.assertEqual((status, data), (404, b"nf"))
            self.assertEqual(len(bodies2), 1)

            agy_pool.pool_transaction(lambda p: p.pop("fallback_model", None))
            bodies3 = []
            scenario3 = Scenario({"token-a": [self._capture(bodies3, 404, b"nf")]})
            proxy3 = self.start_proxy(scenario3)
            status, _, _ = self.request(proxy3, path="/v1internal:loadCodeAssist", body=req)
            self.assertEqual(status, 404)
            self.assertEqual(len(bodies3), 1)

    def test_proxy_transient_404_retries_on_next_account(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_FALLBACK_MODEL", None)
            self.save_accounts([account("a"), account("b")], active="a")
            for acc_id in ("a", "b"):
                agy_pool._ACCOUNT_MODELS[acc_id] = (time.time() + 600, frozenset({"gemini-4-neon-medium"}))

            bodies = []
            not_found = b'{"error":{"code":404,"message":"Requested entity was not found.","status":"NOT_FOUND"}}'
            actions = [
                self._capture(bodies, 404, not_found),
                self._capture(bodies, 200, b"ok-next"),
            ]

            def dispatch(handler):
                actions.pop(0)(handler)

            scenario = Scenario({"*": [dispatch, dispatch]})
            proxy = self.start_proxy(scenario)
            req = json.dumps(self._gen_payload()).encode()

            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                status, data, _ = self.request(proxy, path="/v1internal:streamGenerateContent?alt=sse", body=req)

            self.assertEqual((status, data), (200, b"ok-next"))
            self.assertEqual([b["model"] for b in bodies], ["gemini-4-neon-medium", "gemini-4-neon-medium"])
            self.assertFalse(agy_pool.is_model_unavailable(account("a"), "gemini-4-neon-medium"))
            self.assertFalse(agy_pool.is_model_unavailable(account("b"), "gemini-4-neon-medium"))
            logs = err_buf.getvalue()
            self.assertIn("[TRANSIENT 404]", logs)
            self.assertIn("Requested entity was not found.", logs)

    def test_proxy_transient_404_caps_retries_and_passes_through(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_FALLBACK_MODEL", None)
            accounts = [account(acc_id) for acc_id in ("a", "b", "c", "d")]
            self.save_accounts(accounts, active="a")
            for acc_id in ("a", "b", "c", "d"):
                agy_pool._ACCOUNT_MODELS[acc_id] = (time.time() + 600, frozenset({"gemini-4-neon-medium"}))

            bodies = []
            not_found = b'{"error":{"code":404,"message":"Requested entity was not found.","status":"NOT_FOUND"}}'
            scenario = Scenario({"*": [self._capture(bodies, 404, not_found) for _ in range(4)]})
            proxy = self.start_proxy(scenario)
            req = json.dumps(self._gen_payload()).encode()

            status, _, _ = self.request(proxy, path="/v1internal:streamGenerateContent?alt=sse", body=req)
            self.assertEqual(status, 404)
            self.assertEqual(len(bodies), 1 + agy_pool.TRANSIENT_404_RETRIES)
            for acc in accounts:
                self.assertFalse(agy_pool.is_model_unavailable(acc, "gemini-4-neon-medium"))

    def test_proxy_live_model_list_populates_cache_and_caps_output(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_FALLBACK_MODEL", None)
            self.save_accounts([account("a")], active="a")
            gen_bodies = []
            gen_statuses = [
                (404, b'{"error":{"code":404,"message":"Not found","status":"NOT_FOUND"}}'),
                (200, b"helium-1"),
                (200, b"helium-2"),
            ]
            model_list = json.dumps({
                "models": {
                    "gemini-helium-medium": {"maxOutputTokens": 1000},
                    "gemini-4-neon-disabled": {"disabled": True},
                },
                "agentModelSorts": [{"displayName": "Recommended", "groups": [
                    {"modelIds": ["gemini-4-neon-disabled", "gemini-helium-medium"]}]}],
            }).encode()

            def by_path(handler):
                if "fetchAvailableModels" in handler.path:
                    handler.send_response(200)
                    handler.send_header("Content-Length", str(len(model_list)))
                    handler.send_header("Connection", "close")
                    handler.end_headers()
                    handler.wfile.write(model_list)
                else:
                    status, payload = gen_statuses.pop(0)
                    self._capture(gen_bodies, status, payload)(handler)

            scenario = Scenario({"*": [by_path for _ in range(5)]})
            proxy = self.start_proxy(scenario)
            path = "/v1internal:streamGenerateContent?alt=sse"
            req = json.dumps(self._gen_payload()).encode()

            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                status, data, _ = self.request(proxy, path=path, body=req)

            self.assertEqual((status, data), (200, b"helium-1"))
            self.assertEqual([b["model"] for b in gen_bodies], ["gemini-4-neon-medium", "gemini-helium-medium"])
            self.assertEqual(gen_bodies[1]["request"]["generationConfig"]["maxOutputTokens"], 1000)
            self.assertIn("gemini-helium-medium", agy_pool.cached_account_models(account("a")))
            self.assertEqual(agy_pool.cached_account_ranking(account("a")), ("gemini-helium-medium",))
            self.assertIn("not in account model list", err_buf.getvalue())

            fetch_calls_before = sum(1 for _, p, _ in scenario.calls if "fetchAvailableModels" in p)
            self.assertEqual(fetch_calls_before, 1)

            status, data, _ = self.request(proxy, path=path, body=req)
            self.assertEqual((status, data), (200, b"helium-2"))
            self.assertEqual(len(gen_bodies), 3)
            self.assertEqual(gen_bodies[2]["model"], "gemini-helium-medium")
            fetch_calls_after = sum(1 for _, p, _ in scenario.calls if "fetchAvailableModels" in p)
            self.assertEqual(fetch_calls_after, 1)

    def test_proxy_model_list_unavailable_falls_back_to_shared_ranking(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_FALLBACK_MODEL", None)
            self.save_accounts([account("a")], active="a")
            agy_pool._ACCOUNT_MODEL_RANKING["other"] = (time.time() + 600, ("gemini-helium-high", "gemini-helium-medium"))
            gen_bodies = []
            gen_statuses = [(404, b"nf"), (200, b"helium-ok")]

            def by_path(handler):
                if "fetchAvailableModels" in handler.path:
                    handler.send_response(500)
                    handler.send_header("Content-Length", "3")
                    handler.send_header("Connection", "close")
                    handler.end_headers()
                    handler.wfile.write(b"err")
                else:
                    status, payload = gen_statuses.pop(0)
                    self._capture(gen_bodies, status, payload)(handler)

            scenario = Scenario({"*": [by_path for _ in range(4)]})
            proxy = self.start_proxy(scenario)
            req = json.dumps(self._gen_payload()).encode()

            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                status, data, _ = self.request(proxy, path="/v1internal:streamGenerateContent?alt=sse", body=req)

            self.assertEqual((status, data), (200, b"helium-ok"))
            self.assertEqual([b["model"] for b in gen_bodies], ["gemini-4-neon-medium", "gemini-helium-medium"])
            self.assertIn("model list unavailable", err_buf.getvalue())

    def test_proxy_fallback_model_request_404_not_rewritten(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_FALLBACK_MODEL", None)
            self.save_accounts([account("a")], active="a")
            agy_pool._ACCOUNT_MODELS["a"] = (time.time() + 600, frozenset({"gemini-4-neon-medium"}))

            bodies = []
            scenario = Scenario({"*": [self._capture(bodies, 404, b"nf"), self._capture(bodies, 200, b"unused")]})
            proxy = self.start_proxy(scenario)
            req = json.dumps(self._gen_payload("gemini-helium-medium", "MEDIUM")).encode()

            status, data, _ = self.request(proxy, path="/v1internal:streamGenerateContent?alt=sse", body=req)
            self.assertEqual((status, data), (404, b"nf"))
            self.assertEqual([b["model"] for b in bodies], ["gemini-helium-medium"])

    def test_query_quota_license_403_discards_expired_and_other_windows(self):
        now = time.time()
        past_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
        future_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3600))
        future_7d_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 7 * 86400))

        acc = account("acc_free")
        acc["last_quota"] = {
            "gemini_weekly": {"fraction": 0.9, "reset_time": past_iso},
            "third_party_5h": {"fraction": 0.5, "reset_time": future_iso},
            "third_party_weekly": {"fraction": 0.6, "reset_time": future_iso},
            "gemini_5h": {"fraction": 0.4, "reset_time": future_iso},
        }
        self.save_accounts([acc])

        primary_err = urllib.error.HTTPError(
            "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
            403, "Forbidden", {},
            io.BytesIO(
                b'{"error":{"code":403,"message":"You do not have a valid license of this product.","status":"PERMISSION_DENIED"}}'
            ),
        )
        fallback_resp = mock.MagicMock()
        fallback_resp.__enter__.return_value = fallback_resp
        fallback_resp.read.return_value = json.dumps({
            "models": {
                "gemini-4-hydrogen-high": {
                    "quotaInfo": {"remainingFraction": 0.8, "resetTime": future_7d_iso}
                }
            },
            "defaultAgentModelId": "gemini-4-hydrogen-high",
        }).encode()

        with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=[primary_err, fallback_resp]):
            res = agy_pool.query_quota(acc)

        self.assertEqual(res.get("plan"), "free")
        self.assertEqual(res["gemini_5h"]["fraction"], 0.8)
        self.assertNotIn("gemini_weekly", res)
        self.assertNotIn("third_party_5h", res)
        self.assertNotIn("third_party_weekly", res)
        self.assertNotIn(acc.get("status"), ("auth_error", "validation_required"))
        self.assertEqual(agy_pool.quota_freshness(acc)["class"], "fresh")

    def test_query_quota_license_403_discards_future_cached_weekly(self):
        now = time.time()
        future_3d_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3 * 86400))
        future_7d_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 7 * 86400))

        acc = account("acc_free_future")
        acc["last_quota"] = {
            "gemini_weekly": {"fraction": 0.9, "reset_time": future_3d_iso},
            "third_party_5h": {"fraction": 0.5, "reset_time": future_3d_iso},
            "third_party_weekly": {"fraction": 0.7, "reset_time": future_3d_iso},
        }
        self.save_accounts([acc])

        primary_err = urllib.error.HTTPError(
            "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
            403, "Forbidden", {},
            io.BytesIO(
                b'{"error":{"code":403,"message":"You do not have a valid license of this product.","status":"PERMISSION_DENIED"}}'
            ),
        )
        fallback_resp = mock.MagicMock()
        fallback_resp.__enter__.return_value = fallback_resp
        fallback_resp.read.return_value = json.dumps({
            "models": {
                "gemini-4-hydrogen-high": {
                    "quotaInfo": {"remainingFraction": 0.8, "resetTime": future_7d_iso}
                }
            },
            "defaultAgentModelId": "gemini-4-hydrogen-high",
        }).encode()

        with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", side_effect=[primary_err, fallback_resp]):
            res = agy_pool.query_quota(acc)

        self.assertEqual(res.get("plan"), "free")
        self.assertEqual(res["gemini_5h"]["fraction"], 0.8)
        self.assertNotIn("gemini_weekly", res)
        self.assertNotIn("third_party_5h", res)
        self.assertNotIn("third_party_weekly", res)
        stored_quota = agy_pool.load_pool()["accounts"][0]["last_quota"]
        self.assertEqual(stored_quota.get("plan"), "free")
        self.assertNotIn("gemini_weekly", stored_quota)

    def test_query_quota_successful_summary_clears_free_plan(self):
        now = time.time()
        future_5h_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 5 * 3600))
        future_7d_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 7 * 86400))

        acc = account("acc_upgraded")
        acc["last_quota"] = {
            "plan": "free",
            "gemini_5h": {"fraction": 0.8, "reset_time": future_7d_iso},
            "updated_at": int(now),
        }
        self.save_accounts([acc])

        summary_resp = mock.MagicMock()
        summary_resp.__enter__.return_value = summary_resp
        summary_resp.read.return_value = json.dumps({
            "groups": [{
                "buckets": [
                    {
                        "bucketId": "gemini-5h",
                        "window": "5h",
                        "remainingFraction": 0.9,
                        "resetTime": future_5h_iso,
                    },
                    {
                        "bucketId": "gemini-weekly",
                        "window": "weekly",
                        "remainingFraction": 0.95,
                        "resetTime": future_7d_iso,
                    },
                ]
            }]
        }).encode()

        with mock.patch.object(agy_pool, "refresh_token", return_value="test-token"), \
             mock.patch.object(agy_pool.urllib.request, "urlopen", return_value=summary_resp):
            res = agy_pool.query_quota(acc)

        self.assertNotIn("plan", res)
        self.assertNotIn("plan", acc["last_quota"])
        self.assertNotIn("plan", agy_pool.load_pool()["accounts"][0]["last_quota"])
        self.assertEqual(res["gemini_5h"]["fraction"], 0.9)
        self.assertEqual(res["gemini_weekly"]["fraction"], 0.95)

    def test_cached_quota_state_drops_expired_windows_and_guards_legacy(self):
        now = time.time()
        past_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
        future_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3600))

        state = agy_pool._cached_quota_state({
            "plan": "free",
            "gemini_5h": {"fraction": 0.8, "reset_time": future_iso},
            "gemini_weekly": {"fraction": 0.9, "reset_time": past_iso},
            "third_party_5h": {"fraction": 0.5, "reset_time": past_iso},
            "third_party_weekly": {"fraction": 0.7, "reset_time": future_iso},
        })
        self.assertEqual(state.get("plan"), "free")
        self.assertEqual(state["gemini_5h"], {"fraction": 0.8, "reset_time": future_iso})
        self.assertEqual(state["third_party_weekly"], {"fraction": 0.7, "reset_time": future_iso})
        self.assertNotIn("gemini_weekly", state)
        self.assertNotIn("third_party_5h", state)

        legacy_state = agy_pool._cached_quota_state({
            "remaining_fraction": 0.5,
            "reset_time": future_iso,
        })
        self.assertEqual(legacy_state["gemini_5h"], {"fraction": 0.5, "reset_time": future_iso})
        self.assertEqual(legacy_state["gemini_weekly"], {"fraction": 0.5, "reset_time": future_iso})

        expired_with_legacy = agy_pool._cached_quota_state({
            "gemini_5h": {"fraction": 0.4, "reset_time": past_iso},
            "gemini_weekly": {"fraction": 0.6, "reset_time": past_iso},
            "remaining_fraction": 0.5,
            "reset_time": future_iso,
        })
        self.assertEqual(expired_with_legacy, {})

    def test_is_license_error_predicate(self):
        license_body = b'{"error":{"code":403,"message":"You do not have a valid license of this product.","status":"PERMISSION_DENIED"}}'
        self.assertTrue(agy_pool._is_license_error(403, license_body))
        self.assertTrue(agy_pool._is_license_error(403, license_body.decode("utf-8")))
        self.assertTrue(agy_pool._is_license_error(403, "Account lacks a VALID LICENSE"))
        self.assertFalse(agy_pool._is_license_error(403, b'{"error":{"status":"PERMISSION_DENIED"}}'))
        self.assertFalse(agy_pool._is_license_error(403, b'{"error":{"message":"SUBSCRIPTION_REQUIRED"}}'))
        self.assertFalse(agy_pool._is_license_error(401, license_body))
        self.assertFalse(agy_pool._is_license_error(429, license_body))

    def test_list_accounts_renders_free_tier_and_normal_accounts(self):
        now = time.time()
        future_5h_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 4 * 3600))
        future_7d_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 7 * 86400))

        free_acc = account("free_acc")
        free_acc["name"] = "FreeUser"
        free_acc["last_quota"] = {
            "plan": "free",
            "gemini_5h": {"fraction": 0.8, "reset_time": future_7d_iso},
            "updated_at": int(now),
        }

        paid_acc = account("paid_acc")
        paid_acc["name"] = "PaidUser"
        paid_acc["last_quota"] = {
            "gemini_5h": {"fraction": 0.6, "reset_time": future_5h_iso},
            "gemini_weekly": {"fraction": 0.9, "reset_time": future_7d_iso},
            "updated_at": int(now),
        }

        self.save_accounts([free_acc, paid_acc], active="free_acc")
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), \
             mock.patch.object(agy_pool, "is_daemon_running", return_value=False), \
             mock.patch.object(agy_pool, "_safe_quota"):
            agy_pool.list_accounts()

        clean = agy_pool._ANSI_ESCAPE_RE.sub("", buf.getvalue())
        free_start = clean.index("[1] FreeUser")
        paid_start = clean.index("[2] PaidUser")
        free_block = clean[free_start:paid_start]
        paid_block = clean[paid_start:]

        self.assertIn("Gemini Free:", free_block)
        self.assertIn("N/A (free tier)", free_block)
        self.assertNotIn("Gemini 5-Hour:", free_block)
        self.assertIn("Gemini 5-Hour:", paid_block)
        self.assertNotIn("Gemini Free:", paid_block)

    def test_compute_capacity_state_free_tier_uses_7d_window(self):
        now = time.time()
        reset_3_5d_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3.5 * 86400))

        free_acc = account("free_cap")
        free_acc["last_quota"] = {
            "plan": "free",
            "gemini_5h": {"fraction": 0.6, "reset_time": reset_3_5d_iso},
        }
        cap_free = agy_pool.compute_capacity_state(free_acc, now=now)
        self.assertAlmostEqual(cap_free["r5"], 0.5, places=4)
        self.assertAlmostEqual(cap_free["pace5"], 0.1, places=4)
        self.assertEqual(cap_free["known_window_count"], 2)

        paid_partial = account("paid_partial")
        paid_partial["last_quota"] = {
            "gemini_5h": {"fraction": 0.6, "reset_time": reset_3_5d_iso},
        }
        cap_paid = agy_pool.compute_capacity_state(paid_partial, now=now)
        self.assertEqual(cap_paid["r5"], 1.0)
        self.assertEqual(cap_paid["known_window_count"], 1)

    def test_order_candidates_max_quota_free_tier_pace_ranking(self):
        now = time.time()
        def iso_at(offset_sec):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + offset_sec))

        paid_pos = account("paid_pos")
        paid_pos["last_quota"] = {
            "gemini_5h": {"fraction": 0.9, "reset_time": iso_at(2.5 * 3600)},
            "gemini_weekly": {"fraction": 0.9, "reset_time": iso_at(3.5 * 86400)},
            "updated_at": int(now),
        }

        free_full = account("free_full")
        free_full["last_quota"] = {
            "plan": "free",
            "gemini_5h": {"fraction": 1.0, "reset_time": iso_at(7 * 86400)},
            "updated_at": int(now),
        }

        paid_neg = account("paid_neg")
        paid_neg["last_quota"] = {
            "gemini_5h": {"fraction": 0.2, "reset_time": iso_at(4.5 * 3600)},
            "gemini_weekly": {"fraction": 0.3, "reset_time": iso_at(6 * 86400)},
            "updated_at": int(now),
        }

        ordered = agy_pool.order_candidates(
            [paid_neg, free_full, paid_pos],
            strategy="max_quota",
            now=now,
            in_flight_counts={},
        )
        self.assertEqual([a["id"] for a in ordered], ["paid_pos", "free_full", "paid_neg"])

    def test_order_candidates_least_used_free_tier_equal_hits(self):
        now = time.time()
        def iso_at(offset_sec):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + offset_sec))

        paid_pos = account("paid_pos")
        paid_pos["gen_count"] = 5
        paid_pos["last_quota"] = {
            "gemini_5h": {"fraction": 0.9, "reset_time": iso_at(2.5 * 3600)},
            "gemini_weekly": {"fraction": 0.9, "reset_time": iso_at(3.5 * 86400)},
            "updated_at": int(now),
        }

        free_full = account("free_full")
        free_full["gen_count"] = 5
        free_full["last_quota"] = {
            "plan": "free",
            "gemini_5h": {"fraction": 1.0, "reset_time": iso_at(7 * 86400)},
            "updated_at": int(now),
        }

        paid_neg = account("paid_neg")
        paid_neg["gen_count"] = 5
        paid_neg["last_quota"] = {
            "gemini_5h": {"fraction": 0.2, "reset_time": iso_at(4.5 * 3600)},
            "gemini_weekly": {"fraction": 0.3, "reset_time": iso_at(6 * 86400)},
            "updated_at": int(now),
        }

        ordered = agy_pool.order_candidates(
            [paid_neg, free_full, paid_pos],
            strategy="least_used",
            now=now,
            in_flight_counts={},
        )
        ids = [a["id"] for a in ordered]
        self.assertEqual(ids, ["paid_pos", "free_full", "paid_neg"])
        self.assertLess(ids.index("free_full"), ids.index("paid_neg"))

        free_full["gen_count"] = 1
        ordered_hits = agy_pool.order_candidates(
            [paid_neg, free_full, paid_pos],
            strategy="least_used",
            now=now,
            in_flight_counts={},
        )
        self.assertEqual([a["id"] for a in ordered_hits], ["free_full", "paid_pos", "paid_neg"])

    def test_simulate_quota_runway_free_tier_weekly_bottleneck(self):
        now = time.time()
        reset_3d_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3 * 86400))

        free_acc = account("free_only")
        free_acc["last_quota"] = {
            "plan": "free",
            "gemini_5h": {"fraction": 0.5, "reset_time": reset_3d_iso},
            "updated_at": int(now),
        }
        free_res = agy_pool.simulate_quota_runway(
            {"accounts": [free_acc], "strategy": "max_quota"},
            pace_gens_per_hour=30.0,
            now=now,
        )
        free_runway = free_res["current_runway"]
        self.assertIsNotNone(free_runway["first_stall_sec"])
        self.assertEqual(free_runway["first_stall_cause"], "weekly")
        self.assertFalse(free_runway["is_sustainable_weekly"])
        self.assertIsNotNone(free_runway["weekly_exhaust_sec"])
        self.assertTrue(free_runway["is_sustainable_5h"])
        self.assertIsNone(free_runway["first_empty_acc_id"])
        self.assertEqual(free_res["accounts_forecast"][0]["qw_pct"], 50.0)
        self.assertLess(free_res["accounts_forecast"][0]["resetw_in_sec"], 4 * 86400)

        paid_acc = account("paid_only")
        paid_acc["last_quota"] = {
            "gemini_5h": {"fraction": 0.5, "reset_time": reset_3d_iso},
            "updated_at": int(now),
        }
        paid_res = agy_pool.simulate_quota_runway(
            {"accounts": [paid_acc], "strategy": "max_quota"},
            pace_gens_per_hour=30.0,
            now=now,
        )
        paid_runway = paid_res["current_runway"]
        self.assertEqual(paid_runway["first_stall_cause"], "5h")
        self.assertFalse(paid_runway["is_sustainable_5h"])
        self.assertEqual(paid_runway["first_empty_acc_id"], "paid_only")
        self.assertTrue(paid_runway["is_sustainable_weekly"])
        self.assertIsNone(paid_runway["weekly_exhaust_sec"])
        self.assertEqual(paid_res["accounts_forecast"][0]["q5_pct"], 50.0)
        self.assertEqual(paid_res["accounts_forecast"][0]["qw_pct"], 100.0)
        self.assertGreater(paid_res["accounts_forecast"][0]["resetw_in_sec"], 6 * 86400)


if __name__ == "__main__":
    unittest.main()

