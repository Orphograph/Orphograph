"""Delivery proof storage. No delivery bodies, order IDs or signed headers."""

from contextlib import closing, contextmanager
import os
import re
import secrets
import sqlite3
import threading
import x402

import delivery_proof as dp
import engine

_locks = [threading.Lock() for _ in range(256)]
PAID = "/api/delivery-proof/paid"
LOOKUP = re.compile(r"/api/delivery-proof/(dp_[a-f0-9]{32})(/verify)?")


def enabled():
    return os.environ.get("ORPHO_DELIVERY_PROOF_ENABLED") == "1"


class Conflict(Exception):
    pass


def event_key(ref):
    if not ref:
        return None
    return dp.digest([ref[k] for k in ("rail", "network", "transaction", "event")])


def observe(ref):
    """Read-only operator-provisioned final observations. Never trust a posted row.
    Absence, conflict, pending or incomplete evidence is unknown. Never fetch a URL.
    """
    try:
        path = engine.DATA_DIR / "delivery-observations" / (event_key(ref) + ".json")
        with path.open("rb") as file:
            envelope = dp.parse(file.read(dp.MAX_BYTES + 1))
        dp.fields(envelope, "state", "event", "source_sha256")
        dp.sha(envelope["source_sha256"])
        event = envelope["event"]
        dp.payment(event, True)
        if envelope["state"] == "final" and event_key(event) == event_key(ref):
            return event
    except (OSError, dp.Invalid):
        return None
    return None


@contextmanager
def db():
    with closing(
        sqlite3.connect(engine.DATA_DIR / "delivery.sqlite3", timeout=3)
    ) as con:
        con.row_factory = sqlite3.Row
        con.execute("""CREATE TABLE IF NOT EXISTS proofs (
            attempt TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL, request TEXT NOT NULL,
            payment TEXT UNIQUE NOT NULL, event TEXT UNIQUE, record BLOB NOT NULL,
            digest TEXT NOT NULL, receipt TEXT UNIQUE)""")
        con.execute("""CREATE TABLE IF NOT EXISTS recovery (
            payment TEXT PRIMARY KEY, binding TEXT NOT NULL, tx TEXT NOT NULL,
            payer_hash TEXT NOT NULL)""")
        con.execute(
            "CREATE TABLE IF NOT EXISTS intents (id TEXT PRIMARY KEY, receipt TEXT UNIQUE NOT NULL)"
        )
        with con:
            con.execute("BEGIN IMMEDIATE")
            yield con


def receipt_matches(receipt, commitment, *, recovery=False):
    if not isinstance(receipt, str) or not re.fullmatch(
        "[A-Za-z0-9_-]{1,100}", receipt
    ):
        return False
    opened = engine._contained_receipt_dir(receipt)
    if opened is None:
        if recovery:
            try:
                (engine.RECEIPTS_DIR / receipt).lstat()
            except FileNotFoundError:
                return False  # died before creating a receipt
            raise OSError("cannot inspect intended receipt")
        return False
    root, folder = opened
    try:
        import json

        try:
            obj = json.loads(engine._read_regular_at(folder, "receipt.json"))
        except FileNotFoundError:
            if recovery:
                return False
            raise
        bound = (
            isinstance(obj, dict)
            and obj.get("receipt_id") == receipt
            and not obj.get("private")
            and obj.get("hash_hex") == commitment
            and type(obj.get("calendars_ok")) is int
        )
        if recovery and not bound:
            raise OSError("unbound intended receipt")
        return bound and obj["calendars_ok"] > 0
    finally:
        os.close(folder)
        os.close(root)


def lookup(rid, verify):
    with db() as con:
        row = con.execute(
            "SELECT * FROM proofs WHERE id=? AND receipt IS NOT NULL", (rid,)
        ).fetchone()
    if row is None:
        return None
    record = dp.parse(row["record"])
    out = dict(
        record_id=rid,
        record=record,
        record_sha256=row["digest"],
        receipt_id=row["receipt"],
    )
    if verify:
        out["verified"] = (
            record.get("record_id") == rid
            and dp.digest(record) == row["digest"]
            and receipt_matches(row["receipt"], row["digest"])
        )
        out["verification_scope"] = "office_record_only"
    return out


def binding(digest, request_digest, terms):
    return dp.digest(
        [
            digest,
            request_digest,
            terms["amount"],
            terms["asset"],
            terms["network"],
            terms["payTo"],
        ]
    )


