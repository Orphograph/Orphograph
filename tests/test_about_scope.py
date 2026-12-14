from pathlib import Path
import unittest

ABOUT = (Path(__file__).resolve().parents[1] / "web/about.html").read_text()


class TestAboutProofScope(unittest.TestCase):
    def test_receipt_is_not_a_permanence_guarantee(self):
        self.assertNotRegex(ABOUT, r"\bpermanent\b|decades hence|every\s+receipt(?: issued by it)?\s+remains")
        self.assertIn("A pending proof may never upgrade", ABOUT)

    def test_office_independence_requires_retained_verified_material(self):
        closure = ABOUT.split("If Orphograph closes", 1)[1].split("</p>", 1)[0]
        for term in ("original file", "upgraded", "validated Bitcoin chain data"):
            self.assertIn(term, closure)
        self.assertIn("does not verify a Bitcoin attestation", ABOUT)

    def test_time_bound_is_not_creation_or_identity(self):
        self.assertRegex(ABOUT, r"existed by the attested block")
        self.assertIn("does not establish authorship", ABOUT)

    def test_browser_and_folder_disclosures_are_distinct(self):
        self.assertIn("relative paths, file digests and byte lengths", ABOUT)
        self.assertNotIn("Only those fingerprints are submitted", ABOUT)

    def test_privacy_copy_does_not_exclude_receipts_or_operational_records(self):
        self.assertNotIn("The only record kept", ABOUT)
        self.assertNotIn("No proprietary fields", ABOUT)
        self.assertIn('href="/privacy"', ABOUT)

    def test_footer_does_not_promote_pending_receipts(self):
        footer = ABOUT.split("<footer>", 1)[1].split("</footer>", 1)[0]
        self.assertIn("A pending receipt or a fingerprint match alone does not establish that time.", footer)
        self.assertNotIn("A receipt is cryptographic proof", footer)
