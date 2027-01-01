"use strict";
// Text from discussions is untrusted: it only ever reaches the page as text nodes, never as HTML.

const $ = (id) => document.getElementById(id);
const STEPS = { focus: "Find more discussions", collect: "Find discussions", extract: "Extract quotes", cluster: "Group into ideas", validate: "Check payment evidence", review: "Review ideas" };
const LEVELS = { Strong: 3, Moderate: 2, Weak: 1, proven: 3, likely: 2, unproven: 0 };
const COLUMNS = [
  { key: "rank", name: "#", num: true, up: true },
  { key: "title", name: "Idea", up: true },
  { key: "score", name: "Score" },
  { key: "discussions", name: "Independent discussions", num: true },
  { key: "validation", name: "Validation" },
  { key: "payment", name: "Payment" },
  { key: "buyer", name: "Buyer", up: true },
];

let state = null, results = null, selected = null;
let sort = { key: "rank", up: true };
let resultsKey = "", detailRequest = 0, weightsTimer = 0, weightsRequest = 0;

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined));
  return el;
}
const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
const label = (s) => cap(s.replaceAll("_", " ")).replace("Mvp", "MVP");
const plural = (n, one, many = one + "s") => `${n.toLocaleString()} ${n === 1 ? one : many}`;

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json", "X-Demand-Radar": "1" }, body: JSON.stringify(body),
  };
  let reply;
  try { reply = await fetch(path, options); }
  catch { throw new Error("Demand Radar is not running. Open it again, then reload this page."); }
  const data = await reply.json();
  if (!reply.ok) throw new Error(data.error || "Something went wrong.");
  return data;
}
function problem(error) {
  $("problem").textContent = error ? error.message : "";
  $("problem").hidden = !error;
}

// --- state of the current or last run ---

function missing(setup) {
  const list = [];
  if (!setup.claude) list.push("Claude Code was not found on this computer. Install it and sign in.");
  if (!setup.reddit_configured) list.push("Reddit is not configured. Add an [mcp.reddit] section to demandradar.toml.");
  if (!setup.command_found) list.push(setup.command === "npx"
    ? "Node.js is not installed. Install it from nodejs.org, then close and reopen Demand Radar."
    : `The program "${setup.command}" was not found.`);
  if (!setup.key_set) list.push("Your Reddit API key is not set.");
  return list;
}

function message(job, run) {
  if (job.error) return job.error;
  if (job.running) return job.stopping ? "Stopping after the current step. This can take a few minutes if Claude is mid-answer." : "";
  if (job.stopped) return "Stopped. Everything found so far is saved, and you can continue later.";
  if (job.complete) return job.idea ? `Finished. ${job.lines.at(-1)}` : "Finished.";
  if (run && run.only_comments) return "Your results are ready. Only some hidden comments could not be loaded. Continue tries again, a few times at most.";
  return run && run.unfinished.length ? "Some work was not finished, because something failed or the app was closed. Continue to pick it up again." : "";
}

