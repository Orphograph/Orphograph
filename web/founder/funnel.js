/* Checkout return events are not settlement evidence. */
(function () {
  var $ = function (id) { return document.getElementById(id); };

  // Safe DOM helpers — never use innerHTML with server-supplied data.
  function el(tag, props, children) {
    var n = document.createElement(tag);
    if (props) for (var k in props) {
      if (k === "class") n.className = props[k];
      else if (k === "text") n.textContent = props[k];
      else n.setAttribute(k, props[k]);
    }
    if (children) children.forEach(function (c) { n.appendChild(c); });
    return n;
  }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  var FUNNEL = [
    ["drop_zone_visible",          "Drop zone visible"],
    ["file_anchored",              "File anchored"],
    ["checkout_clicked",           "Checkout clicked"],
    ["checkout_returned_success",  "Checkout return events"]
  ];
  var RATES = [
    ["visible_to_anchored",  "visible → anchored"],
    ["anchored_to_checkout", "anchored → checkout"]
  ];

  function rateClass(v) {
    return v === 0 ? "zero" : v < 5 ? "low" : v < 25 ? "mid" : "high";
  }

  function paintTotals(totals, sourceAvailable, windowComplete) {
    var root = $("totals"); clear(root);
    FUNNEL.forEach(function (kv) {
      var v = totals && totals[kv[0]];
      var known = sourceAvailable && typeof v === "number" && Number.isFinite(v);
      root.appendChild(el("div", {class: "stat"}, [
        el("div", {class: "label", text: kv[1]}),
        el("div", {class: "val", text: known ? v.toLocaleString() : "not measured"}),
        el("div", {class: "sub", text: !known ? "source unavailable" :
          windowComplete ? "30d recorded events" : "retained 30d count (lower bound)"})
      ]));
    });
  }

  function paintRates(rates, unmeasured) {
    var root = $("rates"); clear(root);
    RATES.forEach(function (kv) {
      var v = rates ? rates[kv[0]] : undefined;
      // null/undefined means the server could not compute this rate at all.
      // `|| 0` used to turn that into a confident "0.0%", which reads as a
      // measured total failure rather than as no measurement.
      if (typeof v !== "number") {
        var why = (unmeasured && unmeasured[kv[0]]) || "not measured in this window";
        root.appendChild(el("div", {class: "rate-row"}, [
          el("div", {class: "name", text: kv[1]}),
          el("div", {class: "pct rate-unmeasured", text: "not measured"}),
          el("div", {class: "sub", text: why})
        ]));
        return;
      }
      root.appendChild(el("div", {class: "rate-row"}, [
        el("div", {class: "name", text: kv[1]}),
        el("div", {class: "pct " + rateClass(v), text: v.toFixed(1) + "%"})
      ]));
    });
  }

  function paintSeries(series, sourceAvailable, windowComplete) {
    var root = $("series-wrap"); clear(root);
    if (!sourceAvailable || !series || !series.length) {
      root.appendChild(el("div", {class: "empty", text:
        !sourceAvailable ? "Source unavailable: daily event counts are not measured." :
          !windowComplete ? "No retained funnel events in this incomplete window." :
          "no funnel events recorded in the last 30 days yet — visit the site, drop a file, then refresh"}));
      return;
    }
    var tbl = el("table", null, null);
    var thead = el("thead", null, null);
    var headRow = el("tr", null, null);
    headRow.appendChild(el("th", {text: "Date"}));
    FUNNEL.forEach(function (kv) { headRow.appendChild(el("th", {text: kv[1]})); });
    thead.appendChild(headRow); tbl.appendChild(thead);
    var tbody = el("tbody", null, null);
    series.forEach(function (row) {
      var tr = el("tr", null, null);
      tr.appendChild(el("td", {text: String(row.date || "")}));
      FUNNEL.forEach(function (kv) {
        var v = row[kv[0]] || 0;
        tr.appendChild(el("td", {text: v ? String(v) : "—"}));
      });
      tbody.appendChild(tr);
    });
    tbl.appendChild(tbody);
    root.appendChild(tbl);
  }

  function paint(data) {
    $("auth-card").hidden = true;
    $("content").hidden = false;
    var ts = String(data.timestamp || "");
    $("ts").textContent = ts ? ("updated " + ts.replace("T", " ").replace("Z", " UTC").substring(0, 19)) : "";
    var sourceAvailable = data.source_available === true;
    var windowComplete = sourceAvailable && data.window_complete === true;
    paintTotals(data.totals_30d, sourceAvailable, windowComplete);
    paintRates(windowComplete ? data.rates_30d_pct : null, data.unmeasured_reason);
    paintSeries(data.series_by_day, sourceAvailable, windowComplete);
    $("meta").textContent =
      "events_scanned=" + (sourceAvailable && typeof data.events_scanned === "number" ? data.events_scanned : "not measured") +
      " · window=30d · timezone=UTC · " + (!sourceAvailable ? "source unavailable" :
        windowComplete ? "complete retained window" : "incomplete retained window");
  }

  function load() {
    var t = $("token").value.trim();
    if (!t) { $("err").textContent = "token required"; return; }
    $("err").textContent = "loading…";
    fetch("/api/founder/funnel", { headers: { "X-Orpho-Founder": t } })
      .then(function (r) {
        if (r.status === 404) { throw new Error("404 — token wrong, or ORPHO_FOUNDER_TOKEN not set on server"); }
        if (r.status === 503) {
          return r.json().then(function (data) {
            if (data && data.source_available === false) return data;
            throw new Error("HTTP 503");
          });
        }
        if (!r.ok) { throw new Error("HTTP " + r.status); }
        return r.json();
      })
      .then(function (data) {
        $("err").textContent = "";
        paint(data);
      })
      .catch(function (e) {
        $("err").textContent = String(e.message || e);
      });
  }

  $("load-btn").addEventListener("click", load);
  $("token").addEventListener("keydown", function (e) {
    if (e.key === "Enter") load();
  });
})();
