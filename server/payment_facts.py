#!/usr/bin/env python3
"""payment_facts.py — confirmed-payment counts for the founder funnel.

Browser checkout returns are not payments. This module counts a payment only
when the server already holds authoritative evidence:

  * a Stripe webhook that reached handle_event (the caller verified the
    signature) and names a payment_intent or charge, in live mode, with a
    paid session, payment_intent.succeeded, invoice.paid, or a charge that
    shares that payment_intent
  * a settled x402 ledger row that carries a transaction hash and a network

The same payment_intent, charge id, or (network, tx hash) is one payment no
matter how many webhook deliveries or ledger rows describe it.

The founder response is aggregate counts only. Folded emails, customer ids,
and wallets are kept in the facts ledger so an exclusion list and repeat
orders can be applied, and are never copied into the summary.

What this cannot see is reported as not measured, not as zero:

  * stripe_processed_events.jsonl has no livemode and no payment object
  * a Stripe payment is not linked to an anchor receipt
  * an XRPL invoice stores a tx hash but not mainnet versus testnet
  * NOWPayments stores an order id, not a chain tx this server verified
  * a later payment is a repeat only when the payer's first receipt time is
    known and the later payment is at least 24 hours after it
"""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from email_fold import fold_email
from file_lock import locked

_TOKEN = re.compile(r"^[A-Za-z0-9_]{1,128}$")
_REPEAT_AFTER = timedelta(hours=24)
_MAX_LINE = 8192

# Static copy. Never interpolate a ledger value into these strings.
NOTES = (
    "Checkout return events are browser returns. They are not payments and are not included in the counts below.",
    "Confirmed payments are distinct live Stripe payment objects (payment_intent or charge) from verified webhooks, and settled x402 transfers with a transaction hash and network. Duplicate webhook deliveries of the same object count once.",
    "Test-mode Stripe events and Base Sepolia x402 transfers are excluded from live paid. A payment whose live or test mode is not on the record is excluded and counted as mode unknown.",
    "Internal wallets, emails, and customer ids are read from the exclusion file. The file is empty when it is absent. Matching payers are left out of live paid.",
    "A full refund, or a refund whose extent is not on the record, is removed from paid and shown under refunds. A partial refund stays in paid and is shown on its own.",
    "A receipt is counted only when an x402 settlement row links a receipt id. Stripe payments are not linked to an anchor receipt, so delivery for those payments is not measured.",
    "A repeat is a second distinct confirmed payment by the same payer at least 24 hours after that payer's first linked receipt. Without a receipt time the later payment is not called a repeat.",
    "XRPL invoices store a tx hash and a PAID verdict but not whether the ledger was mainnet or testnet, so they are not included in live paid.",
    "NOWPayments records an order id, not a chain transaction hash this server verified, so those orders are not included in live paid.",
    "Older Stripe rows in stripe_processed_events.jsonl do not store livemode or a payment_intent. Only webhook facts written after this ledger started are included. Zero is not a claim about earlier card payments.",
    "These counts are not joined to browser sessions. checkout to paid and visible to paid stay unmeasured.",
)
_EXCLUSION_UNREAD = (
    "The internal-payer file could not be read, so nobody was excluded. "
    "Live counts may include internal payers."
)
_RECEIPT_NONE = (
    "No confirmed live payment in this window is on a rail that links a "
    "receipt id, so receipts issued are not measured."
)
_RECEIPT_SOME = (
    "Stripe payments in this window are not linked to an anchor receipt. "
    "The receipt count covers only rails that record one."
)


def _data_dir() -> Path:
    env = os.environ.get("ORPHO_DATA_DIR")
    if env:
        return Path(env)
    root = Path(__file__).resolve().parent.parent
    return root / "data" if (root / "data").is_dir() else root


def facts_path() -> Path:
    override = os.environ.get("ORPHO_PAYMENT_FACTS")
    if override:
        return Path(override)
    return _data_dir() / "payment_facts.jsonl"