class Proof:
    def __init__(self, raw):
        self.body, self.record = dp.inspect_request(raw, observe=observe)
        self.request = self.record["request_sha256"]

        self.lock = _locks[int(self.request[:2], 16)]

    def refused(self):
        """Only a definitive first refusal frees an unpaid attempt."""
        with db() as con:
            con.execute(
                "DELETE FROM proofs WHERE id=? AND receipt IS NULL AND payment NOT IN (SELECT payment FROM recovery)",
                (self.rid,),
            )

    def backup(self, ident, digest, request_digest, terms, payer, transaction):
        """Fallback for a confirmed transfer whose primary charge append failed."""
        if not transaction or not payer:
            raise OSError("missing settlement evidence")
        with db() as con:
            con.execute(
                "INSERT INTO recovery VALUES (?,?,?,?)",
                (
                    dp.digest(ident),
                    binding(digest, request_digest, terms),
                    transaction,
                    dp.digest(payer.lower()),
                ),
            )

    def recover(self, ident, digest, request_digest, terms, payload):
        """Restore a missing charge before any facilitator call. Never re-settle."""
        with db() as con:
            row = con.execute(
                "SELECT * FROM recovery WHERE payment=?", (dp.digest(ident),)
            ).fetchone()
            if not row:
                return "unpaid", None
            auth = payload["payload"].get("authorization") or {}
            payer = auth.get("from") if isinstance(auth, dict) else None
            if (
                not isinstance(payer, str)
                or dp.digest(payer.lower()) != row["payer_hash"]
                or binding(digest, request_digest, terms) != row["binding"]
            ):
                return "foreign", None
            if x402.settlement_state(ident, digest, request_digest)[0] == "unpaid":
                x402.record_settlement(
                    ident=ident,
                    receipt_id="",
                    amount_atomic=terms["amount"],
                    asset_addr=terms["asset"],
                    network_id=terms["network"],
                    tx_hash=row["tx"],
                    payer=payer,
                    settled=True,
                    digest=digest,
                    request_digest=request_digest,
                )
            restored = x402.settlement_state(ident, digest, request_digest)
            if restored[0] not in ("held", "delivered"):
                raise OSError("recovery incomplete")
            con.execute("DELETE FROM recovery WHERE payment=?", (dp.digest(ident),))
            return restored

    def reserve(self, payer, ident, *, existing=False):
        """Called only with a verified payer or a matching existing charge."""
        if not isinstance(payer, str) or not payer.strip():
            raise Conflict("PAYER_UNKNOWN")
        order = self.body["order"]
        attempt = dp.digest([payer.lower(), order["order_id"], order["attempt_id"]])
        charge = dp.digest(ident)
        with db() as con:
            row = con.execute(
                "SELECT * FROM proofs WHERE attempt=?", (attempt,)
            ).fetchone()
            if not row:
                if existing:
                    raise OSError("missing reservation")
                event = event_key(self.body["payment_reference"])
                # A bare claim cannot consume a verified settlement.
                if self.record["payment_state"] != "observed_match":
                    event = None
                rid = "dp_" + secrets.token_hex(16)
                record = dict(self.record, record_id=rid, nonce=secrets.token_hex(16))
                raw = dp.canonical(record)
                try:
                    con.execute(
                        "INSERT INTO proofs VALUES (?,?,?,?,?,?,?,NULL)",
                        (
                            attempt,
                            rid,
                            self.request,
                            charge,
                            event,
                            raw,
                            dp.digest(record),
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise Conflict("PAYMENT_REFERENCE_REUSED") from exc
                row = con.execute(
                    "SELECT * FROM proofs WHERE attempt=?", (attempt,)
                ).fetchone()
            if row["request"] != self.request:
                raise Conflict("ATTEMPT_ID_REUSED")
            if row["payment"] != charge and (existing or not row["receipt"]):
                raise Conflict("RETRY_ORIGINAL_PAYMENT")
            self.rid = row["id"]
            self.record = dp.parse(row["record"])
            self.commitment = row["digest"]
            if (
                self.record.get("record_id") != self.rid
                or self.record.get("request_sha256") != self.request
                or dp.digest(self.record) != self.commitment
            ):
                raise OSError("unbound record")
            self.receipt = row["receipt"]
            if existing and not self.receipt:
                intended = con.execute(
                    "SELECT receipt FROM intents WHERE id=?", (self.rid,)
                ).fetchone()
                if intended and receipt_matches(
                    intended[0], self.commitment, recovery=True
                ):
                    self.receipt = intended[0]
            return self.receipt

    def intend(self, receipt):
        """Persist the engine-selected ID before creating any calendar evidence."""
        with db() as con:
            con.execute(
                "INSERT INTO intents VALUES (?,?) ON CONFLICT(id) DO UPDATE SET receipt=excluded.receipt",
                (self.rid, receipt),
            )

    def finish(self, receipt, replay):
        if not receipt_matches(receipt, self.commitment):
            raise OSError("receipt unavailable")
        with db() as con:
            updated = con.execute(
                "UPDATE proofs SET receipt=? WHERE id=? AND digest=? AND (receipt IS NULL OR receipt=?)",
                (receipt, self.rid, self.commitment, receipt),
            )
            if updated.rowcount != 1:
                raise OSError("receipt conflict")
        return dict(
            self.record,
            schema="orphograph.delivery-proof-response/v1",
            record_sha256=self.commitment,
            receipt_id=receipt,
            receipt_url="/r/" + receipt,
            record_url="/api/delivery-proof/" + self.rid,
            verify_url="/api/delivery-proof/" + self.rid + "/verify",
            x402_replay=replay,
            claim="Advisory comparison of supplied evidence only. Buyer possession, quality and settlement are separate.",
        )
