"""Real AuthService and HTTP routes against version-pinned synthetic files."""
from datetime import UTC, datetime, timedelta
import secrets
import tempfile
from threading import Thread
from time import monotonic, sleep
import unittest

from fastapi.testclient import TestClient
from fixture_store import prepare, catalog, display
from service import create_app, assert_isolated_imports


class HttpBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        prepare(cls.temp.name)
        cls.groups = catalog(cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.app = create_app(self.temp.name, secrets.token_hex(32))
        self.client = TestClient(self.app)
        self.auth = self.app.state.auth
        self.headers = self.token("fixture-owner")

    def tearDown(self):
        self.client.close()

    def token(self, username, issued=None):
        return {"Authorization": "Bearer " + self.auth.create_session_token(username=username, issued_at=issued)}

    def path(self, label, env="production", rev=None, kind="history"):
        return f"/{kind}/{env}/{label}/{rev or self.groups[label]['revision']}"

    def test_auth_and_real_group_checks_before_worker(self):
        path = self.path("complete")
        tests = [
            (path, {}, 401),
            (path, {"Authorization": "Bearer not-a-token"}, 401),
            (path, self.token("fixture-unlisted"), 403),
            (path, self.token("fixture-owner", datetime.now(UTC)-timedelta(seconds=120)), 401),
            (path, self.token("fixture-other"), 403),
            (path, self.token("fixture-denied-environment"), 403),
            (self.path("foreign"), self.headers, 403),
            (self.path("complete", env="development"), self.headers, 403),
            (self.path("complete", rev="stale"), self.headers, 403),
            (path+"?record_ids=unauthorized", self.headers, 403),
        ]
        for p,h,expected in tests:
            with self.subTest(path=p,expected=expected):
                r=self.client.get(p,headers=h)
                self.assertEqual(r.status_code, expected)
                self.assertEqual(r.json(), {"detail":"Historical display unavailable"})
        self.assertEqual(self.app.state.boundary.worker_starts,0)
        self.assertEqual(self.client.post(path,headers=self.headers).status_code,405)
        self.assertEqual(self.client.get("/api/operations/runs",headers=self.headers).status_code,404)
        assert_isolated_imports()

    def test_real_versioned_fixture_and_minimal_display(self):
        for label,status,count,shown in (("complete","complete",2,2),("partial","partial",26,25),
                                         ("corrupt","unavailable",None,0),("absent","unavailable",None,0)):
            with self.subTest(label=label):
                r=self.client.get(self.path(label),headers=self.headers)
                self.assertEqual(r.status_code, 200)
                out=r.json()
                self.assertEqual((out["status"],out["recordCount"],out["displayedCount"]),(status,count,shown))
                for row in out["records"]:
                    self.assertEqual(set(row["record"]),set(display.DISPLAY_FIELDS))
                if status=="unavailable":
                    self.assertEqual(out,display.unavailable())
        r=self.client.get(self.path("partial",kind="view"),headers=self.headers)
        self.assertIn("Showing 25 of 26 verified linked records",r.text)
        self.assertIn("SYNTHETIC HTTP STAGING",r.text)
        self.assertNotIn("source_payload",r.text)

    def test_deadline_busy_and_recovery(self):
        boundary=self.app.state.boundary
        boundary.timeout=1
        first=[]
        thread=Thread(target=lambda:first.append(
            self.client.get(self.path("slow"),headers=self.headers).json()))
        thread.start()
        try:
            deadline=monotonic()+1
            while boundary.worker_starts==0 and monotonic()<deadline:
                sleep(.01)
            self.assertEqual(boundary.worker_starts,1)
            busy=self.client.get(self.path("complete"),headers=self.headers)
            self.assertEqual(busy.json(),display.unavailable())
            self.assertEqual(boundary.worker_starts,1)
        finally:
            thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(first,[display.unavailable()])
        boundary.timeout=8
        self.assertEqual(self.client.get(self.path("complete"),headers=self.headers).json()["status"],"complete")

    def test_expiry_during_verified_worker(self):
        self.auth.token_ttl_seconds=1
        headers=self.token("fixture-owner")
        response=self.client.get(self.path("delayed"),headers=headers)
        self.assertEqual(response.status_code,401)
        self.assertEqual(response.json(),{"detail":"Historical display unavailable"})
        self.assertEqual(self.app.state.boundary.worker_starts,1)


if __name__=="__main__":
    unittest.main()