def exclusion_path() -> Path | None:
    """The configured exclusion file, or the default config path.

    None means the operator did not set a file and the default path is
    absent: the exclusion list is empty and that emptiness is intentional.
    A configured path that cannot be read is not the same thing.
    """
    override = os.environ.get("ORPHO_INTERNAL_PAYERS_FILE")
    if override:
        return Path(override)
    default = Path(__file__).resolve().parent.parent / "config" / "internal_payers.json"
    if default.is_file():
        return default
    return None


def _token(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if _TOKEN.fullmatch(text) else ""


def _id_of(value: object) -> str:
    if isinstance(value, dict):
        return _token(value.get("id"))
    return _token(value)


def _email_of(value: object) -> str:
    folded = fold_email(value)
    if not folded or "@" not in folded or len(folded) > 254:
        return ""
    return folded


def _ts_from_created(event: dict) -> datetime:
    created = event.get("created")
    if isinstance(created, (int, float)) and not isinstance(created, bool):
        return datetime.fromtimestamp(int(created), timezone.utc)
    return datetime.now(timezone.utc)


def _livemode(event: dict, obj: dict) -> bool | None:
    mode = event.get("livemode")
    if isinstance(mode, bool):
        return mode
    mode = obj.get("livemode")
    return mode if isinstance(mode, bool) else None


def _session_email(obj: dict) -> str:
    email = _email_of(obj.get("customer_email"))
    if email:
        return email
    details = obj.get("customer_details")
    if isinstance(details, dict):
        return _email_of(details.get("email"))
    return ""


def _charge_email(obj: dict) -> str:
    billing = obj.get("billing_details")
    if isinstance(billing, dict):
        email = _email_of(billing.get("email"))
        if email:
            return email
    return _email_of(obj.get("receipt_email"))


def _charge_from_pi(value: object) -> str:
    if isinstance(value, dict):
        return _id_of(value.get("latest_charge"))
    return ""


def _refund_extent(obj: dict) -> str:
    if obj.get("refunded") is True:
        return "full"
    amount = obj.get("amount")
    refunded = obj.get("amount_refunded")
    if isinstance(amount, int) and isinstance(refunded, int) and amount > 0 and not isinstance(refunded, bool):
        if refunded >= amount:
            return "full"
        if refunded > 0:
            return "partial"
    return "unknown"


def _append(row: dict) -> None:
    path = facts_path()
    line = json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n"
    with locked(path, mode="a", exclusive=True) as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def observe_stripe_event(event: dict) -> bool:
    """Record a payment or refund fact from an already-verified Stripe event.

    Returns True when a row was written. Fulfillment does not depend on this;
    the caller catches errors. Events that are not payment evidence write
    nothing. A paid session with no payment_intent and no charge is still
    recorded so the summary can say it was not counted, rather than drop it.
    """
    if not isinstance(event, dict):
        return False
    etype = event.get("type")
    if not isinstance(etype, str):
        return False
    data = event.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    if not isinstance(obj, dict):
        obj = {}

    kind = ""
    extent = ""
    pi = ""
    charge = ""
    email = ""
    customer = _id_of(obj.get("customer"))

    if etype in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        if obj.get("payment_status") != "paid":
            return False
        kind = "payment"
        pi = _id_of(obj.get("payment_intent"))
        charge = _charge_from_pi(obj.get("payment_intent"))
        email = _session_email(obj)
    elif etype == "payment_intent.succeeded":
        status = obj.get("status")
        if status is not None and status != "succeeded":
            return False
        kind = "payment"
        pi = _id_of(obj.get("id"))
        charge = _id_of(obj.get("latest_charge"))
        email = _email_of(obj.get("receipt_email"))
    elif etype in {"invoice.paid", "invoice.payment_succeeded"}:
        pi = _id_of(obj.get("payment_intent"))
        charge = _id_of(obj.get("charge"))
        if not pi and not charge:
            return False
        kind = "payment"
        email = _email_of(obj.get("customer_email"))
    elif etype == "charge.succeeded":
        # Only when it names the payment_intent, so it merges with the
        # session or payment_intent event instead of becoming a second payment.
        pi = _id_of(obj.get("payment_intent"))
        if not pi:
            return False
        kind = "payment"
        charge = _id_of(obj.get("id"))
        email = _charge_email(obj)
    elif etype == "charge.refunded":
        kind = "refund"
        extent = _refund_extent(obj)
        pi = _id_of(obj.get("payment_intent"))
        charge = _id_of(obj.get("id"))
        email = _charge_email(obj)
        if not pi and not charge:
            return False
    else:
        return False

    _append({
        "ts": _ts_from_created(event).isoformat(),
        "source": "stripe",
        "kind": kind,
        "livemode": _livemode(event, obj),
        "payment_intent": pi,
        "charge_id": charge,
        "customer_id": customer,
        "email_fold": email,
        "wallet": "",
        "network": "",
        "tx_hash": "",
        "refund_extent": extent,
        "event_id": _token(event.get("id")),
    })
    return True


def _parse_ts(value: object) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(int(value), timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.astimezone(timezone.utc)
    return None


def _read_jsonl(path: Path) -> tuple[list[dict], bool]:
    """(rows, readable). A missing file is readable and empty."""
    if not path.exists():
        return [], True
    rows: list[dict] = []
    try:
        with locked(path, mode="r", exclusive=False) as handle:
            for raw in handle:
                if len(raw) > _MAX_LINE:
                    continue
                line = raw.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return [], False
    return rows, True


def _stripe_facts() -> tuple[list[dict], bool]:
    rows, ok = _read_jsonl(facts_path())
    facts = []
    for row in rows:
        when = _parse_ts(row.get("ts"))
        if when is None or row.get("source") != "stripe":
            continue
        kind = row.get("kind")
        if kind not in {"payment", "refund"}:
            continue
        mode = row.get("livemode")
        facts.append({
            "ts": when,
            "kind": kind,
            "livemode": mode if isinstance(mode, bool) else None,
            "pi": _token(row.get("payment_intent")),
            "charge": _token(row.get("charge_id")),
            "network": "",
            "tx": "",
            "email": _email_of(row.get("email_fold")),
            "customer": _token(row.get("customer_id")),
            "wallet": "",
            "measures": False,
            "delivered_at": None,
            "extent": row.get("refund_extent") if kind == "refund" else "",
            "source": "stripe",
        })
    return facts, ok


def _x402_facts() -> tuple[list[dict], bool, int]:
    """Settled x402 rows, plus how many settled rows had no tx hash.

    The no-hash count is distinct payment ids, not ledger lines. Those rows
    are not payments: the server's own attempt rows say the chain outcome
    is unknown, and a settled row without a hash cannot be deduped.
    """
    import x402
    path = x402._ledger_path()
    mainnet = x402.NETWORK_BASE_MAINNET
    sepolia = x402.NETWORK_BASE_SEPOLIA
    rows, ok = _read_jsonl(path)
    if not ok:
        return [], False, 0
    # ident -> list of settled rows that share it, used only for the no-hash bucket
    no_hash: set[str] = set()
    no_hash_anon = 0
    by_tx: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        if row.get("settled") is not True:
            continue
        network = row.get("network") if isinstance(row.get("network"), str) else ""
        tx = row.get("tx_hash") if isinstance(row.get("tx_hash"), str) else ""
        tx = tx.strip().lower()
        when = _parse_ts(row.get("ts"))
        if not tx or not network or when is None:
            ident = row.get("id")
            if isinstance(ident, str) and ident:
                no_hash.add(ident)
            else:
                no_hash_anon += 1
            continue
        by_tx[(network, tx)].append(row | {"_ts": when})
    facts = []
    for (network, tx), group in by_tx.items():
        if network == mainnet:
            mode: bool | None = True
        elif network == sepolia:
            mode = False
        else:
            mode = None
        stamped = [row for row in group if isinstance(row.get("_ts"), datetime)]
        if not stamped:
            continue
        pay_ts = min(row["_ts"] for row in stamped)
        delivered = [
            row["_ts"] for row in stamped
            if row.get("delivered") is True and isinstance(row.get("receipt_id"), str) and row.get("receipt_id")
        ]
        wallets = set()
        for row in stamped:
            payer = row.get("payer")
            if isinstance(payer, str) and payer.strip():
                wallets.add(payer.strip().lower())
        facts.append({
            "ts": pay_ts,
            "kind": "payment",
            "livemode": mode,
            "pi": "",
            "charge": "",
            "network": network,
            "tx": tx,
            "email": "",
            "customer": "",
            "wallet": next(iter(wallets), ""),
            "wallets": wallets,
            "measures": True,
            "delivered_at": min(delivered) if delivered else None,
            "extent": "",
            "source": "x402",
        })
    return facts, True, len(no_hash) + no_hash_anon


class _Exclusion:
    def __init__(self, applied: bool, emails: set[str], wallets: set[str], customers: set[str]):
        self.applied = applied
        self.emails = emails
        self.wallets = wallets
        self.customers = customers

    def matches(self, emails: set[str], wallets: set[str], customers: set[str]) -> bool:
        if not self.applied:
            return False
        return bool(
            emails & self.emails or wallets & self.wallets or customers & self.customers
        )


def load_exclusion() -> _Exclusion:
    path = exclusion_path()
    if path is None:
        return _Exclusion(True, set(), set(), set())
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeError):
        return _Exclusion(False, set(), set(), set())
    if not isinstance(parsed, dict):
        return _Exclusion(False, set(), set(), set())
    emails = parsed.get("emails")
    wallets = parsed.get("wallets")
    customers = parsed.get("customer_ids")
    if not all(isinstance(item, list) for item in (emails, wallets, customers)):
        return _Exclusion(False, set(), set(), set())
    return _Exclusion(
        True,
        {_email_of(item) for item in emails if _email_of(item)},
        {item.strip().lower() for item in wallets if isinstance(item, str) and item.strip()},
        {_token(item) for item in customers if _token(item)},
    )


def _keys(fact: dict) -> list[tuple]:
    found = []
    if fact.get("pi"):
        found.append(("pi", fact["pi"]))
    if fact.get("charge"):
        found.append(("ch", fact["charge"]))
    if fact.get("tx") and fact.get("network"):
        found.append(("tx", fact["network"], fact["tx"]))
    return found


class _UF:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def find(self, item: int) -> int:
        self.parent.setdefault(item, item)
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, left: int, right: int) -> None:
        root_left, root_right = self.find(left), self.find(right)
        if root_left != root_right:
            self.parent[root_right] = root_left