function renderState() {
  const { job, run, setup, counts } = state;
  const running = Boolean(job && job.running);
  const unfinished = Boolean(!running && run && run.unfinished.length);
  $("status").textContent = running ? (job.stopping ? "Stopping…" : "Researching…") : unfinished ? (run.only_comments ? "Ready, some comments missing" : "Last run not finished") : "Ready";
  $("new").hidden = running;
  $("stop").hidden = !running;
  $("stop").disabled = running && job.stopping;
  $("continue").hidden = !unfinished;
  $("download").hidden = $("download-pdf").hidden = !counts.ideas;

  const list = missing(setup);
  $("setup").hidden = !list.length;
  $("setup-list").replaceChildren(...list.map((text) => h("li", {}, text)));
  $("key-form").hidden = setup.key_set;

  $("progress").hidden = !job;
  if (job) {
    const current = run && run.id === job.run_id ? run.stages : [];
    const firstPending = current.findIndex((s) => s.status === "pending");
    $("progress-title").textContent = running ? "Research in progress" : "Last run";
    $("steps").hidden = !running && job.complete;
    $("steps").replaceChildren(...current.map((s, i) => {
      const now = running && i === firstPending;
      const text = now ? "Working" : { done: "Done", failed: "Not finished", pending: running ? "Waiting" : "Not started" }[s.status];
      return h("li", { class: now ? "now" : s.status, "aria-current": now ? "step" : null }, STEPS[s.name] || s.name, h("span", {}, text));
    }));
    const u = job.usage;
    $("usage").textContent = `${u.calls}${u.max_calls ? " of " + u.max_calls : ""} Reddit calls, `
      + `${plural(u.input_tokens + u.output_tokens, "Claude token")}`;
    const text = message(job, run);
    $("job-message").textContent = text || (current.length ? "" : job.lines.at(-1) || "Starting…");
    $("job-message").className = job.error ? "error" : "";
    $("log").replaceChildren(...job.lines.map((line) => h("li", {}, line)));
  }

  updateResearch();
  $("empty").hidden = counts.ideas > 0 || running;
  $("results").hidden = !counts.ideas;
  $("stats").hidden = !counts.discussions;
  renderStats();
}

function renderStats() {
  const ideas = results ? results.ideas : [];
  const validated = ideas.filter((i) => i.validation !== "Weak").length;
  const proven = ideas.filter((i) => i.payment === "proven").length;
  const { counts } = state;
  $("stats").replaceChildren(...[
    ["Discussions read", counts.discussions], ["Verified quotes", counts.quotes], ["Ideas", counts.ideas],
    ["With validated demand", validated], ["With proven payment", proven],
  ].map(([name, n]) => h("div", {}, h("dt", {}, name), h("dd", {}, n.toLocaleString()))));
}

function renderCoverage() {
  const c = results && results.coverage;
  $("coverage").hidden = !c || !c.partly.length;
  if ($("coverage").hidden) return;
  $("coverage-title").textContent = `Read ${c.read.toLocaleString()} of ${c.total.toLocaleString()} comments. ${plural(c.partly.length, "discussion")} incomplete`;
  $("coverage-list").replaceChildren(...c.partly.map((d) => h("li", {}, `Read ${d.read} of ${d.total}: `,
    d.url ? h("a", { href: d.url, target: "_blank", rel: "noopener noreferrer" }, d.title) : d.title,
    ` (${d.where})` + (d.hidden ? `. At least ${plural(d.hidden, "hidden comment")} could not be loaded.` : ""))));
}

// --- ranked ideas ---

const level = (name) => h("span", { class: "level" },
  h("span", { class: "dots", "aria-hidden": "true" }, "●".repeat(LEVELS[name]) + "○".repeat(3 - LEVELS[name])), cap(name));
const meter = (value) => {
  const fill = h("i");
  fill.style.width = `${Math.max(0, Math.min(100, value))}%`;
  return h("span", { class: "meter", "aria-hidden": "true" }, fill);
};
const scoreText = (i) => `${i.score}${i.provisional ? "*" : ""}`;

function visible() {
  const text = $("f-text").value.trim().toLowerCase();
  const by = (id) => $(id).value;
  const rows = results.ideas.map((i, n) => ({ ...i, rank: n + 1 })).filter((i) =>
    (!text || `${i.title} ${i.problem}`.toLowerCase().includes(text))
    && (!by("f-validation") || i.validation === by("f-validation"))
    && (!by("f-payment") || i.payment === by("f-payment"))
    && (!by("f-buyer") || (i.buyer || "none") === by("f-buyer")));
  const value = (i) => ["validation", "payment"].includes(sort.key) ? LEVELS[i[sort.key]] : i[sort.key] ?? "~";
  return rows.sort((a, b) => {
    const x = value(a), y = value(b);
    const order = typeof x === "string" ? x.localeCompare(y) : x - y;
    return (sort.up ? order : -order) || a.rank - b.rank;
  });
}

