import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { readFile } from "node:fs/promises"
import { createServer } from "node:net"
import { dirname, resolve } from "node:path"
import { setTimeout as sleep } from "node:timers/promises"
import { chromium, expect } from "@playwright/test"

// Run against a fresh standalone package; the screenshots/expected scores are local fixtures.
const [exeArg, fullArg, singleArg, expectedArg] = process.argv.slice(2)
const exe = resolve(exeArg)
const full = (await readFile(fullArg)).toString("base64")
const single = (await readFile(singleArg)).toString("base64")
const expected = JSON.parse(await readFile(expectedArg, "utf8"))
const qa = resolve(process.env.PLANE_ARENA_QA_DIR)
const port = await new Promise((done, reject) => {
  const server = createServer().once("error", reject).listen(0, "127.0.0.1", () => {
    const port = server.address().port
    server.close(() => done(port))
  })
})
const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !["PYTHONPATH", "PYTHONHOME", "PATH", "NO_PROXY"].includes(key.toUpperCase())))
Object.assign(env, {
  PATH: `${process.env.SystemRoot}\\System32;${process.env.SystemRoot}`,
  HTTPS_PROXY: "http://127.0.0.1:1",
  PLANE_ARENA_VERIFY_HIDDEN: "1",
  WEBVIEW2_USER_DATA_FOLDER: resolve(qa, `screenshot-score-webview-${process.pid}`),
  WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: `--remote-debugging-port=${port} --remote-debugging-address=127.0.0.1 --disable-backgrounding-occluded-windows`,
})
const child = spawn(exe, [], { env, cwd: dirname(exe), windowsHide: true, stdio: "ignore" })
const exited = new Promise(done => child.once("exit", done))
let startError
child.once("error", e => { startError = e })
let browser
try {
  const endpoint = `http://127.0.0.1:${port}`
  const deadline = Date.now() + 25000
  for (;;) {
    if (startError) throw startError
    if (child.exitCode !== null) throw Error(`Exited with ${child.exitCode}`)
    if ((await fetch(`${endpoint}/json/version`, { signal: AbortSignal.timeout(500) }).catch(() => null))?.ok) break
    if (Date.now() > deadline) throw Error("WebView2 startup timed out")
    await sleep(120)
  }
  browser = await chromium.connectOverCDP(endpoint)
  const page = await Promise.resolve(browser.contexts()[0].pages()[0] ?? browser.contexts()[0].waitForEvent("page"))
  const errors = []
  page.on("pageerror", e => errors.push(String(e)))
  const score = page.getByRole("region", { name: "位面得分" })
  const begin = page.getByRole("button", { name: "开始模拟" })
  const mode = page.getByLabel("模拟模式")
  await expect(page.getByRole("heading", { name: "位面胜负预判" })).toBeVisible({ timeout: 15000 })
  await mode.selectOption("score")
  await page.getByLabel("每局次数").fill("2")
  await page.getByRole("tab", { name: "截图导入" }).click()
  await page.getByRole("button", { name: "先核对" }).click()

  await expect(page.getByRole("button", { name: "打开截图" })).toBeEnabled()
  const drop = page.getByRole("region", { name: "拖入或粘贴截图" })
  await drop.evaluate((target, bytes) => {
    const data = new DataTransfer()
    data.items.add(new File([Uint8Array.from(atob(bytes), c => c.charCodeAt(0))], "selection.png", { type: "image/png" }))
    target.dispatchEvent(new DragEvent("drop", { dataTransfer: data, bubbles: true, cancelable: true }))
  }, full)
  await expect(page.getByRole("tab", { name: "第 3 局" })).toBeVisible({ timeout: 25000 })
  await expect(score).toHaveCount(0)
  await expect(begin).toBeEnabled()
  await begin.click()
  async function checkScore(label, expectedSamples) {
    await expect(score.getByRole("heading", { name: label })).toBeVisible({ timeout: 35000 })
    if (!await score.locator("details").evaluate(el => el.open)) await score.locator("summary").click()
    assert.deepEqual(await score.locator("tbody tr").allTextContents(), expectedSamples.map((v, i) => `${i + 1}${v.left}${v.right}`))
  }
  await checkScore("三局整场积分", expected.whole.samples)
  console.log("Whole match: drop event with screenshot → review → score table, 2/2 samples matched")

  await mode.selectOption("win")
  await page.getByRole("button", { name: "批量收集" }).click()
  await page.evaluate(bytes => {
    const data = new DataTransfer()
    data.items.add(new File([Uint8Array.from(atob(bytes), c => c.charCodeAt(0))], "single.png", { type: "image/png" }))
    window.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, cancelable: true }))
  }, single)
  const queue = page.getByRole("region", { name: "截图批量队列" })
  const row = queue.locator(".image-queue-row")
  await expect(row).toHaveAttribute("data-status", "ready", { timeout: 25000 })
  const batch = queue.getByRole("button", { name: "批量模拟" })
  await batch.click()
  await expect(row).toHaveAttribute("data-status", "done", { timeout: 35000 })
  await expect(score).toHaveCount(0)
  await mode.selectOption("score")
  await expect(row).toHaveAttribute("data-status", "ready")
  await batch.click()
  await checkScore("单局贡献分", expected.single.samples)
  await expect(row).toHaveAttribute("data-status", "done")
  assert.deepEqual(errors, [])
  console.log("Single game: pasted screenshot → win mode → score mode recalculates, 2/2 samples matched")
} finally {
  await browser?.close().catch(() => undefined)
  if (!startError && child.exitCode === null) child.kill()
  if (!startError) await exited
}
