// Exam page: countdown display, auto-submit on timeout, and integrity signals.
// The server enforces all deadlines; this script only keeps the candidate informed.
(function () {
  "use strict";
  var bar = document.getElementById("exam-bar");
  var form = document.getElementById("answer-form");
  if (!bar || !form) return;

  var csrf = document.querySelector('meta[name="csrf-token"]').content;
  var started = Date.now();
  var qSeconds = parseInt(bar.dataset.questionSeconds, 10);
  var examSeconds = parseInt(bar.dataset.examSeconds, 10);
  var position = parseInt(bar.dataset.position, 10);
  var qTimer = document.getElementById("q-timer");
  var examTimer = document.getElementById("exam-timer");
  var submitting = false;

  function fmt(s) {
    var m = Math.floor(s / 60), r = s % 60;
    return m > 0 ? m + "m " + (r < 10 ? "0" : "") + r + "s" : r + "s";
  }

  function submit() {
    if (submitting) return;
    submitting = true;
    form.submit();
  }

  form.addEventListener("submit", function () { submitting = true; });

  function tick() {
    var elapsed = Math.floor((Date.now() - started) / 1000);
    var q = Math.max(0, qSeconds - elapsed);
    var e = Math.max(0, examSeconds - elapsed);
    if (qTimer) {
      qTimer.textContent = fmt(q);
      qTimer.classList.toggle("urgent", q <= 15);
    }
    examTimer.textContent = fmt(e);
    examTimer.classList.toggle("urgent", e <= 60);
    if (q <= 0) submit(); // q never exceeds remaining exam time
    else window.setTimeout(tick, 250);
  }
  tick();

  window.addEventListener("beforeunload", function (ev) {
    if (!submitting) { ev.preventDefault(); ev.returnValue = ""; }
  });

  var counter = document.getElementById("char-count");
  var answer = document.getElementById("answer");
  if (counter && answer) {
    answer.addEventListener("input", function () { counter.textContent = answer.value.length; });
  }

  var url = bar.dataset.eventUrl;
  function signal(name) {
    if (submitting) return;
    fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify({ event: name, position: position }),
      keepalive: true
    }).catch(function () {});
  }
  document.addEventListener("visibilitychange", function () {
    signal(document.hidden ? "visibility_hidden" : "visibility_visible");
  });
  document.addEventListener("paste", function () { signal("paste"); });
})();
