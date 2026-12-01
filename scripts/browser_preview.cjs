"use strict";

const { readFileSync, mkdirSync } = require("node:fs");
const { chromium } = require("playwright");

async function main() {
  const key = "TALENT_DEMO_PASSWORD=";
  const password = readFileSync(".env", "utf8").split(/\r?\n/).find(line => line.startsWith(key))?.slice(key.length);
  if (!password) throw new Error("Synthetic login has not been initialized.");
  const output = ".runtime/browser-preview";
  mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    page.setDefaultTimeout(12000);
    await page.goto("http://127.0.0.1:5173", { waitUntil: "domcontentloaded" });
    const login = page.getByRole("button", { name: "登录", exact: true });
    await login.waitFor();
    await page.screenshot({ path: output + "/01-login.png", fullPage: true });
    await page.locator('[name="username"]').fill("hr");
    await page.locator('[name="password"]').fill(password);
    await login.click();
    await page.getByRole("button", { name: "退出登录", exact: true }).waitFor();
    await page.getByRole("heading", { name: "招聘工作台", exact: true }).waitFor();
    await page.screenshot({ path: output + "/02-dashboard.png", fullPage: true });
    await page.getByRole("button", { name: "招聘岗位", exact: true }).click();
    await page.getByText("亚马逊美国站运营", { exact: true }).first().waitFor();
    await page.screenshot({ path: output + "/03-jobs.png", fullPage: true });
    console.log("PASS synthetic login, dashboard and seeded recruitment jobs");
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
