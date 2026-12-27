import { readFile, rename, writeFile } from "node:fs/promises";

// 不能用 --restore-last-session：Chromium 不知道哪些窗口是 OpenCLI、Space 或尚未交接的 Turn。
// 只记录个人页面的地址，不复制 Cookie、表单或脚本。启动时再次验证磁盘输入。
const path = "/data/state/personal-tabs.json";
const MAX_PAGES = 24;
const sensitive = new Set([
  "auth", "oauth", "oauth2", "sso", "authorize", "callback", "verify", "login", "signin", "sign",
  "logout", "signout", "password", "reset", "magic", "token", "activate", "confirm", "unsubscribe",
]);

function destination(raw) {
  if (typeof raw !== "string" || raw.length > 8192) return null;
  try {
    const url = new URL(raw);
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) return null;
    // 不重放常见认证、一次性链接或退出请求；查询串和片段可能携带票据。
    const segments = decodeURIComponent(url.pathname).toLowerCase().split(/[^a-z0-9]+/);
    if (segments.some(part => sensitive.has(part))) return null;
    url.search = "";
    url.hash = "";
    return url.href;
  } catch { return null; }
}

export class PersonalSession {
  #last = "";
  #pending = Promise.resolve();

  async restore(driver) {
    let pages;
    try {
      await this.#pending;
      const saved = JSON.parse(await readFile(path, "utf8"));
      if (saved?.version !== 1 || !Array.isArray(saved.pages)) throw new Error();
      pages = saved.pages.slice(-MAX_PAGES).map(destination).filter(Boolean);
    } catch (error) {
      if (error.code !== "ENOENT") console.warn("Computer: unreadable personal tab list");
      return;
    }
    if (!pages.length) return;
    const [initial] = driver.browser.tabs.values();
    let opened = 0;
    // 最后恢复前台页。页面加载由 Chromium 异步处理，不等待网站响应。
    for (const url of pages) {
      try {
        await driver.openPage(url);
        opened++;
      } catch {
        if (driver.closed) throw new Error("Computer disconnected during tab restore");
        console.warn("Computer: could not reopen a personal page");
      }
    }
    if (opened && initial?.url === "about:blank") {
      await driver.closePage(`main:${initial.id}`).catch(() => {});
    }
  }

  // 复用已经枚举完的个人目录；匿名 Context 有单独的 backend。最近使用及前台排在最后。
  save(browser) {
    // 最后一页关闭时会补一个空白页。中间的空目录也可能来自崩溃，不覆盖上次确认结果。
    if (!browser.tabs.size) return this.#pending;
    const eligible = [...browser.tabs.values()].filter(tab =>
      tab.origin === "user" && !tab.created && !tab.ephemeral && !browser.hiddenTargets.has(tab.targetId));
    const rank = tab => tab.targetId === browser.screen.front ? Infinity : tab.lastActiveAt;
    const pages = eligible.sort((a, b) => rank(a) - rank(b))
      .map(tab => destination(tab.url)).filter(Boolean).slice(-MAX_PAGES);
    const next = JSON.stringify({ version: 1, pages });
    if (next === this.#last) return this.#pending;
    this.#last = next;
    this.#pending = this.#pending.then(async () => {
      await writeFile(path + ".new", next, { mode: 0o600 });
      await rename(path + ".new", path);
    }).catch(() => {
      this.#last = "";
      console.error("Computer: could not save personal tabs");
    });
    return this.#pending;
  }
}
