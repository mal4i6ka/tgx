// Launch hints select a transport only. No identity or content comes from Telegram.
window.studioTelegram = (async () => {
  const params = new URLSearchParams(location.hash.slice(1));
  const launched = params.has("tgWebAppPlatform") && params.has("tgWebAppVersion");
  const native = window.TelegramWebviewProxy?.postEvent || window.external?.notify;
  const web = window.parent !== window &&
    (location.ancestorOrigins?.[0] === "https://web.telegram.org" ||
      document.referrer.startsWith("https://web.telegram.org/"));
  if (!window.Telegram?.WebApp) {
    if (!launched && !native && !web) return;
    await new Promise((resolve) => {
      const script = document.createElement("script");
      script.src = "https://telegram.org/js/telegram-web-app.js?65";
      script.referrerPolicy = "no-referrer";
      script.onload = script.onerror = resolve;
      document.head.append(script);
    });
  }
  const app = window.Telegram?.WebApp;
  if (!app) return;
  const updateInsets = () => {
    for (const side of ["top", "bottom", "left", "right"]) {
      const safe = app.safeAreaInset?.[side] ?? 0;
      const content = app.contentSafeAreaInset?.[side] ?? 0;
      document.documentElement.style.setProperty(`--app-${side}`, `${safe + content}px`);
    }
  };
  updateInsets();
  app.onEvent?.("safeAreaChanged", updateInsets);
  app.onEvent?.("contentSafeAreaChanged", updateInsets);
  if (document.readyState === "loading")
    await new Promise((resolve) => document.addEventListener("DOMContentLoaded", resolve, { once: true }));
  app.ready?.();
  app.expand?.();
  if (app.isVersionAtLeast?.("6.1") !== false) return app.BackButton;
})();
