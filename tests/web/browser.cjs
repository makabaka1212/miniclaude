// 可选的浏览器回归。仅连接本机临时 TLS 代理，不读取模型配置。
const assert = require("node:assert/strict");
const { execFileSync, spawn } = require("node:child_process");
const { once } = require("node:events");
const fs = require("node:fs");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const tls = require("node:tls");
const { chromium } = require("playwright");

const host = "127.0.0.1";
const domain = "mini.example.test";
const python = process.env.PYTHON || "python";
const serverCode = `
import asyncio, os, socket, sys, uvicorn
from pathlib import Path
from mini_claude.web.app import create_app

# 在网关和内部 RPC 都开始监听后通知测试浏览器
async def serve(app, web):
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    task = asyncio.create_task(server.serve(sockets=[web]))
    while not server.started:
        if task.done():
            await task
            raise RuntimeError("gateway unavailable")
        await asyncio.sleep(0.02)
    print(web.getsockname()[1], flush=True)
    await task

with socket.socket() as rpc, socket.socket() as web:
    rpc.bind(("127.0.0.1", 0))
    web.bind(("127.0.0.1", 0))
    port = rpc.getsockname()[1]
    rpc.close()
    executor = None
    if os.getenv("MINI_TEST_SANDBOX")=="1":
        from deploy.sandbox_service import Broker, Limits
        executor = Broker(Limits())
    app = create_app(Path(sys.argv[1]), origin=sys.argv[2], mode="mock", port=port, delay=0.035, executor=executor)
    asyncio.run(serve(app, web))
`;

// 只在本次测试的临时目录创建证书和数据库。
async function main() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "mini-browser-"));
  const key = path.join(root, "key.pem");
  const cert = path.join(root, "cert.pem");
  let browser, gateway, proxy;
  const connections = new Set();
  try {
    const config = path.join(root, "openssl.cnf");
    fs.writeFileSync(config, "[req]\ndistinguished_name=dn\n[dn]\n");
    execFileSync(
      "openssl",
      [
        "req",
        "-config",
        config,
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "1",
        "-subj",
        "/CN=" + domain,
        "-addext",
        "subjectAltName=DNS:" + domain,
        "-keyout",
        key,
        "-out",
        cert,
      ],
      { windowsHide: true, stdio: "pipe" },
    );
    let upstream;
    let restarting = false;
    proxy = tls.createServer(
      { key: fs.readFileSync(key), cert: fs.readFileSync(cert) },
      (socket) => {
        const target = net.connect(upstream, host);
        connections.add(socket);
        socket.once("close", () => {
          connections.delete(socket);
          // 浏览器侧仍强制断线。给上游发送 FIN，避免 Windows 上关闭时再次重置连接。
          target.end();
          target.setTimeout(2000, () => target.destroy());
        });
        socket.on("error", () => socket.destroy());
        target.on("error", (error) => {
          if (
            error.code !== "ECONNRESET" &&
            !(restarting && error.code === "ECONNREFUSED")
          )
            console.error(error.message);
          socket.destroy();
        });
        socket.pipe(target).pipe(socket);
      },
    );
    proxy.listen(0, host);
    await once(proxy, "listening");
    const origin = "https://" + domain + ":" + proxy.address().port;
    async function launch() {
      gateway = spawn(python, ["-X", "utf8", "-c", serverCode, root, origin], {
        windowsHide: true,
        env: { ...process.env, MINI_WEB_MAX_CONCURRENT_RUNS: "1" },
        stdio: ["ignore", "pipe", "inherit"],
      });
      const [port] = await Promise.race([
        once(gateway.stdout, "data"),
        once(gateway, "exit").then(() => {
          throw Error("gateway startup failed");
        }),
      ]);
      upstream = Number(port.toString().trim());
    }
    await launch();
    browser = await chromium.launch({
      executablePath: process.env.CHROMIUM_PATH || undefined,
      args: [
        "--no-proxy-server",
        "--host-resolver-rules=MAP " + domain + " " + host,
      ],
    });
    const pages = await Promise.all(
      [1, 2].map(async () => {
        const context = await browser.newContext({ ignoreHTTPSErrors: true });
        const page = await context.newPage();
        page.setDefaultTimeout(12000);
        page.on("pageerror", (error) => console.error(error.message));
        await page.goto(origin);
        await page.getByText("已连接", { exact: true }).waitFor();
        assert.equal(await page.locator("article").count(), 0);
        assert.equal(await page.evaluate(() => document.cookie), "");
        assert.equal(await page.locator("nav button").count(), 0);
        await page.getByRole("button", { name: /修复示例项目/ }).click();
        await page.locator("textarea:enabled").waitFor();
        assert.match(
          await page.locator("textarea").inputValue(),
          /Ember Notes/,
        );
        assert.equal(await page.locator("article").count(), 0);
        return page;
      }),
    );
    await verify(...pages, () => {
      for (const socket of connections) socket.destroy();
    });
    await verifyRestart(pages[0], async () => {
      restarting = true;
      gateway.kill();
      await once(gateway, "exit");
      await launch();
      restarting = false;
    });
    if (process.env.MINI_TEST_SANDBOX === "1") await verifyCart(pages[0]);
    if (
      process.env.MINI_TEST_SANDBOX === "1" &&
      process.env.MINI_TEST_REGISTRY === "1"
    ) {
      await verifyPackages(pages[0]);
      await verifyNode(pages[0]);
    }
    console.log("HTTPS + WSS browser regression passed");
  } finally {
    await browser?.close();
    for (const socket of connections) socket.destroy();
    proxy?.close();
    if (gateway && gateway.exitCode === null) {
      gateway.kill();
      await once(gateway, "exit");
    }
    if (
      path.dirname(root) === os.tmpdir() &&
      path.basename(root).startsWith("mini-browser-")
    ) {
      fs.rmSync(root, { recursive: true, force: true, maxRetries: 3 });
    }
  }
}

