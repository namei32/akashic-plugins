(() => {
  const button = document.getElementById("mobile-pwa-install-button");
  const status = document.getElementById("mobile-pwa-install-status");
  let pending = null;
  let busy = false;
  window.addEventListener("beforeinstallprompt", event => {
    event.preventDefault();
    pending = event;
    button.hidden = false;
    button.disabled = busy;
    status.textContent = "浏览器已提供安装请求。也可先查看浏览器菜单里的图标预览。";
  });
  button.addEventListener("click", async () => {
    if (!pending || busy) return;
    const event = pending;
    pending = null;
    busy = true;
    button.disabled = true;
    status.textContent = "等待你在浏览器弹窗中确认；不会自动重试。";
    try {
      await event.prompt();
      const result = await event.userChoice;
      status.textContent = result.outcome === "accepted"
        ? "你已接受浏览器的安装请求；桌面图标仍以手机实际结果为准。"
        : "已取消安装，没有自动重试。";
    } catch {
      status.textContent = "浏览器没有完成安装请求。未自动重试，也未修改权限。";
    } finally {
      busy = false;
      button.hidden = !pending;
      button.disabled = false;
    }
  });
  window.addEventListener("appinstalled", () => {
    pending = null;
    button.hidden = true;
    status.textContent = "浏览器报告已安装，请从手机桌面核对图标和启动效果。";
  });
})();
