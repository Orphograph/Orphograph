// Local buyer-side evidence. Runs in a browser or Node 22+ without dependencies.
const ExpenseReport = (() => {
  "use strict";
  const version = "orphograph-expense-v1";
  const digestPattern = /^[a-f0-9]{64}$/;
  const idPattern = /^[A-Za-z0-9_-]{1,96}$/;
  const encoder = new TextEncoder();
  const hex = bytes => Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
  const bytes = s => Uint8Array.from(s.match(/../g), v => parseInt(v, 16));
  const hash = async data => hex(new Uint8Array(await crypto.subtle.digest("SHA-256", data)));
  function requireValue(test, message) { if (!test) throw new Error(message); }
  function obj(v) { return v !== null && typeof v === "object" && !Array.isArray(v); }
  function fields(v, names) {
    requireValue(obj(v) && Object.keys(v).every(k => names.includes(k)), "Unexpected field in evidence");
  }
  function index(rows, names) {
    requireValue(Array.isArray(rows) && rows.length <= 10000, "Expected up to 10,000 rows per list");
    const map = new Map();
    for (const row of rows) {
      fields(row, names);
      requireValue(typeof row.id === "string" && idPattern.test(row.id) && !map.has(row.id),
        "Invalid or duplicate call ID in a list");
      map.set(row.id, row);
    }
    return map;
  }
  // V1 records use strings, booleans and null. Sort keys recursively before hashing.
  function canonical(v) {
    if (obj(v)) return "{" + Object.keys(v).sort().map(k => JSON.stringify(k) + ":" + canonical(v[k])).join(",") + "}";
    if (Array.isArray(v)) return "[" + v.map(canonical).join(",") + "]";
    return JSON.stringify(v);
  }
  function decimal(v) {
    requireValue(typeof v === "string" && v.length <= 80 && /^(0|[1-9]\d*)(\.\d+)?$/.test(v) && /[1-9]/.test(v),
      "Expected a positive decimal amount as a string");
    return v.includes(".") ? v.replace(/0+$/, "").replace(/\.$/, "") : v;
  }
  const asset = "524C555344000000000000000000000000000000";
  const issuer = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De";
  async function paymentStatus(charge, tx) {
    if (!charge) return "unbilled";
    if (!tx) return "unknown";
    if (charge.network !== "xrpl:0") return "unverified-network";
    const delivered = tx.meta?.delivered_amount;
    const payment = tx.tx_json || tx;
    if (tx.validated !== true) return "unknown";
    const matches = tx.meta?.TransactionResult === "tesSUCCESS" && payment.TransactionType === "Payment" &&
      charge.asset === asset && charge.issuer === issuer && delivered?.currency === asset &&
      delivered.issuer === issuer && payment.Destination === charge.payTo &&
      typeof charge.invoiceId === "string" && charge.invoiceId.length > 0 &&
      payment.InvoiceID?.toLowerCase() === await hash(encoder.encode(charge.invoiceId)) &&
      typeof charge.transaction === "string" && typeof tx.hash === "string" && tx.hash.toLowerCase() === charge.transaction.toLowerCase() &&
      typeof delivered.value === "string" && decimal(delivered.value) === decimal(charge.amount);
    return matches ? "matches-supplied-ledger-record" : "mismatch";
  }
  const pairBytes = (left, right) => new Uint8Array([1, ...bytes(left), ...bytes(right)]);
  const pair = (left, right) => hash(pairBytes(left, right));
  async function leafBytes(record) {
    const path = encoder.encode(version + "/" + record.id);
    return new Uint8Array([0, ...path, 0, ...bytes(await hash(encoder.encode(canonical(record))))]);
  }
  const leaf = async record => hash(await leafBytes(record));
  async function build(input) {
    fields(input, ["charges","outputs","ledger"]);
    const charges = index(input.charges, ["id","network","asset","issuer","amount","payTo","invoiceId","transaction",
      "expectedOutput","mandateHash","offerHash","receiptHash"]);
    const outputs = index(input.outputs, ["id","sha256","reportHash"]);
    const ledger = index(input.ledger || [], ["id","result"]);
    for (const [id, item] of ledger) requireValue(charges.has(id) && obj(item.result), "Ledger record requires a corresponding charge");
    const ids = [...new Set([...charges.keys(), ...outputs.keys()])].sort();
    requireValue(ids.length > 0, "The batch is empty");
    const transactions = new Map();
    for (const c of charges.values()) {
      for (const k of Object.keys(c)) requireValue(typeof c[k] === "string" && c[k].length > 0 && c[k].length <= 512, "Invalid charge field: " + k);
      for (const k of ["network","asset","amount","payTo"]) requireValue(Boolean(c[k]), "Missing " + k);
      decimal(c.amount);
      for (const k of ["expectedOutput","mandateHash","offerHash","receiptHash"]) {
        if (k in c) requireValue(digestPattern.test(c[k]), "Invalid digest: " + k);
      }
      if (c.transaction) {
        if (c.network === "xrpl:0") requireValue(/^[a-fA-F0-9]{64}$/.test(c.transaction), "Invalid XRPL transaction hash");
        const key = c.network + "/" + c.transaction.toLowerCase();
        transactions.set(key, (transactions.get(key) || 0) + 1);
      }
    }
    const records = [];
    for (const id of ids) {
      const charge = charges.get(id) || null, output = outputs.get(id) || null;
      if (output) for (const key of ["sha256", ...("reportHash" in output ? ["reportHash"] : [])]) {
        requireValue(typeof output[key] === "string" && digestPattern.test(output[key]), "Invalid output digest");
      }
      const tx = ledger.get(id)?.result;
      let settlement = await paymentStatus(charge, tx);
      if (charge?.transaction && transactions.get(charge.network + "/" + charge.transaction.toLowerCase()) > 1) settlement = "shared-transaction-review";
      const delivery = !charge ? "unbilled-output" : !output ? "missing-response" :
        charge.expectedOutput && charge.expectedOutput !== output.sha256 ? "output-mismatch" : "response-recorded";
      records.push({version,id, salt:hex(crypto.getRandomValues(new Uint8Array(16))), charge, output,
        ledgerHash:tx ? await hash(encoder.encode(canonical(tx))) : null, settlement, delivery});
    }
    const levels = [await Promise.all(records.map(leaf))];
    while (levels.at(-1).length > 1) {
      const layer = levels.at(-1), next = [];
      for (let i = 0; i < layer.length; i += 2) next.push(layer[i+1] ? pair(layer[i],layer[i+1]) : layer[i]);
      levels.push(await Promise.all(next));
    }
    const root = levels.at(-1)[0];
    const proofs = records.map((record, i) => {
      const siblings = [];
      for (const layer of levels.slice(0,-1)) {
        if (i % 2) siblings.push(["left",layer[i-1]]);
        else if (i+1 < layer.length) siblings.push(["right",layer[i+1]]);
        i = Math.floor(i/2);
      }
      return {record,siblings};
    });
    const totals = new Map();
    for (const charge of charges.values()) {
      const key = JSON.stringify([charge.network, charge.asset, charge.issuer || ""]);
      const [whole, fraction = ""] = charge.amount.split(".");
      const total = totals.get(key) || {units:0n, scale:0};
      const scale = Math.max(total.scale, fraction.length);
      total.units = total.units * 10n ** BigInt(scale-total.scale) +
        BigInt(whole+fraction) * 10n ** BigInt(scale-fraction.length);
      total.scale = scale;
      totals.set(key,total);
    }
    const billed = Array.from(totals, ([key, {units,scale}]) => {
      const [network,asset,issuer] = JSON.parse(key);
      const digits = units.toString().padStart(scale+1,"0");
      const amount = scale ? digits.slice(0,-scale)+"."+digits.slice(-scale) : digits;
      return {network,asset,issuer,amount};
    });
    return {version,root,proofs,billed};
  }
  async function rootInput(proof) {
    requireValue(obj(proof?.record) && proof.record.version === version && typeof proof.record.id === "string" &&
      idPattern.test(proof.record.id) && Array.isArray(proof.siblings) && proof.siblings.length <= 32, "Invalid proof");
    let input = await leafBytes(proof.record);
    for (const s of proof.siblings) {
      requireValue(Array.isArray(s) && s.length === 2 && ["left","right"].includes(s[0]) &&
        typeof s[1] === "string" && digestPattern.test(s[1]), "Invalid proof sibling");
      const child = await hash(input);
      input = s[0] === "left" ? pairBytes(s[1], child) : pairBytes(child, s[1]);
    }
    return input;
  }
  async function verify(proof, trustedRoot) {
    requireValue(typeof trustedRoot === "string" && digestPattern.test(trustedRoot), "Supply the 64-character root from the independent receipt");
    return await hash(await rootInput(proof)) === trustedRoot;
  }
  async function mcpFile(report) {
    requireValue(report?.version === version && Array.isArray(report.proofs) && report.proofs.length > 0, "Expected a saved expense report");
    const input = await rootInput(report.proofs[0]);
    requireValue(await hash(input) === report.root, "Proof does not match the saved report root");
    return input;
  }
  return {build, verify, hash, mcpFile};
})();
if (typeof module !== "undefined" && module.exports) module.exports = ExpenseReport;
