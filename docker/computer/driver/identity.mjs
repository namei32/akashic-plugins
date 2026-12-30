// 只访问明确选定的站点入口。不回放历史、个人标签或登录回调，不读取凭据。
// 观察当前浏览器会话，不切换账号。登录标记必须来自预期站点，不能只凭 HTTP 200 或未跳转。
const accountButton = [
  'a[aria-label][href^="https://accounts.google.com/SignOutOptions"]',
  'button[aria-label^="Google Account:"]', 'button[aria-label^="Google 账号："]',
  'button[aria-label^="Google 帐号："]', 'button[aria-label^="Google 帳戶："]',
].join(",");
const googleSignIn = 'a[href^="https://accounts.google.com/ServiceLogin"], a[href^="https://accounts.google.com/v3/signin"]';
const google = { loginHosts: ["accounts.google.com"], signedIn: accountButton, signedOut: googleSignIn };

const sites = new Map(Object.entries({
  google: { ...google, url: "https://myaccount.google.com/" },
  gmail: { ...google, url: "https://mail.google.com/mail/" },
  gemini: { ...google, url: "https://gemini.google.com/app" },
  notebooklm: { ...google, url: "https://notebooklm.google.com/" },
  youtube: {
    ...google, url: "https://www.youtube.com/", signedIn: "ytd-masthead #avatar-btn",
    signedOut: 'ytd-masthead a[href^="https://accounts.google.com/"]',
  },
  github: {
    url: "https://github.com/settings/profile",
    signedIn: 'meta[name="octolytics-actor-login"][content]:not([content=""]), meta[name="user-login"][content]:not([content=""])',
    signedOut: 'form[action="/session"] input[name="login"]',
  },
  bilibili: {
    url: "https://account.bilibili.com/account/home", loginHosts: ["passport.bilibili.com"],
    signedIn: ".home-top-msg-name, .bili-header .header-avatar-wrap .bili-avatar-img, .home-top-msg-vip",
    signedOut: ".bili-header .header-login-entry, .bili-header .header-login-entry__text",
  },
  jd: {
    url: "https://home.jd.com/", loginHosts: ["passport.jd.com"],
    signedIn: '#aliveUserName, .user-info .user-name, #ttbar-login a[href*="logout"]',
  },
  taobao: {
    url: "https://i.taobao.com/my_itaobao", loginHosts: ["login.taobao.com"],
    signedIn: ".site-nav-user .site-nav-login-info-nick, .user-nick, .site-nav-user .site-nav-avatar",
  },
  xianyu: {
    url: "https://www.goofish.com/personal", loginHosts: ["passport.goofish.com", "passport.taobao.com", "login.taobao.com"],
    signedIn: '.user-nick, [class*="personal"] [class*="nickname"], [class*="user-info"] [class*="nick"]',
    signedOut: 'a[href="/login"], [class*="login-dialog"] input',
  },
  autodl: {
    url: "https://www.autodl.com/console/instance/list",
    signedIn: '.el-menu a[href^="/console/instance"], .el-menu [index="/console/instance/list"], .el-menu a[href^="/console/account"], .el-menu a[href^="/console/user"]',
    signedOut: 'form input[autocomplete="current-password"], .login-container input[type="password"]',
  },
}));

// 函数在临时页内执行，只返回固定枚举。网页正文、用户标识、重定向地址均不作为状态传出。
function inspectPage(site) {
  const { hostname, protocol, port, pathname } = location;
  const expected = hostname === new URL(site.url).hostname;
  if (protocol !== "https:" || port || (!expected && !site.loginHosts?.includes(hostname))) return "unknown";
  const has = selector => Boolean(selector && [...document.querySelectorAll(selector)].some(el =>
    el.tagName === "META" || (el.getClientRects().length && getComputedStyle(el).visibility !== "hidden")));
  if (/\/(challenge|captcha|verify|two-factor|two_factor|checkpoint|sudo)(?:[/.]|$)/i.test(pathname)
    || has('input[autocomplete="one-time-code"], iframe[src*="/recaptcha/api2/bframe"], #captcha-container')) {
    return "verification_required";
  }
  if (/\/(?:login|signin|ServiceLogin|AccountChooser|passport)(?:[/.]|$)/i.test(pathname)
    || has('input#identifierId')) return "not_logged_in";
  if (has('form input[type="password"]')) return "verification_required";
  if (!expected) return "unknown";
  const positive = has(site.signedIn);
  const negative = has(site.signedOut);
  if (positive === negative) return "unknown";
  return positive ? "signed_in" : "not_logged_in";
}

export function hasBrowserProbe(site) {
  return sites.has(site);
}

export async function visitIdentity(driver, site, signal) {
  const rule = sites.get(site);
  if (!rule) return "unsupported";
  // Space 与前台共用同一 profile；不伪装前台，不持有人工输入锁，收尾只关闭自己的目标树。
  if (driver.control || driver.humanJobs.size) return "deferred";
  const interrupt = new AbortController();
  const onControl = () => { if (driver.control) interrupt.abort(); };
  driver.on("control", onControl);
  try {
    const { result } = await driver.spaces.run({
      space: "identity", url: rule.url, spoofVisibility: false, timeoutMs: 25_000,
      waitMs: 2500, eval: `(${inspectPage})(${JSON.stringify(rule)})`,
    }, AbortSignal.any([signal, interrupt.signal]));
    return ["signed_in", "not_logged_in", "verification_required"].includes(result) ? result : "unknown";
  } catch {
    // 导航超时、网络错误、页面切换均不能解释为退出登录。不要记录原始异常。
    return interrupt.signal.aborted || signal.aborted ? "deferred" : "unavailable";
  } finally {
    driver.off("control", onControl);
  }
}
