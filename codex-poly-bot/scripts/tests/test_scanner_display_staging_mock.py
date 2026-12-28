"""Synthetic tests for boundary and read-only display; no actual auth or network."""
from copy import deepcopy
from dataclasses import replace
from threading import Event, Thread
from time import monotonic
import sys
import unittest

from scanner_display_staging_mock import (
    display, Session, Fixture, Gateway, DISPLAY_PERMISSION, synthetic_group,
    render_panel, render_document, worker_for_test,
)


class MockGateway(unittest.TestCase):
    def setUp(self):
        self.session = Session("fixture-owner", frozenset({DISPLAY_PERMISSION}),
                               frozenset({"production"}), monotonic() + 60)
        self.request = dict(group="fixture-group", environment="production", revision=1)
        self.calls = []
        self.catalog = {"fixture-group": synthetic_group(),
                        "foreign-group": synthetic_group(subject="another-fixture-owner"),
                        "partial-group": synthetic_group(count=26, mode=Fixture.PARTIAL),
                        "corrupt-group": synthetic_group(mode=Fixture.CORRUPT),
                        "slow-group": synthetic_group(mode=Fixture.SLOW),
                        "malformed-group": synthetic_group(mode=Fixture.MALFORMED)}
        self.gate = Gateway(self.catalog, worker=self.worker)

    def worker(self, fixture, timeout):
        self.calls.append(fixture)
        return worker_for_test(fixture, timeout)

    def read(self, group="fixture-group", session=None):
        return self.gate.read(session=self.session if session is None else session,
                              request={**self.request, "group": group})

    def test_scope_denial_and_untrusted_request_before_worker(self):
        denied = [None, Session("other", self.session.permissions, self.session.environments, monotonic()+60),
                  Session(self.session.subject, frozenset(), self.session.environments, monotonic()+60),
                  Session(self.session.subject, self.session.permissions, frozenset({"development"}), monotonic()+60),
                  Session(self.session.subject, self.session.permissions, self.session.environments, monotonic()-1)]
        for s in denied:
            self.assertEqual(self.gate.read(session=s, request=self.request), display.unavailable())
        for req in ({**self.request, "environment": "development"},
                    {**self.request, "revision": 2}, {**self.request, "revision": True},
                    {**self.request, "group": "absent"}, {**self.request, "group": "foreign-group"},
                    {**self.request, "record_ids": ["injected"]}, {**self.request, "object_key": "injected"}):
            self.assertEqual(self.gate.read(session=self.session, request=req), display.unavailable())
        self.assertEqual(self.calls, [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "OS-bounded synthetic child")
    def test_real_mock_children_and_render_states(self):
        complete = self.read()
        partial = self.read("partial-group")
        corrupt = self.read("corrupt-group")
        malformed = self.read("malformed-group")
        self.assertEqual((complete["status"], complete["recordCount"]), ("complete", 2))
        self.assertEqual((partial["status"], partial["recordCount"], partial["displayedCount"]), ("partial", 26, 25))
        self.assertEqual(corrupt, display.unavailable())
        self.assertEqual(malformed, display.unavailable())
        document = render_document([complete, partial, corrupt])
        for label in ("Complete history", "Partial display", "History unavailable",
                      "Showing 25 of 26 verified linked records", "1 omitted by the display limit",
                      "No historical details are shown", "SYNTHETIC STAGING MOCK"):
            self.assertIn(label, document)
        self.assertNotIn("source_payload", document)
        self.assertNotIn("metrics", document)
        self.assertEqual(render_panel(corrupt).count("<tr>"), 0)
        # Test rendering of hostile fixture text as text rather than markup.
        hostile = deepcopy(complete)
        hostile["records"][0]["record"]["display_name"] = "<script>alert(1)</script>"
        self.assertNotIn("<script>", render_panel(hostile))
        self.assertIn("&lt;script&gt;", render_panel(hostile))

    @unittest.skipUnless(sys.platform.startswith("linux"), "OS-bounded synthetic child")
    def test_deadline_and_slot_recovers(self):
        self.gate = Gateway(self.catalog, worker=self.worker, timeout=0.25)
        start = monotonic()
        self.assertEqual(self.read("slow-group"), display.unavailable())
        self.assertLess(monotonic()-start, 3)  # comfortably above synthetic deadline
        self.assertEqual(self.calls, [Fixture.SLOW])
        # Explicitly prove a failed/deadline request releases the concurrency slot.
        self.gate._timeout = 15
        self.assertEqual(self.read()["status"], "complete")
        self.assertEqual(self.calls, [Fixture.SLOW, Fixture.COMPLETE])

    def test_concurrency_backpressure_and_release(self):
        entered, release = Event(), Event()
        calls = []
        def blocked(fixture, timeout):
            calls.append(fixture)
            entered.set()
            release.wait(3)
            return display.unavailable()
        gate = Gateway(self.catalog, worker=blocked)
        result = []
        t = Thread(target=lambda: result.append(gate.read(session=self.session, request=self.request)))
        t.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(gate.read(session=self.session, request=self.request), display.unavailable())
            self.assertEqual(calls, [Fixture.COMPLETE])
        finally:
            release.set()
            t.join(3)
        self.assertFalse(t.is_alive())
        self.assertEqual(result, [display.unavailable()])
        self.assertEqual(gate.read(session=self.session, request=self.request), display.unavailable())
        self.assertEqual(calls, [Fixture.COMPLETE, Fixture.COMPLETE])

    @unittest.skipUnless(sys.platform.startswith("linux"), "OS-bounded synthetic child")
    def test_worker_mismatch_and_permission_expiry_fail_closed(self):
        good = self.read()
        for mutate in (lambda v: v["records"][0].update(id="different"),
                       lambda v: v["records"][0]["record"].update(metrics={"anything": 1}),
                       lambda v: v.update(recordCount=3),
                       lambda v: v["records"].reverse()):
            value = deepcopy(good)
            mutate(value)
            gate = Gateway(self.catalog, worker=lambda *_: value)
            self.assertEqual(gate.read(session=self.session, request=self.request), display.unavailable())
        now = [100]
        session = Session("fixture-owner", self.session.permissions, self.session.environments, 101)
        def expire(*_):
            now[0] = 102
            return good
        gate = Gateway(self.catalog, worker=expire, clock=lambda: now[0])
        self.assertEqual(gate.read(session=session, request=self.request), display.unavailable())

        def revise(*_):
            gate._catalog["fixture-group"] = replace(gate._catalog["fixture-group"], revision=2)
            return good
        gate = Gateway(self.catalog, worker=revise)
        self.assertEqual(gate.read(session=self.session, request=self.request), display.unavailable())


if __name__ == "__main__":
    unittest.main()
