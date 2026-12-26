// Two small things: forms that post JSON to our API, and the signal panel that draws the route of one request.
const $ = (id) => document.getElementById(id);
const el = (tag, text, className) => Object.assign(document.createElement(tag), {textContent: text ?? "", className: className ?? ""});

// --- Forms ---
// <form data-post="/api/..."> sends its fields as JSON. A name ending in [] collects a list.
function formData(form) {
  const data = {};
  for (const field of form.elements) {
    if (!field.name || (field.name.endsWith("[]") && field.type === "checkbox" && !field.checked)) continue;
    let value = field.value;
    if (field.type === "number") value = value === "" ? null : Number(value);
    if (field.type === "checkbox" && !field.name.endsWith("[]")) value = field.checked;
    if (!field.name.endsWith("[]")) { data[field.name] = value; continue; }
    const list = field.type === "text" ? value.split(",").map((part) => part.trim()).filter(Boolean) : [value];
    (data[field.name.slice(0, -2)] ??= []).push(...list);
  }
  return data;
}

document.addEventListener("submit", async (event) => {
  const form = event.target, url = form.getAttribute("data-post"); // not form.dataset: a field may be named "dataset"
  if (!url) return;
  event.preventDefault();
  const message = form.querySelector("output") ?? form.appendChild(el("output"));
  let response, result;
  try {
    response = await fetch(url, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(formData(form))});
    result = await response.json();
  } catch { message.textContent = "The server did not answer. Check your connection and try again."; return; }
  if (response.ok && !result.api_key) return location.reload();
  if (!response.ok) {
    const detail = result.detail;
    message.textContent = Array.isArray(detail) ? detail.map((d) => `${d.loc.at(-1)}: ${d.msg}`).join("; ") : detail;
    return;
  }
  const note = el("div", "New API key. Copy it now, it is not shown again.", "note");
  note.append(el("pre", result.api_key));
  form.after(note);
});

// --- The signal panel ---
const STOPS = [["key", "Key", "कुंजी"], ["limit", "Rate limit", "गति सीमा"], ["budget", "Budget", "बजट"],
               ["redact", "Redaction", "गोपनीयता"], ["topics", "Topics", "विषय"], ["cache", "Cache", "भंडार"]];
const STOPPED_AT = {rate_limit_exceeded: "limit", budget_exceeded: "budget", invalid_prompt: "redact",
                    invalid_json_schema: "redact", blocked_topic: "topics"};

// What each stop did, read from a stored trace.
function story(trace) {
  const removed = [...new Set((trace.request_text ?? "").match(/\[(PHONE|EMAIL|AADHAAR|PAN)\]/g) ?? [])];
  return {
    key: trace.team, limit: "under the limit", budget: "fits",
    redact: removed.length ? `removed ${removed.join(" ")}` : "nothing to remove", topics: "allowed",
    cache: trace.cache_hit ? "hit, answered here" : "miss",
    ...(STOPPED_AT[trace.error] && {[STOPPED_AT[trace.error]]: `stopped: ${trace.error.replaceAll("_", " ")}`}),
  };
}

function drawPanel(root, breakers, trace) {
  const details = trace ? story(trace) : {};
  const end = trace?.cache_hit ? "cache" : STOPPED_AT[trace?.error];
  const last = end ? STOPS.findIndex(([key]) => key === end) : STOPS.length;
  const stops = el("ol", "", "stops");
  STOPS.forEach(([key, name, hindi], i) => {
    const stop = el("li");
    stop.style.setProperty("--i", i);
    const sign = el("b", name);
    sign.append(Object.assign(el("span", hindi), {lang: "hi"}));
    stop.append(sign, el("span", "", "track"), el("p", !trace ? "" : i > last ? "not reached" : details[key]));
    if (trace && i <= last) requestAnimationFrame(() => requestAnimationFrame(() => stop.classList.add("lit")));
    if (key === end) stop.classList.add(trace.cache_hit ? "home" : "stopped");
    stops.append(stop);
  });

  const yard = el("div", "", "yard"), names = Object.keys(breakers), height = names.length * 98, mainY = 81;
  let answerY; // height of the line that answered
  let paths = "";
  names.forEach((name, i) => {
    const tries = (trace?.attempts ?? []).filter((attempt) => attempt.provider === name);
    const answered = tries.some((attempt) => attempt.status === 200), failed = !answered && tries.length > 0;
    const y = 98 * i + 42 + Math.max(0, 81 - height / 2), state = failed && tries.some((attempt) => attempt.status >= 500) ? "open" : breakers[name];
    if (answered) answerY = y;
    paths += `<path d="M0 ${mainY} C50 ${mainY} 40 ${y} 90 ${y}" class="${answered ? "on" : failed ? "bad" : ""}"/>`;
    const row = el("div", "", answered ? "lit" : failed ? "stopped" : ""), signal = el("span", "", `signal ${state}`);
    signal.title = `circuit breaker ${breakers[name]}`;
    signal.append(el("i"), el("i"), el("i"));
    const lines = tries.map((attempt) => `${attempt.model.split("/").pop()}: ` + (attempt.skipped
      ?? (attempt.status === 200 ? `${end ? "checked the topic" : "answered"} in ${attempt.ms} ms` : `${attempt.status}, ${attempt.error}`)));
    row.append(signal, el("strong", name[0].toUpperCase() + name.slice(1)),
               el("p", lines.length ? [...new Set(lines)].slice(-3).join("; ") : `breaker ${breakers[name]}`));
    yard.append(row);
  });
  yard.style.marginTop = `${Math.max(0, 81 - height / 2)}px`;
  const svg = (name) => { const node = document.createElementNS("http://www.w3.org/2000/svg", "svg"); node.setAttribute("class", name); return node; };
  const points = svg("points"), siding = svg(`siding${trace?.cache_hit ? " on" : ""}`), line = el("div", "", "line");
  siding.setAttribute("viewBox", "0 0 100 50");
  siding.setAttribute("preserveAspectRatio", "none");
  siding.innerHTML = `<path d="M100 0 C100 34 98 44 94 44 H0"/>`;
  line.append(stops, siding);
  points.setAttribute("height", Math.max(height, 162));
  points.setAttribute("aria-hidden", "true");
  points.innerHTML = paths; // numbers and fixed class names only
  root.className = "route";
  root.replaceChildren(line, points, yard);
  if (trace) runTrain(root, stops, siding, end ? stops.children[last] : null, trace.cache_hit, answerY);
}

