// Clicks through the whole website like a visitor would. Needs the mock stack: ./dev.sh up, then ./dev.sh e2e
const {test, expect} = require("@playwright/test");

test.beforeEach(async ({page}, info) => {
  info.problems = [];
  page.on("pageerror", (error) => info.problems.push(error.message));
});
test.afterEach(async ({}, info) => expect(info.problems).toEqual([]));

const unique = (text) => `${text} (${Math.random().toString(36).slice(2, 8)})`;

async function send(page, message, down = "") {
  await page.getByLabel("Your message").fill(message);
  await page.getByLabel("Provider outage").selectOption(down);
  await page.getByRole("button", {name: "Send request"}).click();
  await expect(page.getByRole("link", {name: "Open the full trace"})).toBeVisible({timeout: 15_000});
}

test("every page opens from the menu and fits a phone", async ({page}) => {
  await page.goto("/");
  for (const name of ["Traces", "Refund agent", "Prompts", "Evals", "Shadow tests", "Panel"]) {
    await page.getByRole("navigation", {name: "Main"}).getByRole("link", {name}).click();
    await expect(page.getByRole("heading", {level: 1})).toBeVisible();
    await expect(page.locator('nav [aria-current="page"]')).toHaveText(name);
    await page.setViewportSize({width: 390, height: 844});
    expect(await page.evaluate(() => document.documentElement.scrollWidth), name).toBeLessThanOrEqual(390);
    await page.setViewportSize({width: 1280, height: 800});
  }
});

test("panel: a request reaches a provider, a repeat comes from the cache", async ({page}) => {
  await page.goto("/");
  const question = unique("why do trains whistle");
  await send(page, question);
  await expect(page.locator("#answer")).toContainText("You said: why do trains whistle");
  await expect(page.locator("#panel .yard .lit")).toContainText("Mock-a");
  await send(page, question);
  await expect(page.locator("#panel .home")).toContainText("hit, answered here");
});

test("panel: a cut provider line is red and another one answers", async ({page}) => {
  await page.goto("/");
  await send(page, unique("hello"), "mock-a");
  await expect(page.locator("#panel .yard .stopped")).toContainText("Mock-a");
  await expect(page.locator("#panel .yard .lit")).toContainText("Mock-b");
});

test("panel: personal data is removed and blocked topics stop the train", async ({page}) => {
  await page.goto("/");
  await page.getByRole("button", {name: "Leak a phone number"}).click();
  await expect(page.locator("#panel")).toContainText("removed [PHONE] [PAN]", {timeout: 15_000});
  await expect(page.locator("#answer")).not.toContainText("9876543210");
  await page.getByRole("button", {name: "Ask about politics"}).click();
  await expect(page.locator("#panel .stops .stopped")).toContainText("blocked topic", {timeout: 15_000});
  await page.getByRole("link", {name: "Open the full trace"}).click();
  await expect(page.getByRole("heading", {level: 1})).toHaveText("Stopped: blocked topic");
});

test("refund agent answers, shows its tools and links to its traces", async ({page}) => {
  await page.goto("/agent");
  await page.getByRole("button", {name: "Ask the agent"}).click();
  await expect(page.locator("#steps")).toContainText("get order", {timeout: 15_000});
  const tooWide = () => document.documentElement.scrollWidth > document.documentElement.clientWidth;
  expect(await page.evaluate(tooWide)).toBe(false);
  await page.waitForTimeout(1500); // the traces are stored in the background
  await page.getByRole("link", {name: "See the traces of this run"}).click();
  await expect(page.locator(".departures tr", {hasText: "refund-agent"})).not.toHaveCount(0);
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
    await team.getByLabel("Budget in ₹").fill("12.5");
    await team.getByLabel("Blocked topics").fill("politics, religion");
    await team.getByRole("button", {name: `Save ${name}`}).click();
    await expect(team).toContainText("of ₹12.5");
    await expect(team.getByLabel("Blocked topics")).toHaveValue("politics, religion");
    await team.getByLabel("Route name").fill("support-chat");
    await team.getByRole("button", {name: "Save route"}).click();
    await expect(team).toContainText("support-chat uses cheapest");
    await team.getByRole("button", {name: "Revoke"}).click();
    await expect(team).toContainText("revoked");
  });

  test("prompts: save two versions and promote the second; bad input shows why", async ({page}) => {
    const name = `e2e-${Date.now()}`;
    const prompt = page.locator("section", {has: page.getByRole("heading", {name})});
    await page.goto("/prompts");
    for (const text of ["Be kind to {{who}}", "Be brief with {{who}}"]) {
      await page.getByLabel("Prompt name").fill(name);
      await page.getByLabel("Template").fill(text);
      await page.getByRole("button", {name: "Save version"}).click();
      await expect(prompt.locator("pre", {hasText: text})).toBeVisible();
    }
    await prompt.getByRole("button", {name: "Promote version 2"}).click();
    await expect(prompt.locator("form", {hasText: "Version 2"})).toContainText("live");
    await page.goto("/teams");
    await page.getByLabel("Team name").fill("evals"); // exists already
    await page.getByRole("button", {name: "Create team and key"}).click();
    await expect(page.locator("output")).toHaveText("a team with this name exists");
  });

  test("evals: a run compares two versions on two models", async ({page}) => {
    await page.goto("/evals");
    const run = page.locator("section", {hasText: /^Run \d+/}).first();
    const newest = async () => Number((await run.count()) && (await run.getByRole("heading").textContent()).match(/\d+/)[0]);
    const before = await newest();
    await page.getByRole("button", {name: "Start run"}).click();
    await expect.poll(newest).toBeGreaterThan(before); // not a run that was there already
    await expect(run.getByRole("heading")).toContainText("done", {timeout: 40_000});
    await expect(run.locator("table").first().locator("tr", {hasText: "v2"})).not.toHaveCount(0);
  });
});
