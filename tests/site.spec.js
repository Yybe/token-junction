// Clicks through the whole website like a visitor would. Needs the mock stack: ./dev.sh up, then ./dev.sh e2e
const {test, expect} = require("@playwright/test");

test.beforeEach(async ({page}, info) => {
  info.problems = [];
  page.on("pageerror", (error) => info.problems.push(error.message));
});
test.afterEach(async ({}, info) => expect(info.problems).toEqual([]));

const unique = (text) => `${text} (${Math.random().toString(36).slice(2, 8)})`;

async function send(page, message) {
  await page.getByLabel("Your message").fill(message);
  await page.getByRole("button", {name: "Send", exact: true}).click();
  await done(page);
}
const done = (page) => expect(page.locator("#route .draw")).toBeVisible({timeout: 15_000});
const stop = (page, name) => page.locator("#route .stops li", {hasText: name});

test("every page opens from the menu and fits a phone", async ({page}) => {
  await page.goto("/");
  for (const name of ["Dashboard", "Traces", "Refund agent", "Prompts", "Evals", "Experiments", "Try it"]) {
    await page.getByRole("navigation", {name: "Main"}).getByRole("link", {name}).click();
    await expect(page.getByRole("heading", {level: 1})).toBeVisible();
    await expect(page.locator('nav [aria-current="page"]')).toHaveText(name);
    await page.setViewportSize({width: 390, height: 844});
    expect(await page.evaluate(() => document.documentElement.scrollWidth), name).toBeLessThanOrEqual(390);
    await page.setViewportSize({width: 1280, height: 800});
  }
});

test("home: a request reaches a provider", async ({page}) => {
  await page.goto("/");
  await send(page, unique("why do trains whistle"));
  await expect(page.locator("#answer")).toContainText("You said: why do trains whistle");
  await expect(page.locator("#route .ends .ok")).toContainText("Mock-A");
  await expect(page.locator("#route .verdict")).toContainText("answered on the first try");
});

test("home: the route shown on arrival has a track for every provider", async ({page, request}) => {
  const {providers} = await (await request.get("/api/eval/providers")).json();
  await request.post("/agent/run", {data: {message: "Where is TOM-1001?"}});  // test teams are not shown on arrival
  await expect(async () => {
    await page.goto("/");
    await expect(page.locator("#route .ends li")).toHaveCount(providers.length, {timeout: 500});
  }).toPass({timeout: 10_000});
});

test("home: the same question twice comes from the cache", async ({page}) => {
  await page.goto("/");
  await page.getByLabel("Your message").fill(unique("why do trains whistle"));
  await page.getByRole("button", {name: "Ask the same thing twice"}).click();
  await expect(page.locator("#route .verdict")).toContainText("Answered from the cache", {timeout: 20_000});
  await expect(stop(page, "Cache")).toContainText("hit, answered here");
});

test("home: a provider that is down is red and another one answers", async ({page}) => {
  await page.goto("/");
  await page.getByLabel("Your message").fill(unique("hello"));
  await page.getByRole("button", {name: "Take Mock-A down"}).click();
  await done(page);
  await expect(page.locator("#route .ends .bad")).toContainText("Mock-A");
  await expect(page.locator("#route .ends .ok")).toContainText("Mock-B");
  await expect(page.locator("#route .verdict")).toContainText("so Mock-B");
});

test("home: personal data is removed, and refused requests stop at the right check", async ({page}) => {
  await page.goto("/");
  await page.getByRole("button", {name: "Leak a phone number"}).click();
  await expect(stop(page, "Redaction")).toContainText("removed [PAN], [PHONE]", {timeout: 15_000});
  await expect(page.locator("#answer")).not.toContainText("9876543210");
  for (const [button, check] of [["Ask about politics", "Topics"], ["Run out of budget", "Budget"], ["Send too fast", "Rate limit"]]) {
    await page.getByRole("button", {name: button}).click();
    await expect(page.locator("#route .stops .stop")).toContainText(check, {timeout: 20_000});
    await expect(page.locator("#route .ends .ok")).toHaveCount(0); // the topic check is not an answer
  }
  await page.getByRole("link", {name: "Open this trace"}).click();
  await expect(page.getByRole("heading", {level: 1})).toContainText("too many requests");
});

