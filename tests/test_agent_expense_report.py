"""Exercise the gateway via its public CLI and check inclusion independently."""
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tools/expense-report.cjs"
ASSET = "524C555344000000000000000000000000000000"
ISSUER = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"


def run_cli(tmp_path, cmd, value, *args, ok=True):
    path = tmp_path / "input.json"
    path.write_text(json.dumps(value))
    result = subprocess.run(["node", CLI, cmd, path, *args], capture_output=True, text=True)
    assert (result.returncode == 0) == ok, result.stderr
    return result.stdout


def charge(i):
    return dict(id=f"c{i:03}", network="xrpl:0", asset=ASSET, amount="0.01",
                issuer=ISSUER, payTo="merchant")


def test_gateway_private_batch_and_disclosure(tmp_path):
    charges = [charge(i) for i in range(100)]
    rows = [dict(id=c["id"], sha256="a"*64) for c in charges[:-1]]
    report = json.loads(run_cli(tmp_path, "build", dict(charges=charges, outputs=rows)))
    assert report["billed"][0]["amount"] == "1.00"
    proofs = report["proofs"]
    assert [p["record"]["id"] for p in proofs if p["record"]["delivery"] == "missing-response"] == ["c099"]
    p = proofs[-1]
    assert "c098" not in json.dumps(p)
    assert run_cli(tmp_path, "verify", p, report["root"])
    # Independent Python implementation checks the version, canonical bytes and sibling directions.
    record = p["record"]
    digest = hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).digest()
    h = hashlib.sha256(b"\x00orphograph-expense-v1/c099\x00" + digest).digest()
    for side, sibling in p["siblings"]:
        other = bytes.fromhex(sibling)
        h = hashlib.sha256(b"\x01" + (other+h if side == "left" else h+other)).digest()
    assert h.hex() == report["root"]
    p["record"]["delivery"] = "response-recorded"
    run_cli(tmp_path, "verify", p, report["root"], ok=False)


def test_payment_snapshot_and_ambiguities(tmp_path):
    c = dict(charge(1), invoiceId="invoice", transaction="d"*64, expectedOutput="e"*64)
    pay = dict(TransactionType="Payment", Destination=c["payTo"],
               InvoiceID=hashlib.sha256(b"invoice").hexdigest())
    delivered = dict(currency=ASSET, issuer=ISSUER, value="0.0100")
    tx = dict(tx_json=pay, hash=c["transaction"], validated=True,
              meta=dict(TransactionResult="tesSUCCESS", delivered_amount=delivered))
    inputs = dict(charges=[c], outputs=[dict(id=c["id"], sha256="a"*64)],
                  ledger=[dict(id=c["id"], result=tx)])
    def record():
        return json.loads(run_cli(tmp_path, "build", inputs))["proofs"][0]["record"]
    assert record()["settlement"] == "matches-supplied-ledger-record"
    assert record()["delivery"] == "output-mismatch"
    tx["validated"] = False
    assert record()["settlement"] == "unknown"
    tx["validated"] = True
    for key, bad in (("value", "0.001"), ("issuer", "other"), ("currency","XRP")):
        old = delivered[key]
        delivered[key] = bad
        assert record()["settlement"] == "mismatch"
        delivered[key] = old
    inputs["charges"].append(dict(c, id="c002"))
    assert record()["settlement"] == "shared-transaction-review"
    inputs["charges"].append(c)
    run_cli(tmp_path, "build", inputs, ok=False)


def test_mcp_file_hashes_to_the_saved_root_and_preserves_existing_files(tmp_path):
    for count in (1, 3, 100):
        report = json.loads(run_cli(tmp_path, "build", {
            "charges": [charge(i) for i in range(count)], "outputs": []}))
        target = tmp_path / f"root-{count}.bin"
        run_cli(tmp_path, "mcp-file", report, str(target))
        assert hashlib.sha256(target.read_bytes()).hexdigest() == report["root"]
        target.write_bytes(b"existing")
        run_cli(tmp_path, "mcp-file", report, str(target), ok=False)
        assert target.read_bytes() == b"existing"
    fresh = tmp_path / "rejected.bin"
    report["root"] = "0" * 64
    run_cli(tmp_path, "mcp-file", report, str(fresh), ok=False)
    run_cli(tmp_path, "mcp-file", {}, str(fresh), ok=False)
    run_cli(tmp_path, "mcp-file", report, ok=False)
    assert not fresh.exists()
