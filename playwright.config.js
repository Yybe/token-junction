module.exports = {
  testDir: "tests", testMatch: "*.spec.js", timeout: 60_000, workers: 4, fullyParallel: true, reporter: "list",
  use: {baseURL: process.env.BASE_URL ?? "http://localhost:8090", screenshot: "only-on-failure"},
};
