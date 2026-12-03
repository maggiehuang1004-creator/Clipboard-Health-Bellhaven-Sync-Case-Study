"""The review app over real HTTP on a random local port, against the fake CRM."""

import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import HTTPServer

from bellhaven_sync.config import Config
from bellhaven_sync.pipeline import run_pipeline
from bellhaven_sync.store import Store
from bellhaven_sync.webapp import App, _handler

from .fakes import FakeCRM, account, location, operator, snapshot


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class WebAppTests(unittest.TestCase):
    def setUp(self):
        self.crm = FakeCRM([
            operator(),
            account("REN", "Chesterton <b>Senior</b> Commons", street="1250 Northwest Franklin St",
                    city="Chesterton", state="IN", zip="46304"),
        ])
        self.locations = [location("Bellhaven of Chesterton", "1250 NW Franklin Street", "Chesterton", "IN", "46304")]
        self.store = Store(":memory:")
        self.config = Config(crm_token="test-token", reviewer="tester")
        run_pipeline(self.config, self.store, crm=self.crm, crawl=lambda: snapshot(self.locations), today="2026-12-01")
        self.app = App(self.config, self.store, self.crm)
        self.server = HTTPServer(("127.0.0.1", 0), _handler(self.app, set()))
        self.port = self.server.server_address[1]
        self.server.RequestHandlerClass = _handler(self.app, {f"127.0.0.1:{self.port}"})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.opener = urllib.request.build_opener(_NoRedirect)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.store.close()

    def get(self, path, host=None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if host:
            request.add_header("Host", host)
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def post(self, path, **form):
        data = urllib.parse.urlencode(form).encode("utf-8")
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method="POST")
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, response.headers.get("Location")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Location")

    def proposal_id(self):
        return self.store.list(("pending",))[0]["id"]

    def test_queue_shows_the_proposal_with_its_evidence_and_escapes_crm_text(self):
        status, body = self.get("/queue")
        self.assertEqual(status, 200)
        self.assertIn("Bellhaven of Chesterton", body)
        self.assertIn("1250 NW Franklin Street", body)            # website side
        self.assertIn("1250 Northwest Franklin St", body)          # CRM side
        self.assertIn("Approve &amp; write to CRM", body)
        self.assertNotIn("<b>Senior</b>", body)                    # CRM text is never rendered as HTML
        self.assertIn("&lt;b&gt;Senior&lt;/b&gt;", body)

    def test_approve_writes_to_the_crm_and_empties_the_queue(self):
        pid = self.proposal_id()
        status, location_header = self.post(f"/p/{pid}/approve", csrf=self.app.csrf, back="/queue")
        self.assertEqual((status, location_header), (303, f"/queue?done={pid}"))
        self.assertEqual(self.crm.accounts["REN"]["name"], "Bellhaven of Chesterton")
        self.assertEqual(self.store.get(pid)["decided_by"], "tester")
        status, body = self.get(f"/queue?done={pid}")
        self.assertIn(f"Applied #{pid}.", body)
        self.assertIn("Nothing is waiting for review", body)
        self.assertIn("/crm/test-token/accounts/REN", body)        # link to see it land in the CRM browser

    def test_reject_writes_nothing(self):
        pid = self.proposal_id()
        status, _ = self.post(f"/p/{pid}/reject", csrf=self.app.csrf, back="/queue")
        self.assertEqual(status, 303)
        self.assertEqual(self.crm.writes, [])
        self.assertEqual(self.store.get(pid)["status"], "rejected")

    def test_post_without_the_form_token_is_refused(self):
        pid = self.proposal_id()
        self.assertEqual(self.post(f"/p/{pid}/approve", back="/queue")[0], 403)
        self.assertEqual(self.post(f"/p/{pid}/approve", csrf="guess", back="/queue")[0], 403)
        self.assertEqual(self.crm.writes, [])
        self.assertEqual(self.store.get(pid)["status"], "pending")

    def test_requests_for_another_host_name_are_refused(self):
        self.assertEqual(self.get("/queue", host="evil.example")[0], 403)

    def test_other_pages_render(self):
        pid = self.proposal_id()
        for path in ("/locations", "/history", "/runs", f"/p/{pid}"):
            status, body = self.get(path)
            self.assertEqual(status, 200, path)
            self.assertIn("Ownership Sync", body)
        self.assertEqual(self.get("/p/99999")[0], 404)

    def test_back_parameter_cannot_redirect_off_site(self):
        pid = self.proposal_id()
        _, location_header = self.post(f"/p/{pid}/reject", csrf=self.app.csrf, back="//evil.example/")
        self.assertEqual(location_header, f"/queue?done={pid}")


if __name__ == "__main__":
    unittest.main()
