// Static "Try it" page. Pasted text is diagnosed by the desk's Python offline engine running in Pyodide,
// loaded from this site on first use. Benchmark incidents come from benchmark.json (recorded run 1).
// Everything is rendered with textContent, never as HTML. Nothing is sent anywhere.

const $ = (id) => document.getElementById(id);
const MAX_CHARS = 20000;
const SAMPLES = {
  "Stripe signature error": 'Stripe webhook delivery failed: 400 Bad Request\n{"error": "No signatures found matching the expected signature for payload"}',
  "GitHub 403": 'POST https://api.github.com/repos/acme/shop/issues -> 403\n{"message": "You have exceeded a secondary rate limit. Please wait a few minutes before you try again.", "documentation_url": "https://docs.github.com/rest/overview/rate-limits"}',
  "Expired API token": 'GET /demo-api/v1/orders -> HTTP 401\n{"error": "token_expired", "message": "The access token expired"}',
  "Something vague": "Hi, orders from yesterday never showed up in our system. Can you check?",
};

let data = null;      // benchmark.json
let engine = null;    // Promise of the Python browser_engine module

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v; else node.setAttribute(k, v);
  }
  for (const c of children) if (c !== null && c !== undefined) node.append(c instanceof Node ? c : String(c));
  return node;
}
const pct = (x) => `${(100 * x).toFixed(1)}%`;
async function getFile(name) {
  const r = await fetch(name);
  if (!r.ok) throw new Error(`${name}: HTTP ${r.status}`);
  return r;
}
const label = (cause) => (data && data.causes[cause]) || cause;

function showError(message) {
  const box = $("error");
  box.textContent = message || "";
  box.hidden = !message;
}

function loadEngine() {
  if (!engine) {
    engine = (async () => {
      $("engine-status").textContent = "Loading engine… (first time only)";
      const { loadPyodide } = await import("./pyodide/pyodide.mjs");
      const pyodide = await loadPyodide({ indexURL: new URL("./pyodide/", document.baseURI).href });
      const zip = await (await getFile("engine.zip")).arrayBuffer();
      pyodide.unpackArchive(zip, "zip", { extractDir: "/home/pyodide/engine" });
      pyodide.runPython("import sys; sys.path.insert(0, '/home/pyodide/engine')");
      $("engine-status").textContent = "Engine ready. It runs in this tab.";
      return pyodide.pyimport("browser_engine");
    })();
    engine.catch(() => { engine = null; $("engine-status").textContent = "The engine did not load. Reload the page to try again."; });
  }
  return engine;
}

function diagnosisView(dx, by) {
  const human = dx.root_cause === "needs_human";
  const calls = dx.tool_calls || [];
  const verdict = el("div", { class: `verdict ${human ? "human" : ""}` },
    el("p", { class: "by" }, by),
    el("h2", { class: "verdict-title" }, label(dx.root_cause)),
    el("p", { class: "conf" }, "Confidence: ", el("b", {}, dx.confidence), ` · ${calls.length} of 5 tool calls`));
  const evidence = (dx.evidence || []).length
    ? el("ul", { class: "evidence" }, ...dx.evidence.map((e) => el("li", {}, el("span", { class: "src" }, e.tool), e.fact)))
    : el("p", { class: "muted" }, "No evidence was strong enough to name a cause.");
  const left = el("div", {},
    el("section", {}, el("h3", {}, "Evidence"), evidence,
      ...((dx.missing_info || []).length ? [el("h3", {}, "What a human would ask for"),
        el("ul", {}, ...dx.missing_info.map((m) => el("li", {}, m)))] : [])),
    el("section", {}, el("h3", {}, "Draft reply to the customer"), el("blockquote", {}, dx.customer_reply),
      el("p", { class: "muted small" }, "On the desk a reviewer edits and approves this before it counts as sent.")),
    el("section", {}, el("h3", {}, "Escalation note for engineering"), el("pre", { class: "note" }, dx.escalation_note)));
  const trail = calls.length
    ? el("ol", { class: "trail" }, ...calls.map((c) => el("li", {}, el("span", { class: "mono" }, c.name),
        el("span", { class: "muted small" }, JSON.stringify(c.args)))))
    : el("p", { class: "muted" }, "No tools were needed.");
  const budget = el("div", { class: "budget", "aria-label": `${calls.length} of 5 tool calls used` },
    ...[0, 1, 2, 3, 4].map((i) => el("span", { class: i < calls.length ? "used" : "" })));
  return [verdict, el("div", { class: "two wide-left" }, left, el("aside", {}, el("h3", {}, "Tool trail"), trail, budget))];
}