function renderTable() {
  if (!results) return;
  $("head").replaceChildren(...COLUMNS.map((c) => {
    const on = sort.key === c.key;
    return h("th", { class: c.num ? "num" : null, scope: "col", "aria-sort": on ? (sort.up ? "ascending" : "descending") : null },
      h("button", { type: "button", "data-sort": c.key, onclick: () => {
        sort = { key: c.key, up: on ? !sort.up : Boolean(c.up) };
        renderTable();
        document.querySelector(`[data-sort="${c.key}"]`).focus();
      } }, c.name + (on ? (sort.up ? " ↑" : " ↓") : "")));
  }));
  const rows = visible();
  $("rows").replaceChildren(...rows.map((i) => h("tr", { class: i.id === selected ? "on" : null, onclick: () => open(i.id) },
    h("td", { class: "num" }, String(i.rank)),
    h("td", { class: "idea" }, h("button", { type: "button", "data-idea": i.id, "aria-expanded": String(i.id === selected) }, i.title), h("p", {}, i.problem)),
    h("td", { class: "score" }, scoreText(i), meter(i.score)),
    h("td", { class: "num" }, String(i.discussions)),
    h("td", {}, level(i.validation)),
    h("td", {}, level(i.payment)),
    h("td", {}, i.buyer ? cap(i.buyer) : "Unclear"))));
  if (!rows.length) $("rows").append(h("tr", {}, h("td", { class: "none", colspan: COLUMNS.length }, "No ideas match these filters.")));
  $("shown").textContent = rows.length === results.ideas.length ? plural(rows.length, "idea") : `${rows.length} of ${plural(results.ideas.length, "idea")}`;
  $("provisional").hidden = !rows.some((i) => i.provisional);
}

function renderSliders() {
  $("sliders").replaceChildren(...Object.entries(results.weights).map(([name, value]) => {
    const out = h("output", {}, String(value));
    const input = h("input", { type: "range", min: name === "repeated_demand" ? 1 : 0, max: results.max_weight, step: 1, value, name });
    input.addEventListener("input", () => { out.textContent = input.value; saveWeightsSoon(); });
    return h("label", {}, label(name), out, input);
  }));
}
function saveWeightsSoon() {
  clearTimeout(weightsTimer);
  weightsTimer = setTimeout(() => {
    const weights = Object.fromEntries([...$("sliders").querySelectorAll("input")].map((i) => [i.name, Number(i.value)]));
    saveWeights(weights);
  }, 150);
}
async function saveWeights(weights) {
  const request = ++weightsRequest;
  try {
    const data = await api("/api/weights", { weights });
    if (request !== weightsRequest) return;      // a newer change is on its way
    results = data;
    problem(null);
    if (!weights) renderSliders();
    renderTable();
    if (selected) loadDetail();
  } catch (error) { problem(error); }
}

async function loadResults() {
  const first = !results;
  const before = weightsRequest;
  const data = await api("/api/results");
  if (before !== weightsRequest) return;
  results = data;
  if (first) renderSliders();
  if (selected && !results.ideas.some((i) => i.id === selected)) close();
  renderTable();
  renderStats();
  renderCoverage();
  if (selected) loadDetail();
}

// --- one idea ---

function quotes(title, list, empty) {
  if (!list.length && !empty) return null;
  return h("section", {}, h("h3", {}, title + (list.length ? ` (${list.length})` : "")),
    list.length ? h("ul", { class: "quotes" }, list.map((q) => h("li", { id: `q-${q.claim_id}`, tabindex: "-1" },
      h("blockquote", {}, `“${q.text}”`),
      h("p", {}, cap(q.notes.join(", ")) + ". ",
        q.url ? h("a", { href: q.url, target: "_blank", rel: "noopener noreferrer" }, q.where) : q.where,
        q.date ? `, ${q.date}` : "")))) : h("p", { class: "hint" }, empty));
}

