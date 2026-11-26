"use strict";

const installButton = document.getElementById("install-app");
const installDialog = document.getElementById("install-dialog");
const appDisplay = window.matchMedia("(display-mode: standalone)");
let installPrompt = null;
let appInstalled = false;

function updateInstallButton() {
  installButton.hidden = appInstalled || appDisplay.matches || navigator.standalone === true;
}

window.addEventListener("beforeinstallprompt", (event) => {
  event.preventDefault();
  installPrompt = event;
});
window.addEventListener("appinstalled", () => {
  appInstalled = true;
  installPrompt = null;
  if (installDialog.open) installDialog.close();
  updateInstallButton();
});
appDisplay.addEventListener("change", updateInstallButton);
updateInstallButton();

installButton.addEventListener("click", async () => {
  if (installPrompt) {
    const prompt = installPrompt;
    installPrompt = null;
    try {
      await prompt.prompt();
      return;
    } catch (error) {
      console.warn("terlocal installation prompt failed", error);
    }
  }
  installDialog.showModal();
});

if (window.isSecureContext && "serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch((error) => {
    console.warn("terlocal service worker registration failed", error);
  });
}
