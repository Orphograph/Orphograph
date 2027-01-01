"use strict";
(() => {
  const el = id => document.getElementById(id);
  const status = message => { el("status").textContent = message; };
  let current, receipt;
  let generation = 0;
  function download(name, data) {
    const url = URL.createObjectURL(new Blob([JSON.stringify(data,null,2)], {type:"application/json"}));
    const a = document.createElement("a");
    a.href = url; a.download = name; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }
  function invalidate() {
    generation++;
    current = receipt = null;
    el("results").hidden = true;
    el("receipt").hidden = true;
    el("seal").disabled = false;
    status("");
  }
  el("source").oninput = invalidate;
  el("load").onchange = async () => {
    invalidate();
    const token = generation;
    try {
      const file = el("load").files[0];
      if (!file) return;
      if (file.size > 16000000) throw new Error("Choose a JSON file smaller than 16 MB");
      const source = await file.text();
      if (token === generation) el("source").value = source;
    } catch(e) { status(e.message); }
  };
  el("demo").onclick = async () => {
    invalidate();
    const token = generation;
    const amount = {network:"xrpl:0",asset:"524C555344000000000000000000000000000000",issuer:"rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De",amount:"0.01",payTo:"example-merchant"};
    const sha256 = await ExpenseReport.hash(new TextEncoder().encode("sample response"));
    if (token === generation) el("source").value = JSON.stringify({charges:[{id:"call-01",...amount},{id:"call-02",...amount}],outputs:[{id:"call-01",sha256}]},null,2);
  };
  el("build").onclick = async () => {
    invalidate();
    const token = generation;
    try {
      const batch = await ExpenseReport.build(JSON.parse(el("source").value));
      if (token !== generation) return;
      current = batch;
      el("root").textContent = batch.root;
      el("totals").textContent = batch.billed.map(t => t.amount+" "+(t.asset==="524C555344000000000000000000000000000000" && t.issuer==="rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De" ? "RLUSD" : t.asset)+" ("+t.network+")").join(" · ") || "No billed calls";
      el("rows").replaceChildren();
      for (const proof of batch.proofs) {
        const tr = document.createElement("tr");
        for (const v of [proof.record.id,proof.record.delivery,proof.record.settlement]) {
          const td = document.createElement("td"); td.textContent = v; tr.append(td);
        }
        const td = document.createElement("td"), button = document.createElement("button");
        button.textContent = "Export proof"; button.type = "button";
        button.setAttribute("aria-label", "Export proof for "+proof.record.id);
        button.setAttribute("aria-describedby", "proof-disclosure");
        button.onclick = () => download(proof.record.id+"-proof.json",proof);
        td.append(button); tr.append(td); el("rows").append(tr);
      }
      el("results").hidden = false;
      status(batch.proofs.length+" call records reconciled locally.");
    } catch(e) { if (token === generation) status(e.message); }
  };
  el("save").onclick = () => download("private-expense-report.json", {...current,receipt});
  el("seal").onclick = async () => {
    const batch = current;
    if (!batch || el("seal").disabled) return;
    el("seal").disabled = true;
    try {
      const res = await fetch("/api/anchor",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({hash_hex:batch.root})});
      if (batch !== current) return;
      if (!res.ok) throw new Error("Anchor returned HTTP "+res.status+". Keep your report. An x402 client can submit the same root to /api/anchor/paid.");
      const data = await res.json();
      if (batch !== current) return;
      if (data.hash_hex !== batch.root || !/^[A-Za-z0-9_-]{1,128}$/.test(data.receipt_id || "")) throw new Error("Receipt does not identify this root");
      receipt = data;
      el("receipt").href = "/r/"+encodeURIComponent(data.receipt_id);
      el("receipt").hidden = false;
      status("Receipt issued. Save the report and check Bitcoin confirmation on the receipt.");
    } catch(e) { if (batch === current) { el("seal").disabled=false; status(e.message); } }
  };
  el("verify").onclick = async () => {
    try {
      const file = el("proof").files[0];
      if (!file || file.size > 16000000) throw new Error("Choose a single-call proof under 16 MB");
      const ok = await ExpenseReport.verify(JSON.parse(await file.text()), el("trusted").value.trim());
      el("verdict").textContent = ok ? "Inclusion verified against the supplied root." : "Proof does not match the supplied root.";
    } catch(e) { el("verdict").textContent=e.message; }
  };
})();