function cite(id, n) {
  return h("button", { type: "button", class: "cite", "aria-label": `Show quote ${n + 1} for this point`, onclick: () => {
    const quote = $(`q-${id}`);
    if (quote) { quote.focus({ preventScroll: true }); quote.scrollIntoView({ block: "center" }); }
  } }, `quote ${n + 1}`);
}
function argument(title, side) {
  return h("div", {}, h("h3", {}, title), h("p", {}, side.verdict),
    h("ul", {}, side.points.map((p) => h("li", {}, p.text, " ", p.claim_ids.map(cite)))));
}
function review(i) {
  if (!i.review) return h("p", { class: "hint" }, "Not reviewed yet. Each run reviews the ideas with the best evidence.");
  const { advocate, skeptic } = i.review;
  return h("section", {}, h("div", { class: "sides" }, advocate ? argument("The case for", advocate) : null, skeptic ? argument("The case against", skeptic) : null),
    h("p", { class: "hint" }, "Written by Claude from the quotes below." + (i.unsettled ? " Its repeated scores differed a lot on at least one criterion, so treat this score with care." : "")));
}

function brief(i) {
  const b = i.brief;
  if (!b) return null;
  const said = (part) => [part.text, " ", part.claims.map(cite)];
  const row = (title, ...content) => [h("dt", {}, title), h("dd", {}, ...content)];
  return h("section", { class: "brief" }, h("h3", {}, "One-page brief"),
    b.current ? null : h("p", { class: "hint" }, "The evidence or the review has changed since this was written. Update it to include that."),
    h("dl", {},
      row("Problem", said(b.problem)), row("Who has it", said(b.who)),
      b.competitors.length ? row("Existing tools", h("ul", {}, b.competitors.map((c) => h("li", {}, h("strong", {}, `${c.name}: `), said(c))))) : null,
      row("First version", h("ol", {}, b.first_version.map((f) => h("li", {}, said(f))))),
      b.leave_out.length ? row("Leave out at first", h("ul", {}, b.leave_out.map((x) => h("li", {}, x)))) : null,
      row("Biggest risk", said(b.risk)),
      row("Test whether people will pay", b.payment_test.steps), row("Build it if", b.payment_test.pass_mark)),
    h("button", { type: "button", id: "brief-pdf", onclick: (event) => downloadPdf(event.currentTarget, "/api/brief.pdf", { idea: i.id }, `demand-radar-brief-${i.id}.pdf`) }, "Download brief as PDF"),
    h("p", { class: "hint" }, `Written by Claude on ${b.created}. The first version, the test and its pass mark are suggestions, not findings.`));
}

