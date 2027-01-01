// One read-only health observation from this browser; never a global outage verdict.
(function () {
  "use strict";
  var t0 = performance.now();
  var pill = document.getElementById("status-pill");
  var detail = document.getElementById("status-detail");
  var rtt = document.getElementById("status-rtt");
  if (!pill || !detail || !rtt) return;

  function show(kind, label, reason, answered) {
    pill.className = "status-pill " + kind;
    pill.textContent = label;
    detail.textContent = reason;
    rtt.textContent = answered ? (performance.now() - t0).toFixed(0) + " ms" : "—";
  }

  var controller = new AbortController();
  var timeout = setTimeout(function () {
    controller.abort();
  }, 8000);
  var answered = false;
  fetch("/api/health", { method: "GET", cache: "no-store", signal: controller.signal })
    .then(function (r) {
      answered = true;
      if (r.status !== 200) {
        show("pending", "health not verified", "HTTP " + r.status + " from this browser", true);
        return;
      }
      if (!/^application\/json(?:\s*;|\s*$)/i.test(r.headers.get("content-type") || "")) {
        show("pending", "health not verified", "Unexpected response format", true);
        return;
      }
      return r.json().then(function (body) {
        if (body && body.ok === true) {
          show("ok", "health check passed", "HTTP 200 · from this browser", true);
        } else if (body && body.ok === false) {
          show("fail", "endpoint reports a problem", "HTTP 200 · from this browser", true);
        } else {
          show("pending", "health not verified", "Health result missing or invalid", true);
        }
      });
    })
    .catch(function () {
      show("pending", "health not verified", answered ? "Response could not be read" : "No response from this browser", answered);
    })
    .finally(function () { clearTimeout(timeout); });
})();