// The train follows the lit route: to the provider that answered, back along the siding, or to the stop that refused.
function runTrain(root, stops, siding, stop, cached, answerY) {
  const box = root.getBoundingClientRect(), track = stops.querySelector(".track").getBoundingClientRect();
  if (!track.width || (!stop && answerY === undefined)) return; // narrow screens show a list without a track
  const y = track.top + track.height / 2 - box.top, right = stops.getBoundingClientRect().right - box.left;
  let path = `M0 ${y} H${right} C${right + 50} ${y} ${right + 40} ${answerY} ${right + 84} ${answerY}`;
  if (stop) path = `M0 ${y} H${stop.getBoundingClientRect().left - box.left + 70}`;
  if (cached) {
    const back = siding.getBoundingClientRect(), x = back.right - box.left, top = back.top - box.top;
    path = `M0 ${y} H${x} L${x} ${top} C${x} ${top + 34} ${x - 10} ${top + 44} ${x - 40} ${top + 44} H80`;
  }
  const train = el("div", "", "train");
  train.style.offsetPath = `path("${path}")`;
  root.append(train);
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  train.animate([{offsetDistance: "0%"}, {offsetDistance: "100%"}],
                {duration: still ? 0 : cached ? 2600 : 1600, easing: "cubic-bezier(.35, 0, .3, 1)", fill: "forwards"});
}

async function traceOf(id) {
  for (let i = 0; i < 40; i++) { // a background worker stores traces about a second after the answer
    const response = await fetch(`/api/traces/${id}`);
    if (response.ok) return response.json();
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
}

// --- The console on the home page: a real request with a real test key ---
async function testKey() {
  if (!sessionStorage.testKey) {
    const response = await fetch("/api/eval/team", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({rpm: 30, budget_inr: 5, blocked_topics: ["politics"]})});
    sessionStorage.testKey = (await response.json()).api_key;
  }
  return sessionStorage.testKey;
}

async function sendDemo(form, breakers) {
  const answer = $("answer"), facts = $("facts"), started = performance.now();
  answer.textContent = "On its way…";
  facts.replaceChildren();
  const headers = {"Content-Type": "application/json", Authorization: `Bearer ${await testKey()}`};
  if (form.down.value) headers["X-Tomato-Chaos"] = `fail-provider=${form.down.value}`;
  const response = await fetch("/v1/chat/completions", {method: "POST", headers, body: JSON.stringify(
    {model: form.policy.value, stream: true, max_tokens: 400, messages: [{role: "user", content: form.message.value}]})});
  if (response.status === 401) delete sessionStorage.testKey;

  let first, text = "", rest = "";
  if (!response.ok) text = (await response.json()).error.message;
  else {
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    for (let part = await reader.read(); !part.done; part = await reader.read()) {
      const lines = (rest + part.value).split("\n");
      rest = lines.pop();
      for (const line of lines.filter((l) => l.startsWith("data: {"))) {
        const event = JSON.parse(line.slice(6));
        const piece = event.error?.message ?? event.choices?.[0]?.delta?.content;
        if (piece) { first ??= performance.now() - started; text += piece; answer.textContent = text; }
      }
    }
  }
  answer.textContent = text;
  const id = response.headers.get("x-tomato-request-id"), trace = id && await traceOf(id);
  if (!trace) return;
  drawPanel($("panel"), breakers, trace);
  const fact = (name, value) => { const box = el("div"); box.append(el("dt", name), el("dd", value)); facts.append(box); };
  if (first) fact("First word after", `${Math.round(first)} ms`);
  fact("Gateway's own time", `${Math.round(trace.latency_ms - trace.provider_ms)} ms`);
  fact("Tokens", trace.prompt_tokens + trace.completion_tokens);
  fact("Cost", `₹${trace.cost_inr.toFixed(5)}`);
  const link = Object.assign(el("a", "Open the full trace"), {href: `/traces/${id}`});
  facts.append(link);
}