// Merging asks once more in the page itself, since it changes the list of ideas.
function mergePart(i) {
  const others = results.ideas.filter((x) => x.id !== i.id);
  const choice = h("select", { id: "merge-with", "aria-label": "Idea to merge into this one" },
    h("option", { value: "" }, "Choose an idea…"), others.map((x) => h("option", { value: x.id }, x.title)));
  const ask = h("button", { type: "button", id: "merge", disabled: true }, "Merge into this idea");
  const sure = h("div", { class: "sure", role: "group", "aria-label": "Confirm the merge", hidden: true });
  const reset = () => { sure.hidden = true; ask.hidden = false; ask.disabled = !choice.value || jobRunning(); };
  choice.addEventListener("input", reset);
  ask.addEventListener("click", () => {
    const other = others.find((x) => x.id === Number(choice.value));
    const go = h("button", { type: "button", class: "primary", id: "merge-go", onclick: () => changeIdeas("/api/merge", { keep: i.id, drop: other.id }) }, "Merge");
    sure.replaceChildren(h("p", {}, `“${other.title}” will become part of “${i.title}”, which keeps its name. All its quotes move here. Its own review and brief are deleted. You can undo the merge, but not get those two back.`),
      h("div", { class: "row" }, go, h("button", { type: "button", onclick: () => { reset(); ask.focus(); } }, "Cancel")));
    sure.hidden = false;
    ask.hidden = true;
    go.focus();
  });
  return h("details", { class: "merge", open: i.merged.length > 0 }, h("summary", {}, "Merge with another idea"),
    i.merged.length ? h("p", {}, `Includes ${i.merged.map((t) => `“${t}”`).join(", ")}. `,
      h("button", { type: "button", id: "unmerge", onclick: () => changeIdeas("/api/unmerge", { keep: i.id }) }, i.merged.length > 1 ? "Undo the last merge" : "Undo the merge")) : null,
    h("p", { class: "hint" }, "If another idea is about the same thing, add its quotes to this one. Uses no Claude or Reddit calls."),
    h("div", { class: "row" }, choice, ask), sure);
}
async function changeIdeas(path, body) {
  try {
    results = await api(path, body);
    problem(null);
    renderTable();
    renderStats();
    await loadDetail();
    $("detail").focus({ preventScroll: true });
  } catch (error) { problem(error); }
}
const jobRunning = () => Boolean(state.job && state.job.running);

function updateResearch() {
  const button = $("research");
  if (!button) return;
  const running = jobRunning(), list = missing(state.setup);
  const again = $("review-again");
  if (again) again.disabled = running || !state.setup.claude;
  $("merge").disabled = running || !$("merge-with").value;
  for (const id of ["merge-go", "unmerge"]) if ($(id)) $(id).disabled = running;
  const write = $("write-brief");
  if (write) {
    write.disabled = running || !state.setup.claude;
    $("brief-hint").textContent = "Problem, evidence, competitors, first version, biggest risk and a cheap payment test. Uses 1 or 2 Claude calls and no Reddit calls.";
  }
  const e = state.effort, reads = e.focus_queries + e.focus_reads;
  button.disabled = running || list.length > 0;
  $("research-hint").textContent = running ? "Wait until the current research has finished." : list.length ? list.join(" ")
    : `Searches Reddit for more people with this problem, then reviews the idea again. Uses up to about ${reads} Reddit calls, plus $${HIDDEN_PRICE.toFixed(2)} for each discussion with hidden replies, and about 25 Claude calls.`;
}

function renderDetail(i) {
  const nothing = (i.payment_search ? `None found after ${i.payment_search}.` : "None found, and not searched for specifically yet.")
    + " That is not proof that people will not pay.";
  $("detail").replaceChildren(...[
    h("header", {}, h("h2", {}, i.title), h("button", { type: "button", onclick: close }, "Close")),
    h("p", {}, i.problem || "No description."),
    h("div", { class: "research" }, h("button", { type: "button", id: "research", onclick: () => act("/api/start", { mode: "idea", idea: i.id }) }, "Research this idea"),
      h("p", { class: "hint", id: "research-hint" }),
      i.review_current ? null : [h("button", { type: "button", id: "review-again", onclick: () => act("/api/start", { mode: "review", idea: i.id }) }, i.review ? "Review again" : "Review this idea"),
        h("p", { class: "hint" }, `${i.review ? "The evidence has changed since the last review. " : ""}Claude argues for and against the idea, then scores it. Uses about ${state.effort.calls_per_review} Claude calls and no Reddit calls.`)],
      i.brief && i.brief.current ? null : [h("button", { type: "button", id: "write-brief", onclick: () => act("/api/start", { mode: "brief", idea: i.id }) }, i.brief ? "Update the brief" : "Write a one-page brief"),
        h("p", { class: "hint", id: "brief-hint" })]),
    mergePart(i),
    h("dl", { class: "facts" },
      h("dt", {}, "Score"), h("dd", {}, `${i.score} of 100${i.provisional ? " (provisional)" : ""}`),
      h("dt", {}, "Validation"), h("dd", {}, level(i.validation)),
      h("dt", {}, "Payment"), h("dd", {}, level(i.payment)),
      h("dt", {}, "Buyer"), h("dd", {}, i.buyer ? cap(i.buyer) : "Unclear"),
      h("dt", {}, "Independence"), h("dd", {}, `${plural(i.discussions, "independent discussion")}, from ${plural(i.threads, "thread")} and ${plural(i.authors, "known author")}`)),
    brief(i),
    review(i),
    h("section", {}, h("h3", {}, "How the score is made"), h("div", { class: "criteria" }, i.criteria.map((c) => h("div", {},
      h("div", { class: "row" }, h("span", {}, label(c.name)), h("span", { class: "hint" }, `${c.value === null ? "No value" : c.value}, weight ${c.weight}`)),
      c.value === null ? null : meter(c.value), h("p", { class: "hint" }, cap(c.basis)))))),
    quotes("Demand", i.evidence.demand, "None beyond the payment evidence below."),
    quotes("Payment evidence", i.evidence.payment, nothing),
    i.evidence.payment.length && i.payment_search ? h("p", { class: "hint" }, `Checked with ${i.payment_search}.`) : "",
    quotes("Existing tools mentioned", i.evidence.tools),
    quotes("Evidence against", i.evidence.against, "None found."),
  ].filter(Boolean));                            // a part that does not apply is null, which would show as text
  updateResearch();
}

