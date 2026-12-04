"""One explanation of the direct x402 price and the last published ACP price.

Both the HTTP config and the generated docs import this. It does not read
the network and it does not change a live offer.
"""
from __future__ import annotations


def note(catalog: dict) -> str:
    cents = catalog["x402_default_cents"]
    if type(cents) is not int or cents < 1:
        raise ValueError("x402_default_cents must be a positive integer")
    acp = catalog["acp_last_published"]
    asset = str(acp["asset"])
    direct = f"{cents / 100:.2f}"
    return (
        f"Direct x402 is {direct} {asset} on Base for one public commitment. "
        f"Historical ACP terms were {acp['bitcoin_timestamp_receipt']} {asset} "
        f"for a managed timestamp job and {acp['verify_receipt']} {asset} for a managed check. "
        "ACP uses escrow; verify current offers, availability and fees separately. "
        "Direct x402 does not include marketplace escrow. "
        "Use the live x402 quote for that route. "
        "Bitcoin, Base, XRPL, and Ed25519 are not post-quantum."
    )