def _merge_mode(current: bool | None, new: bool | None) -> bool | None:
    if current is None:
        return new
    if new is None or current == new:
        return current
    return None


_EXTENT_RANK = {"": 0, "partial": 1, "unknown": 2, "full": 3}


def _worse_extent(current: str, new: str) -> str:
    if _EXTENT_RANK.get(new, 0) > _EXTENT_RANK.get(current, 0):
        return new
    return current


def _in_window(when: datetime, cutoff: datetime, now: datetime) -> bool:
    return cutoff <= when <= now


def _blank_summary(exclusion: _Exclusion, stripe_ok: bool, x402_ok: bool) -> dict:
    notes = list(NOTES)
    if not exclusion.applied:
        notes.append(_EXCLUSION_UNREAD)
    if not stripe_ok or not x402_ok:
        notes.append("A payment ledger could not be read. Counts from the ledger that failed are missing, so these totals are a lower bound, not a full count.")
    return {
        "confirmed_live": 0,
        "paid_net": 0,
        "refunds": 0,
        "partial_refunds": 0,
        "test_mode_excluded": 0,
        "internal_excluded": None if not exclusion.applied else 0,
        "mode_unmeasured": 0,
        "unkeyed_not_counted": 0,
        "settled_without_tx": 0,
        "delivered_with_receipt": None,
        "delivery_not_measured": 0,
        "repeats": 0,
        "repeats_not_measured": 0,
        "refunds_for_older_payments": 0,
        "refunds_unlinked": 0,
        "internal_exclusion_applied": exclusion.applied,
        "ledger_readable": stripe_ok and x402_ok,
        "reasons": {},
        "notes": notes,
    }