async function loadDetail() {
  const request = ++detailRequest;
  try {
    const data = await api(`/api/idea?id=${selected}`);
    if (request === detailRequest && selected === data.id) renderDetail(data);
  } catch (error) { if (request === detailRequest) problem(error); }
}
async function open(id) {
  if (id === selected) { close(); return; }
  selected = id;
  renderTable();
  await loadDetail();
  if (selected !== id) return;
  $("detail").hidden = false;
  $("split").classList.add("open");
  $("detail").scrollTop = 0;
  $("detail").focus({ preventScroll: true });
  if (matchMedia("(max-width: 1079px)").matches) $("detail").scrollIntoView({ block: "start" });
}
function close() {
  const id = selected;
  selected = null;
  detailRequest++;
  $("detail").hidden = true;
  $("split").classList.remove("open");
  renderTable();
  document.querySelector(`[data-idea="${id}"]`)?.focus();
}

// --- actions ---

async function act(path, body) {
  try { state = await api(path, body); problem(null); renderState(); }
  catch (error) { problem(error); }
}

function openDialog() {
  for (const [name, value] of Object.entries(state.limits)) $(`l-${name}`).value = value ?? "";
  $("start-form").elements.where.value = "search";
  $("refresh").checked = false;
  updateDialog();
  $("dialog").showModal();
}
// About 1 in 17 discussions of the first real run had hidden replies; 1 in 10 leaves some room.
const HIDDEN_SHARE = 0.1, HIDDEN_PRICE = 0.02;
const expansions = (threads, ideas) => Math.ceil((threads + ideas * state.effort.reads_per_idea) * HIDDEN_SHARE);
function estimate(threads, ideas) {
  const e = state.effort;
  const rounds = e.max_rounds || Math.ceil(threads / e.reads_per_round) + 2;
  return Math.max(1, rounds - 1) * e.queries_per_round + threads + ideas * (e.queries_per_idea + e.reads_per_idea);
}
function updateDialog() {
  const search = $("start-form").elements.where.value === "search";
  $("limits").hidden = !search;
  $("limits").disabled = !search;
  const blockers = search ? missing(state.setup) : missing({ ...state.setup, reddit_configured: true, command_found: true, key_set: true });
  if (!search && !state.counts.discussions) blockers.push("There are no stored discussions yet.");
  const [threads, ideas] = ["max_threads", "max_ideas"].map((n) => Number($(`l-${n}`).value));
  const reviews = Number($("l-max_reviews").value);
  $("review-estimate").textContent = reviews > 0
    ? `Claude argues for and against each idea, then scores it. ${plural(reviews, "review")} take up to about ${reviews * state.effort.calls_per_review} Claude calls. Finished reviews are not repeated unless the evidence changes.` : "No ideas will be reviewed.";
  $("estimate").textContent = search && threads > 0 && ideas >= 0
    ? `Uses up to about ${estimate(threads, ideas)} Reddit calls, plus roughly ${expansions(threads, ideas)} to load hidden replies, at about $${HIDDEN_PRICE.toFixed(2)} each ($${(expansions(threads, ideas) * HIDDEN_PRICE).toFixed(2)}). The run finishes in one go unless you stop it or something fails.` : "";
  $("dialog-error").textContent = blockers.join(" ");
  $("go").disabled = blockers.length > 0;
}
async function start(event) {
  event.preventDefault();
  const search = $("start-form").elements.where.value === "search";
  const body = { mode: "run", collect: search, refresh: search && $("refresh").checked };
  body.limits = Object.fromEntries((search ? Object.keys(state.limits) : ["max_reviews"]).map((n) => [n, Number($(`l-${n}`).value)]));
  $("go").disabled = true;
  try {
    state = await api("/api/start", body);
    problem(null);
    $("dialog").close();
    renderState();
  } catch (error) { $("dialog-error").textContent = error.message; }
  finally { $("go").disabled = false; }
}
async function download(path, options, name) {
  try {
    const reply = await fetch(path, options);
    if (!reply.ok) throw new Error((await reply.json()).error);
    const url = URL.createObjectURL(await reply.blob());
    h("a", { href: url, download: name }).click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (error) { problem(error); }
}

async function downloadPdf(button, path, body, name) {
  const text = button.textContent;
  button.disabled = true;
  button.textContent = "Making PDF…";
  await download(path, { method: "POST", headers: { "Content-Type": "application/json", "X-Demand-Radar": "1" }, body: JSON.stringify(body) }, name);
  button.disabled = false;
  button.textContent = text;
}

async function poll() {
  try {
    const wasBroken = !$("problem").hidden && !state;
    state = await api("/api/state");
    if (wasBroken) problem(null);
    renderState();
    const key = JSON.stringify([state.counts, state.job && state.job.running]);
    if (key !== resultsKey) { await loadResults(); resultsKey = key; }
  } catch (error) { problem(error); if (!results) state = null; }
  setTimeout(poll, state && state.job && state.job.running ? 1500 : 5000);
}

document.addEventListener("DOMContentLoaded", () => {
  $("new").addEventListener("click", openDialog);
  $("cancel").addEventListener("click", () => $("dialog").close());
  $("start-form").addEventListener("submit", start);
  $("start-form").addEventListener("input", updateDialog);
  $("continue").addEventListener("click", () => act("/api/start", { mode: "resume" }));
  $("stop").addEventListener("click", () => act("/api/stop", {}));
  $("download").addEventListener("click", () => download("/api/report", {}, "demand-radar-report.md"));
  $("download-pdf").addEventListener("click", (event) => downloadPdf(event.currentTarget, "/api/report.pdf", {}, "demand-radar-report.pdf"));
  $("key-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const key = $("key").value;
    $("key").value = "";
    await act("/api/key", { key });
  });
  $("filters").addEventListener("input", renderTable);
  $("filters").addEventListener("submit", (event) => event.preventDefault());
  $("weights").addEventListener("submit", (event) => event.preventDefault());
  $("toggle-weights").addEventListener("click", () => {
    const show = $("weights").hidden;
    $("weights").hidden = !show;
    $("toggle-weights").setAttribute("aria-expanded", String(show));
  });
  $("reset-weights").addEventListener("click", () => { clearTimeout(weightsTimer); saveWeights(null); });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && selected && !$("dialog").open) close(); });
  poll();
});
