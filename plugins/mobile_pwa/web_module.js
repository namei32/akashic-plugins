// Keep installation metadata for existing desktop entries, without a navigation page.
export function activate(ctx) {
  const owned = [];
  // Never replace another owner's manifest or touch icon.
  if (!document.querySelector('link[rel="manifest"]')) {
    const manifest = document.createElement("link");
    manifest.rel = "manifest";
    manifest.href = "/mobile-pwa/manifest.webmanifest";
    manifest.crossOrigin = "use-credentials";
    document.head.append(manifest);
    owned.push(manifest);
    if (!document.querySelector('link[rel="apple-touch-icon"]')) {
      const apple = document.createElement("link");
      apple.rel = "apple-touch-icon";
      apple.href = "/mobile-pwa/icons/avatar-39e1ec2c/192.png";
      document.head.append(apple);
      owned.push(apple);
    }
  }
  return () => {
    for (const node of owned) node.remove();
  };
}