def summarize(now: datetime | None = None, window_days: int = 30) -> dict:
    """Aggregate confirmed payments in the trailing window. Counts only."""
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    cutoff = now - timedelta(days=window_days)
    exclusion = load_exclusion()
    stripe, stripe_ok = _stripe_facts()
    try:
        chain, x402_ok, no_tx = _x402_facts()
    except Exception:  # noqa: BLE001 — a broken import or ledger is "not read", not zero claimed as complete
        chain, x402_ok, no_tx = [], False, 0
    summary = _blank_summary(exclusion, stripe_ok, x402_ok)
    summary["settled_without_tx"] = no_tx if x402_ok else 0

    payments = [fact for fact in stripe + chain if fact["kind"] == "payment"]
    refunds = [fact for fact in stripe if fact["kind"] == "refund"]
    uf = _UF()
    key_owner: dict[tuple, int] = {}
    owned: list[int] = []
    unkeyed: list[dict] = []
    for index, fact in enumerate(payments):
        keys = _keys(fact)
        if not keys:
            unkeyed.append(fact)
            continue
        uf.find(index)
        for key in keys:
            if key in key_owner:
                uf.union(index, key_owner[key])
            else:
                key_owner[key] = index
        owned.append(index)

    buckets: dict[int, list[dict]] = defaultdict(list)
    for index in owned:
        buckets[uf.find(index)].append(payments[index])

    groups = []
    for facts in buckets.values():
        group = {
            "ts": min(fact["ts"] for fact in facts),
            "livemode": None,
            "emails": set(),
            "customers": set(),
            "wallets": set(),
            "measures": False,
            "delivered_at": None,
            "extent": "",
            "refund_ts": None,
        }
        for fact in facts:
            group["livemode"] = _merge_mode(group["livemode"], fact["livemode"])
            if fact["email"]:
                group["emails"].add(fact["email"])
            if fact["customer"]:
                group["customers"].add(fact["customer"])
            if fact["wallet"]:
                group["wallets"].add(fact["wallet"])
            for extra in fact.get("wallets") or ():
                if isinstance(extra, str) and extra:
                    group["wallets"].add(extra)
            group["measures"] = group["measures"] or bool(fact["measures"])
            delivered = fact.get("delivered_at")
            if isinstance(delivered, datetime) and (group["delivered_at"] is None or delivered < group["delivered_at"]):
                group["delivered_at"] = delivered
        groups.append(group)

    # `groups` was appended in the same order as `buckets`.
    root_to_group = {root: group for (root, _), group in zip(buckets.items(), groups)}
    root_of_key = {key: root_to_group[uf.find(index)] for key, index in key_owner.items()}

    for refund in refunds:
        keys = _keys(refund)
        target = next((root_of_key[key] for key in keys if key in root_of_key), None)
        if target is None:
            if refund["livemode"] is True and _in_window(refund["ts"], cutoff, now):
                summary["refunds_unlinked"] += 1
            elif refund["livemode"] is None and _in_window(refund["ts"], cutoff, now):
                summary["mode_unmeasured"] += 1
            continue
        target["extent"] = _worse_extent(target["extent"], refund.get("extent") or "unknown")
        if target["refund_ts"] is None or refund["ts"] < target["refund_ts"]:
            target["refund_ts"] = refund["ts"]

    for fact in unkeyed:
        if not _in_window(fact["ts"], cutoff, now):
            continue
        if fact["livemode"] is False:
            summary["test_mode_excluded"] += 1
        else:
            # Live, or mode unknown: either way it has no payment object to dedupe on.
            summary["unkeyed_not_counted"] += 1

    # Every live, non-internal payment, including ones older than the window.
    # The window decides what is counted. The older ones only supply the first
    # receipt time a later payment is measured against.
    live_groups = []
    for group in groups:
        in_window = _in_window(group["ts"], cutoff, now)
        mode = group["livemode"]
        internal = exclusion.matches(group["emails"], group["wallets"], group["customers"])
        if mode is False:
            if in_window:
                summary["test_mode_excluded"] += 1
            continue
        if mode is None:
            if in_window:
                summary["mode_unmeasured"] += 1
            continue
        if internal:
            if in_window and summary["internal_excluded"] is not None:
                summary["internal_excluded"] += 1
            continue
        live_groups.append(group)
        if not in_window:
            if group["extent"] in {"full", "unknown"} and group["refund_ts"] is not None and _in_window(group["refund_ts"], cutoff, now):
                summary["refunds_for_older_payments"] += 1
            continue
        summary["confirmed_live"] += 1
        if group["extent"] in {"full", "unknown"}:
            summary["refunds"] += 1
        elif group["extent"] == "partial":
            summary["partial_refunds"] += 1
            summary["paid_net"] += 1
        else:
            summary["paid_net"] += 1
        if not group["measures"]:
            summary["delivery_not_measured"] += 1

    in_window_live = [group for group in live_groups if _in_window(group["ts"], cutoff, now)]
    measuring = [group for group in in_window_live if group["measures"]]
    if measuring:
        summary["delivered_with_receipt"] = sum(1 for group in measuring if group["delivered_at"] is not None)
        if summary["delivery_not_measured"]:
            summary["reasons"]["delivered_with_receipt"] = _RECEIPT_SOME
    else:
        summary["reasons"]["delivered_with_receipt"] = _RECEIPT_NONE

    summary["repeats"], summary["repeats_not_measured"] = _repeats(live_groups, cutoff, now)
    if summary["repeats_not_measured"]:
        summary["reasons"]["repeats"] = (
            "Some later payments have no receipt time on that payer, so they "
            "are counted as not measured rather than as repeats."
        )
    return summary