function showResult(title, ...nodes) {
  const box = $("result");
  box.replaceChildren(el("h2", {}, title), ...nodes);
  box.hidden = false;
  box.scrollIntoView({ behavior: "smooth", block: "start" });
}

async function onPaste(event) {
  event.preventDefault();
  showError("");
  const text = $("paste").value;
  if (!text.trim()) return showError("Paste an error message, log lines or a webhook body first.");
  if (text.length > MAX_CHARS) return showError(`Please paste at most ${MAX_CHARS.toLocaleString()} characters.`);
  const button = $("paste-go");
  button.disabled = true;
  try {
    let mod;
    try { mod = await loadEngine(); } catch (err) {
      return showError(`The engine did not download (${err.message}). Check your connection and try again.`);
    }
    const started = performance.now();
    const out = JSON.parse(await mod.diagnose(text));
    if (out.error) return showError(out.error);
    const ms = Math.round(performance.now() - started);
    showResult("Diagnosis of your paste",
      ...diagnosisView(out.diagnosis, `Offline rules engine, in your browser · no model · ${ms} ms`),
      el("h3", {}, "What was diagnosed (masked)"), el("pre", { class: "code-block" }, out.masked));
  } catch (err) {
    showError("The engine could not run here. Try another browser, or run the desk locally.");
  } finally {
    button.disabled = false;
  }
}

function showCase(id) {
  const c = data.cases.find((x) => x.id === id);
  if (!c) return;
  const verdictTag = (cause) => cause === c.label ? el("span", { class: "tag good" }, "right") : el("span", { class: "tag bad" }, "missed");
  const fact = (dt, ...dd) => el("div", {}, el("dt", {}, dt), el("dd", {}, ...dd));
  const facts = el("div", { class: "facts" },
    fact("Correct answer (label)", label(c.label)),
    fact("Claude, recorded run 1", verdictTag(c.claude.root_cause), " ", label(c.claude.root_cause)),
    fact("Offline rules engine", verdictTag(c.offline.root_cause), " ", label(c.offline.root_cause)),
    fact("Case", `${c.lang.toUpperCase()} · ${c.tags.map((t) => t.replaceAll("_", " ")).join(", ") || "plain"} · ${c.has_delivery ? "has a stored delivery" : "no delivery id"}`));
  const sent = [el("h3", {}, "What the customer sent")];
  if (c.customer_message) sent.push(el("blockquote", {}, c.customer_message));
  if (c.pasted_text) sent.push(el("pre", { class: "code-block" }, c.pasted_text));
  const d = c.claude;
  const by = `Claude (recorded run 1, replayed) · ${(d.latency_ms / 1000).toFixed(1)} s · $${d.usage.cost_usd.toFixed(4)} when recorded`;
  showResult(`Benchmark incident ${c.id}`, facts, ...sent, ...diagnosisView(d, by));
  history.replaceState(null, "", `#case=${c.id}`);
}

async function init() {
  for (const [name, text] of Object.entries(SAMPLES)) {
    const b = el("button", { type: "button" }, name);
    b.addEventListener("click", () => { $("paste").value = text; $("paste").focus(); });
    $("samples").append(b, " ");
  }
  $("paste-form").addEventListener("submit", onPaste);
  try {
    data = await (await getFile("benchmark.json")).json();
  } catch (err) {
    return showError("The benchmark data did not load. Reload the page.");
  }
  const op = data.offline_pasted_only;
  $("offline-figures").textContent = `On the ${data.heldout_cases} held-out benchmark cases this engine scored ${pct(data.offline_accuracy)}; on the ${op.cases} held-out cases that are pasted text only, ${op.correct} of ${op.cases}. Your own text may do better or worse.`;
  $("claude-figures").textContent = `Claude (Haiku 5.5 triage + Sonnet 5.5 tool loop) scored ${pct(data.claude_mean_accuracy)} on the ${data.heldout_cases} held-out cases, the mean of 3 recorded runs (${pct(data.claude_accuracy_min)}–${pct(data.claude_accuracy_max)}). Run 1 is shown, misses included.`;
  const select = $("case");
  for (const c of data.cases) {
    const text = c.customer_message || c.pasted_text;
    select.append(el("option", { value: c.id }, `${c.id} · ${c.lang.toUpperCase()} · ${text.slice(0, 70)}${text.length > 70 ? "…" : ""}`));
  }
  $("case-form").addEventListener("submit", (e) => { e.preventDefault(); showCase(select.value); });
  const wanted = new URLSearchParams(location.hash.slice(1)).get("case");
  if (wanted && data.cases.some((c) => c.id === wanted)) { select.value = wanted; showCase(wanted); }
}

init();