test("traces: filters, and an unknown page explains itself", async ({page}) => {
  await page.goto("/traces?tests=1");
  await page.getByRole("link", {name: "Refused"}).click();
  await expect(page).toHaveURL(/show=refused&tests=1/);
  await expect(page.locator(".traces .mini .end.ok")).toHaveCount(0);
  await page.goto("/no-such-page");
  await expect(page.getByRole("heading", {level: 1})).toHaveText("There is nothing here");
});

test("refund agent answers, shows its tools and links to its traces", async ({page}) => {
  await page.goto("/agent");
  await page.getByRole("button", {name: "Ask the agent"}).click();
  await expect(page.locator("#steps")).toContainText("get order", {timeout: 15_000});
  await expect(page.locator("#steps")).not.toContainText("9876543210");
  await page.waitForTimeout(1500); // the traces are stored in the background
  await page.getByRole("link", {name: "See the traces of this run"}).click();
  await expect(page.locator(".traces tr", {hasText: "refund-agent"})).not.toHaveCount(0);
});

test.describe("with a login", () => {
  test.use({httpCredentials: {username: "judge", password: "test-judge"}});

  test("teams: create, set a budget, add a route, revoke a key", async ({page}) => {
    const name = `e2e-${Date.now()}`;
    await page.goto("/teams");
    await page.getByLabel("Team name").fill(name);
    await page.getByRole("button", {name: "Create team and key"}).click();
    await expect(page.locator(".note pre")).toHaveText(/^tk-/);
    await page.reload();
    const team = page.locator("section", {has: page.getByRole("heading", {name})});
    await team.getByRole("heading", {name}).click();
    await team.getByLabel("Budget in ₹").fill("12.5");
    await team.getByLabel("Blocked topics").fill("politics, religion");
    await team.getByRole("button", {name: `Save ${name}`}).click();
    await expect(team).toContainText("of ₹12.5");
    await expect(team.getByLabel("Blocked topics")).toHaveValue("politics, religion");
    await team.getByLabel("Route name").fill("support-chat");
    await team.getByRole("button", {name: "Save route"}).click();
    await expect(team).toContainText("support-chat uses cheapest");
    page.once("dialog", (dialog) => dialog.accept());
    await team.getByRole("button", {name: "Revoke"}).click();
    await expect(team).toContainText("revoked");
  });

  test("prompts: save two versions and promote the second; bad input shows why", async ({page}) => {
    const name = `e2e-${Date.now()}`;
    const prompt = page.locator("section", {has: page.getByRole("heading", {name})});
    await page.goto("/prompts");
    for (const text of ["Be kind to {{who}}", "Be brief with {{who}}"]) {
      await page.getByText("Add a version").click();
      await page.getByLabel("Prompt name").fill(name);
      await page.getByLabel("Template").fill(text);
      await page.getByRole("button", {name: "Save version"}).click();
      await expect(prompt.locator("pre", {hasText: text})).toBeVisible();
    }
    await prompt.getByRole("button", {name: "Promote version 2"}).click();
    await expect(prompt.locator(".version", {hasText: "Version 2"})).toContainText("live");
    await page.goto("/teams");
    await page.getByLabel("Team name").fill("evals"); // exists already
    await page.getByRole("button", {name: "Create team and key"}).click();
    await expect(page.locator("output")).toHaveText("a team with this name exists");
  });

  test("evals: a run compares two versions on two models", async ({page}) => {
    await page.goto("/evals");
    await page.getByText("Start a run", {exact: true}).click();
    const run = page.locator("section", {hasText: /^Run \d+/}).first();
    const newest = async () => Number((await run.count()) && (await run.getByRole("heading").textContent()).match(/\d+/)[0]);
    const before = await newest();
    await page.getByRole("button", {name: "Start run"}).click();
    await expect.poll(newest).toBeGreaterThan(before); // not a run that was there already
    await expect(run.locator(".verdict")).toBeVisible({timeout: 40_000});
    await expect(run.locator("table").first().locator("tr", {hasText: "v2"})).not.toHaveCount(0);
  });
});