def _payer_tokens(group: dict) -> set[str]:
    tokens = set()
    for email in group["emails"]:
        tokens.add("e:" + email)
    for customer in group["customers"]:
        tokens.add("c:" + customer)
    for wallet in group["wallets"]:
        tokens.add("w:" + wallet)
    return tokens


def _repeats(groups: list[dict], cutoff: datetime, now: datetime) -> tuple[int, int]:
    """(measured repeats in the window, later payments that cannot be classified).

    `groups` is every live, non-internal payment still on the ledger, including
    ones older than the window. Only a payment inside the window is counted.
    The older payment is there so its receipt time can make a later one a repeat.
    """
    uf = _UF()
    token_owner: dict[str, int] = {}
    anonymous: list[int] = []
    clustered: list[int] = []
    for index, group in enumerate(groups):
        tokens = _payer_tokens(group)
        if not tokens:
            anonymous.append(index)
            continue
        uf.find(index)
        for token in tokens:
            if token in token_owner:
                uf.union(index, token_owner[token])
            else:
                token_owner[token] = index
        clustered.append(index)
    clusters: dict[int, list[dict]] = defaultdict(list)
    for index in clustered:
        clusters[uf.find(index)].append(groups[index])
    repeats = 0
    unknown = 0
    for members in clusters.values():
        members.sort(key=lambda group: group["ts"])
        delivered = [group for group in members if group["delivered_at"] is not None]
        if not delivered:
            # The earliest payment in the cluster is not a repeat. Every later
            # one inside the window would be, if a receipt time existed.
            unknown += sum(1 for group in members[1:] if _in_window(group["ts"], cutoff, now))
            continue
        first = min(delivered, key=lambda group: (group["delivered_at"], group["ts"]))
        threshold = first["delivered_at"] + _REPEAT_AFTER
        for group in members:
            if group is first:
                continue
            if group["ts"] >= threshold and _in_window(group["ts"], cutoff, now):
                repeats += 1
    return repeats, unknown