// 在首次审批等待时终止测试服务，浏览器用原事件游标重连，旧审批必须消失。
async function verifyRestart(page, restart) {
  await page.getByRole("button", { name: /修复 Python 购物车/ }).click();
  await page.locator("textarea:enabled").waitFor();
  await page.getByRole("button", { name: "发送", exact: true }).click();
  await page
    .getByRole("group", { name: "工具审批" })
    .getByLabel("完整 Bash 命令")
    .waitFor();
  await page.getByRole("button", { name: "仅允许本次" }).waitFor();
  await restart();
  await page.getByText(/本轮在等待审批时中断/).waitFor({ timeout: 20000 });
  assert.equal(await page.locator(".approval").count(), 0);
  await page.reload();
  await page.locator(".tool-card").filter({ hasText: "审批已失效" }).waitFor();
  assert.equal(await page.locator("article").count(), 1);
  await page.context().clearCookies();
  await page.reload();
  await page.getByRole("button", { name: /修复 Python 购物车/ }).waitFor();
  console.log("Interrupted approval and browser reconnection passed");
}

// 从窄屏演示进入真实作业，刷新写入审批后核对原断言、复测结果与历史追问。
async function verifyCart(page) {
  await page.getByRole("button", { name: /修复 Python 购物车/ }).click();
  const draft = page.locator("textarea:enabled");
  await draft.waitFor();
  assert.match(await draft.inputValue(), /python -m pytest -q/);
  assert.equal(await page.locator("article").count(), 0);
  const send = () =>
    page.getByRole("button", { name: "发送", exact: true }).click();
  const card = page.getByRole("group", { name: "工具审批" });
  const allow = card.getByRole("button", { name: "仅允许本次" });
  await send();
  const command = card.getByLabel("完整 Bash 命令");
  assert.equal(await command.textContent(), "python -m pytest -q");
  assert.match(await card.innerText(), /删除/);
  assert.ok(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
  await allow.click();
  await card.locator(".diff").waitFor();
  assert.match(
    await page.locator(".tool-card.fail").innerText(),
    /assert -1000 == 1700/,
  );
  assert.match(
    await page.locator(".tool-card.fail summary").innerText(),
    /退出码 1/,
  );
  const diff = await card.locator(".diff").textContent();
  assert.ok(diff.includes("// 10\n") && diff.includes("// 100\n"));
  await page.reload();
  assert.equal(await card.locator(".diff").textContent(), diff);
  await allow.click();
  assert.equal(await command.textContent(), "python -m pytest -q");
  await allow.click();
  await page.getByText("已保存", { exact: true }).waitFor();
  await page
    .getByText(/退出码 0 · 原测试 3 项通过/)
    .first()
    .waitFor();
  await page.setViewportSize({ width: 1280, height: 820 });
  await page.getByRole("button", { name: "cart.py", exact: true }).click();
  assert.ok((await page.getByRole("dialog").innerText()).includes("// 100"));
  await page.getByRole("button", { name: "关闭文件" }).click();
  await page.locator(".follow").click();
  await send();
  await page.getByText("已保存", { exact: true }).nth(1).waitFor();
  assert.match(
    await page.locator("article").last().innerText(),
    /1700.*复测退出码 0/s,
  );
  assert.equal(
    await page.locator("article").last().locator(".tool-card").count(),
    0,
  );
  console.log("Cart approval, real pytest and history passed");
}

// 在新会话逐条授权官方制品安装与实际导入，检查状态和刷新后的回放。
async function verifyPackages(page) {
  await page.getByRole("button", { name: "新建会话" }).click();
  await page.getByRole("button", { name: /从空白开始/ }).click();
  await page
    .getByRole("button", { name: /验证 Python 和 Node.js 依赖/ })
    .click();
  assert.equal(await page.locator("article").count(), 0);
  await page.getByText("沙箱 · 已停止", { exact: true }).waitFor();
  await page.getByRole("button", { name: "发送", exact: true }).click();
  const card = page.getByRole("group", { name: "工具审批" });
  for (const value of [
    "pip install six==1.17.0",
    "npm install is-number@7.0.0",
    "import six",
  ]) {
    await card
      .getByLabel("完整 Bash 命令")
      .filter({ hasText: value })
      .waitFor({ timeout: 25000 });
    await card.getByRole("button", { name: "仅允许本次" }).click();
  }
  await page.getByText("已保存", { exact: true }).waitFor();
  await page.getByText("沙箱 · 空闲", { exact: true }).waitFor();
  await page.reload();
  await page.getByText("已保存", { exact: true }).waitFor();
  await page.locator(".tool-card.ok").nth(2).waitFor();
  assert.match(
    await page.locator("article").innerText(),
    /six 1\.17\.0 已安装.*is-number 7\.0\.0 已安装.*1\.17\.0\s+true/s,
  );
  assert.equal(await page.locator(".tool-card.fail").count(), 0);
  console.log("Verified pip, npm and offline imports in browser");
}

// 逐项核对本轮的两项结论和只读产物，切换到其他会话后验证记录隔离。
async function verifyNode(page) {
  await page.getByRole("button", { name: "新建会话" }).click();
  await page.getByRole("button", { name: /构建 Node.js 活动看板/ }).click();
  assert.match(await page.locator("textarea:enabled").inputValue(), /npm test/);
  await page.getByRole("button", { name: "发送", exact: true }).click();
  const card = page.getByRole("group", { name: "工具审批" });
  const checks = page.locator(".node-checks");
  for (const value of [
    "npm install is-number@7.0.0",
    "npm test",
    "npm run build",
  ]) {
    await card
      .getByLabel("完整 Bash 命令")
      .filter({ hasText: value })
      .waitFor({ timeout: 25000 });
    assert.match(await checks.innerText(), /静态构建 · 未验证/);
    await card.getByRole("button", { name: "仅允许本次" }).click();
  }
  await page.getByText("已保存", { exact: true }).waitFor();
  await page.getByRole("button", { name: "dist", exact: true }).click();
  await page.getByRole("button", { name: "index.html", exact: true }).click();
  const dialog = page.getByRole("dialog");
  assert.match(await dialog.innerText(), /<strong>剩余 7 个名额<\/strong>/);
  assert.equal(await dialog.locator("iframe").count(), 0);
  await page.reload();
  await page.getByText("静态构建 · 通过", { exact: true }).waitFor();
  assert.match(await checks.innerText(), /单元测试 · 通过/);
  await page.getByRole("button", { name: "新建会话" }).click();
  await page.getByRole("button", { name: /从空白开始/ }).click();
  await page.getByText("工作区为空", { exact: true }).waitFor();
  assert.equal(await checks.count(), 0);
  console.log("Node tests, build and read-only artifact passed");
}

// 两个独立访客争用同一名额，断线、切换会话和刷新均不得产生第二轮。
async function verify(a, b, disconnect) {
  const sockets = [];
  a.on("websocket", (socket) => sockets.push(socket.url()));
  const send = (page) =>
    page.getByRole("button", { name: "发送", exact: true }).click();
  const allow = a.getByRole("button", { name: "仅允许本次" });
  await a.getByRole("button", { name: "ember", exact: true }).click();
  await a.getByRole("button", { name: "notes.py", exact: true }).click();
  assert.match(await a.getByRole("dialog").innerText(), /return notes\[0\]/);
  await a.getByRole("button", { name: "关闭文件" }).click();
  await a.locator("textarea").fill("检查示例");
  await send(a);
  await allow.waitFor();
  assert.match(sockets[0], /^wss:\/\/mini\.example\.test:/);
  const sid = await a.evaluate(() => localStorage.getItem("mini.sid"));
  assert.equal(
    await b.evaluate(
      async (id) => (await fetch("/api/sessions/" + id)).status,
      sid,
    ),
    404,
  );
  await a.getByRole("button", { name: "新建会话" }).click();
  await a.getByRole("button", { name: /从空白开始/ }).click();
  await a.getByText("工作区为空", { exact: true }).waitFor();
  await a.locator("nav button").nth(1).waitFor();
  await a.locator("textarea:enabled").waitFor();
  assert.equal(await allow.count(), 0);
  assert.equal(await a.locator(".step").count(), 0);
  await a.getByRole("button", { name: "检查示例" }).click();
  await allow.waitFor();
  assert.equal(await a.evaluate(() => localStorage.getItem("mini.sid")), sid);
  await b.locator("textarea").fill("保留我的草稿");
  await send(b);
  await b.getByText(/服务器繁忙/).waitFor();
  await b.getByRole("button", { name: "新建会话" }).click();
  await b.getByRole("button", { name: /从空白开始/ }).click();
  await b.locator("nav button").nth(1).waitFor();
  await b.locator("nav button").nth(1).click();
  await b.locator("textarea:enabled").waitFor();
  assert.equal(await b.locator("textarea").inputValue(), "保留我的草稿");
  const connected = sockets.length;
  disconnect();
  await a.getByText("正在重连").waitFor();
  await a.getByText("已连接", { exact: true }).waitFor();
  assert.ok(sockets.length > connected && /after=[1-9]/.test(sockets.at(-1)));
  await a.reload();
  await allow.waitFor();
  const peer = await a.context().newPage();
  await peer.goto(a.url());
  await peer.getByRole("group", { name: "工具审批" }).waitFor();
  const card = a.getByRole("group", { name: "工具审批" });
  assert.equal(await card.getByRole("button").count(), 4);
  await a.locator(".new").focus();
  await a.keyboard.press("a");
  await card.focus();
  await card.dispatchEvent("compositionstart");
  await a.keyboard.press("d");
  await card.dispatchEvent("compositionend");
  assert.ok(await allow.isVisible());
  await a.keyboard.press("1");
  await a
    .locator(".answer")
    .filter({ hasText: "版本要求" })
    .locator("em")
    .waitFor();
  await a.reload();
  await peer.getByText("已保存", { exact: true }).waitFor();
  assert.equal(await peer.locator(".approval").count(), 0);
  await peer.close();
  await a.getByText("已保存", { exact: true }).waitFor();
  assert.equal(await a.locator("article").count(), 1);
  assert.match(await a.locator(".steps").innerText(), /pyproject.toml · 3 行/);
  assert.equal(await b.locator("article").count(), 0);
  await send(b);
  await b.getByRole("group", { name: "工具审批" }).focus();
  await b.keyboard.press("d");
  await b.getByText("已保存", { exact: true }).waitFor();
  assert.match(await b.locator(".answer").innerText(), /未完成配置检查/);
  await b.reload();
  await b.locator("textarea").fill("重复检查");
  await send(b);
  await b.getByText("已保存", { exact: true }).nth(1).waitFor();
  assert.equal(await b.locator(".approval").count(), 0);
  await replay(b);
  await a.setViewportSize({ width: 390, height: 844 });
  const input = a.locator("textarea");
  await input.fill("手机测试");
  await input.press("Shift+Enter");
  assert.equal(await input.inputValue(), "手机测试\n");
  await input.dispatchEvent("keydown", { key: "Enter", isComposing: true });
  await input.fill("检查空项目");
  await input.press("Enter");
  await allow.waitFor();
  assert.equal(await a.locator("article").count(), 2);
  assert.ok(await a.evaluate(() => document.body.scrollWidth <= innerWidth));
  await a.getByRole("button", { name: "执行详情" }).click();
  await a
    .getByRole("button", { name: "收起侧栏" })
    .click({ position: { x: 5, y: 5 } });
  await a.getByRole("button", { name: "仅拒绝本次" }).click();
  await a.getByText("已保存", { exact: true }).nth(1).waitFor();
  await a.context().clearCookies();
  await a.reload();
  await a.getByRole("button", { name: /修复示例项目/ }).waitFor();
  assert.equal(await a.locator("article").count(), 0);
}

// 给真实历史事件插入重复序号和缺口，延迟补发，检查重新定位与历史审批状态。
async function replay(page) {
  const cursors = [];
  let sent = 0;
  page.on("request", (request) => {
    if (request.url().endsWith("/messages")) sent++;
  });
  await page.routeWebSocket(/\/ws\/runs\//, (socket) => {
    cursors.push(Number(new URL(socket.url()).searchParams.get("after")));
    const server = socket.connectToServer();
    const drop = cursors.length === 1;
    server.onMessage((message) => {
      const frame = JSON.parse(message);
      if (drop) frame.events.splice(1, 1);
      else if (frame.events.length) frame.events.unshift(frame.events[0]);
      setTimeout(() => socket.send(JSON.stringify(frame)), 160);
    });
    server.onClose(() => setTimeout(() => socket.close(), 240));
  });
  await page.reload();
  const articles = page.locator("article");
  await articles.last().locator(".tool-card").nth(7).waitFor();
  assert.deepEqual(cursors.slice(0, 2), [0, 1]);
  assert.equal(await articles.last().locator(".tool-card").count(), 8);
  await page.getByLabel("选择轮次").selectOption({ index: 0 });
  await articles.first().locator(".tool-card").nth(7).waitFor();
  assert.equal(await page.locator(".step").count(), 8);
  await page.locator(".step").filter({ hasText: "README.md" }).click();
  const open = articles.first().locator(".tool-card[open]");
  assert.match(await open.innerText(), /python -m ember/);
  assert.match(await open.innerText(), /"path": "README.md"/);
  assert.match(await articles.first().locator(".fail").innerText(), /已拒绝/);
  assert.equal(await page.locator(".approval").count(), 0);
  await page.getByRole("button", { name: /回到最新/ }).click();
  assert.equal(
    await page.getByLabel("选择轮次").evaluate((e) => e.selectedIndex),
    1,
  );
  assert.equal(sent, 0);
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
