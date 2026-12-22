#!/usr/bin/env python3
"""test_certificate_presentation.py — the receipt page reads as a certificate.

Audit P3 (2026-08-12): the receipt is the most shareable artifact and must
present as an archival certificate — while the honesty box stays. A
certificate that lost 'What it does not prove' would be a worse product
than the plain page it replaced.
"""
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parent.parent / "web" / "receipt.html").read_text()


class TestCertificatePresentation(unittest.TestCase):
    def test_certificate_titling(self):
        self.assertIn('class="cert-title">File Timestamp Receipt<', HTML)
        self.assertIn("Empirical Notary", HTML)

    def test_evidence_package_button_kept_its_hook(self):
        i = HTML.find('id="download-zip"')
        self.assertGreater(i, -1, "download hook lost")
        self.assertIn("evidence package", HTML[i:i + 300])

    def test_honesty_box_survives_the_certificate(self):
        self.assertIn("What it does not prove", HTML)
        self.assertIn("not a claim of authorship and not a legal determination",
                      HTML)


if __name__ == "__main__":
    unittest.main()



def test_home_and_receipt_templates_report_artifacts_without_future_promises():
    ROOT = Path(__file__).resolve().parents[1]
    home = (ROOT / "web/index.html").read_text(encoding="utf-8")
    receipt = (ROOT / "web/receipt.html").read_text(encoding="utf-8")
    folder = (ROOT / "web/certificate.html").read_text(encoding="utf-8")
    assert "A receipt may not yet have a Bitcoin proof." in home
    assert "If a Bitcoin proof becomes available" in home
    for stale in ("For all time.", "The free tier is permanent.", "Verify it. Forever.",
                  "receive a Bitcoin-chain-anchored receipt"):
        assert stale not in home
    assert "Certificate of Existence" not in receipt
    assert "updates in real time once the Bitcoin pin lands" not in receipt
    assert "An explorer link alone does not verify your file." in receipt
    assert folder.count('content="{{OG_SEALED}}"') == 2
    assert "every file independently verifiable against the Bitcoin chain" not in folder


def test_dataset_certificate_separates_inclusion_time_and_later_changes():
    root = Path(__file__).resolve().parents[1] / "web"
    folder = (root / "certificate.html").read_text()
    script = (root / "certificate.js").read_text()
    assert "by the anchored date" not in folder
    assert "No file has been added, removed, or modified since" not in folder
    assert "A matching inclusion proof ties the checked file to the recorded manifest." in folder
    assert "A Bitcoin time bound requires an independently verified, completed proof" in folder
    assert "A pending proof does not establish a Bitcoin time bound." in folder
    assert "Neither check monitors later edits" in folder
    assert 'renderTimePairInto($("#anchored"), "Recorded by Orphograph", rec.created_at);' in script


def test_alternate_homepage_lineage_only_describes_the_recorded_link():
    root = Path(__file__).resolve().parents[1] / "web"
    for path in ["index.html", "v2/index.html"]:
        page = (root / path).read_text()
        assert "The chain proves the order of commitment" not in page
        assert "It does not establish when either receipt was submitted." in page
