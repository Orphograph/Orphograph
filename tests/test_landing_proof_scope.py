from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "web/lp/start.html").read_text()
JS = (ROOT / "web/lp/start.js").read_text()


class LandingProofScope(unittest.TestCase):
    def test_descriptions_and_page_distinguish_pending_from_time_bound(self):
        self.assertIn('A pending receipt does not establish a Bitcoin time bound.', HTML)
        self.assertIn('Only the SHA-256 digest is submitted to timestamp calendars', HTML)
        self.assertIn('Confirm a completed proof against validated Bitcoin chain data', HTML)
        self.assertNotIn('existed at a moment in time', HTML)
        self.assertNotIn('from the moment you anchor', HTML)
        self.assertNotIn('your proof works even if we disappear', HTML)
        self.assertNotIn('a receipt is cryptographic proof', HTML)

    def test_browser_acknowledgment_reports_calendar_acceptance_only(self):
        self.assertIn('Receipt issued.', JS)
        self.assertIn('No calendar reported accepting this fingerprint.', JS)
        self.assertIn('Bitcoin confirmation is not established by this response.', JS)
        self.assertIn('reported accepting the fingerprint', JS)
        self.assertNotIn('A receipt now ties this file to Bitcoin.', JS)
        self.assertNotIn('verifies against Bitcoin forever', JS)
