"""/docs/agents carries the 'sold to machines' doctrine (founder, 2026-09-05)
and stays honest about what is not live."""
from __future__ import annotations

from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "web" / "docs" / "agents.html"


def _section():
    html = PAGE.read_text(encoding="utf-8")
    assert 'id="sold-to-machines"' in html
    return html.split('id="sold-to-machines"', 1)[1].split("</section>", 1)[0]


def test_three_doctrine_points_are_present():
    sec = _section()
    assert "Agents pay without an account." in sec
    assert "One tool to stamp, one to look up." in sec
    assert "The proof stays on Bitcoin, not on whoever hosts the marketplace." in sec


def test_agent_payment_names_the_published_price_and_no_retired_rail():
    """Until 2026-11-05 this point had to say "It is not open" and name no
    price "before the fee schedule publishes one". Real payments opened on
    Base mainnet that day and /pricing lists the agent price, so the point
    names it, and it must be the price the code charges."""
    import sys
    sys.path.insert(0, str(PAGE.parents[2] / "server"))
    import x402
    sec = _section()
    assert "It is not open" not in sec
    assert f"{x402.DEFAULT_PRICE_CENTS} cent" in sec
    assert "Lightning" not in sec, "the doctrine still names the retired Lightning rail"
    pricing = (PAGE.parents[1] / "pricing.html").read_text(encoding="utf-8")
    assert f"{x402.DEFAULT_PRICE_CENTS} cent in USDC on Base" in pricing, "the fee schedule must list the agent price"


def test_doctrine_names_no_competitor_and_promises_no_detection():
    sec = _section().lower()
    for banned in ("court", "admissib", "ai-detect", "authorship", "ownership"):
        assert banned not in sec


def test_bitcoin_claim_requires_attestation_and_fulfillment_is_qualified():
    html = PAGE.read_text(encoding="utf-8")
    assert "Once Bitcoin has attested it" in _section()
    assert "fulfillment is not yet open" in html
    assert "Pending receipts" in html


def test_local_output_match_is_not_a_time_proof():
    html = PAGE.read_text(encoding="utf-8")
    row = html.split("<td><code>verify_output</code></td>", 1)[1].split("</tr>", 1)[0]
    assert "A match checks the supplied output against the receipt record." in row
    assert "does not establish when the output existed, who produced it, or whether it is correct" in row
    assert "independent Bitcoin proof check is separate" in row
    assert "existed by the anchor time" not in row


def test_historical_acp_offers_do_not_invite_funding():
    html = PAGE.read_text(encoding="utf-8")
    section = html.split("<h2>Agent-to-agent: hiring the notary</h2>", 1)[1].split("</section>", 1)[0]
    assert "Marketplace fulfillment is not yet open" in section
    assert "historical ACP offering descriptions" in section
    assert "A listing does not prove settlement or delivery." in section
    assert "Do not fund a job based on these historical descriptions." in section
    assert "acp client create-job" not in section
    assert "funds it, and receives the deliverable" not in section
    assert "Pending receipts" in section


def test_batch_guide_distinguishes_allowance_and_credits():
    html = PAGE.read_text(encoding="utf-8")
    section = html.split("<h2>Backlogs: the batch API</h2>", 1)[1].split("</section>", 1)[0]
    for phrase in (
        "No credentials are required for an anonymous batch.",
        "If at least one item is valid, the batch uses one slot from the same free allowance",
        "An all-invalid batch uses no slot.",
        "before any item is submitted.",
        "Pack credits apply per item, not per batch.",
        "without using the free",
        "Active Standing Order credentials bypass the free limit.",
        'href="/docs/api#post-api-anchor-batch"',
    ):
        assert phrase in section


def test_readme_lineage_matches_local_tool_scope():
    text = (PAGE.parents[2] / "README.md").read_text(encoding="utf-8")
    row = next(line for line in text.splitlines()
               if line.startswith("| `orphograph_verify_lineage` |"))
    assert "re-deriving parent commitments from manifests" in row
    assert "Does not establish submission order or time" in row
    assert "independent Bitcoin confirmation" in row
    assert "Local package only" in row
    assert "ordering the anchors establish" not in row


def test_tool_map_has_named_keyboard_scroll_region():
    html = PAGE.read_text(encoding="utf-8")
    css = PAGE.with_suffix(".css").read_text(encoding="utf-8")
    before, table = html.split('<table class="tool-map">', 1)
    assert before.rstrip().endswith(
        '<div class="tool-map-scroll" role="region" aria-label="Agent workflow tool reference" tabindex="0">'
    )
    assert table.split("</table>", 1)[1].lstrip().startswith("</div>")
    assert ".tool-map-scroll { max-width: 100%; overflow-x: auto; }" in css
    assert ".tool-map-scroll:focus-visible" in css
    assert ".arch-wrap p code, .arch-wrap li code { overflow-wrap: anywhere; }" in css
