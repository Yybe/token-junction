// Two small things: forms that post JSON to our API, and the request form on the home page.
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
  if (form.dataset.confirm && !confirm(form.dataset.confirm)) return;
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

// An opened team stays open after a reload: its id is kept in the address.
document.addEventListener("toggle", ({target}) => {
  if (target.id && target.open) history.replaceState(null, "", `#${target.id}`);
}, true);
document.addEventListener("DOMContentLoaded", () => {
  const opened = location.hash && $(location.hash.slice(1));
  if (opened?.tagName === "DETAILS") opened.open = true;
  $("try")?.addEventListener("submit", (event) => { event.preventDefault(); tryIt(); });
  $("examples")?.closest("#try")?.addEventListener("click", ({target}) => {
    if (target.type !== "button") return;
    if (target.dataset.message) $("try").message.value = target.dataset.message;
    if (target.dataset.policy) $("try").policy.value = target.dataset.policy;
    tryIt(target.dataset);
  });
});

// --- The home page: a real request with a real test key ---
const TEAMS = {normal: {rpm: 30, budget_inr: 5, blocked_topics: ["politics"]}, broke: {budget_inr: 0}, hurried: {rpm: 1}};

async function testKey(kind) {
  if (!sessionStorage[kind]) {
    const response = await fetch("/api/eval/team", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({...TEAMS[kind], label: "visitor"})});
    if (!response.ok) throw new Error("no test key");
    sessionStorage[kind] = (await response.json()).api_key;
  }
  return sessionStorage[kind];
}

async function tryIt({down, team = "normal", times = 1} = {}) {
  const form = $("try"), buttons = form.querySelectorAll("button");
  buttons.forEach((button) => { button.disabled = true; }); // one request at a time
  $("result").scrollIntoView({block: "nearest", behavior: "smooth"});
  try {
    for (let i = 1; i <= times; i++) {
      $("answer").textContent = times > 1 ? `Sending request ${i} of ${times}…` : "Sending…";
      await send(await testKey(team), form, down);
    }
  } catch (error) { $("answer").textContent = `The request did not get through: ${error.message}. Send it again.`; }
  buttons.forEach((button) => { button.disabled = false; });
}

async function send(key, form, down) {
  const answer = $("answer"), headers = {"Content-Type": "application/json", Authorization: `Bearer ${key}`};
  if (down) headers["X-Tomato-Chaos"] = `fail-provider=${down}`;
  const response = await fetch("/v1/chat/completions", {method: "POST", headers, body: JSON.stringify(
    {model: form.policy.value, stream: true, max_tokens: 400, messages: [{role: "user", content: form.message.value}]})});
  if (response.status === 401) sessionStorage.clear(); // the key was revoked: the next try makes a new one

  let text = "", rest = "";
  if (!response.ok) text = `The app gets this error: ${(await response.json()).error.message}`;
  else {
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    for (let part = await reader.read(); !part.done; part = await reader.read()) {
      const lines = (rest + part.value).split("\n");
      rest = lines.pop();
      for (const line of lines.filter((l) => l.startsWith("data: {"))) {
        const event = JSON.parse(line.slice(6));
        text += event.error?.message ?? event.choices?.[0]?.delta?.content ?? "";
        if (text) answer.textContent = text;
      }
    }
  }
  answer.textContent = text;
  const id = response.headers.get("x-tomato-request-id");
  for (let i = 0; id && i < 40; i++) { // a background worker stores traces about a second after the answer
    const result = await fetch(`/traces/${id}/result`);
    if (result.ok) {
      $("route").innerHTML = await result.text(); // our own template, with everything escaped
      $("route").querySelector(".route").classList.add("draw");
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
}
