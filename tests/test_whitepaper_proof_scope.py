from pathlib import Path
import re
import unittest
ROOT=Path(__file__).resolve().parents[1]
PAGES=(ROOT/'web/method/whitepaper.html',ROOT/'docs/WHITEPAPER.md')
class TestWhitepaperProofScope(unittest.TestCase):
    def test_claim_requires_independently_verified_upgraded_proof(self):
        for page in PAGES:
            with self.subTest(page=page.name):
                raw=' '.join(page.read_text().split())
                self.assertIn('A pending receipt or a fingerprint match alone does not establish that time.',raw)
                self.assertIn('independently verified Bitcoin proof',raw)
    def test_pending_not_promised_and_availability_conditional(self):
        for page in PAGES:
            with self.subTest(page=page.name):
                raw=' '.join(page.read_text().split())
                self.assertNotRegex(raw,r'(?i)Every receipt already issued continues|possesses everything verification requires, indefinitely|the sole capability lost')
                self.assertIn('A pending proof may never upgrade.',raw)
                self.assertIn('validated Bitcoin chain data',raw)
    def test_uncommitted_record_not_covered(self):
        for page in PAGES:
            with self.subTest(page=page.name):
                self.assertIn('does not authenticate other receipt fields',' '.join(page.read_text().split()))
    def test_footer_has_full_qualification(self):
        footer=PAGES[0].read_text().split('<footer>',1)[1].split('</footer>',1)[0]
        self.assertIn('A pending receipt or a fingerprint match alone does not establish that time.',footer)
        self.assertNotIn('a receipt is cryptographic proof',footer)
    def test_optional_fields_not_part_of_file_commitment(self):
        for page in PAGES:
            with self.subTest(page=page.name):
                raw=' '.join(page.read_text().split())
                self.assertNotIn('only the hex digest crosses the wire',raw)
                self.assertNotIn('existence at anchor time* is itself anchored',raw)
                self.assertIn('not part of the file commitment',raw)
                self.assertNotIn('proves existence at anchor time only',raw)
    def test_bundled_verifier_not_chain_verification(self):
        for page in PAGES:
            with self.subTest(page=page.name):
                self.assertIn('does not verify a Bitcoin attestation',' '.join(page.read_text().split()))
