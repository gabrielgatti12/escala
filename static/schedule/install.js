(() => {
  const button = document.getElementById('install-button');
  let pendingPrompt;

  function showInstalled() {
    pendingPrompt = null;
    document.getElementById('install-steps').hidden = true;
    document.getElementById('install-complete').hidden = false;
  }

  if (window.matchMedia('(display-mode: standalone)').matches || navigator.standalone) {
    showInstalled();
    return;
  }

  window.addEventListener('beforeinstallprompt', event => {
    event.preventDefault();
    pendingPrompt = event;
    button.hidden = false;
  });
  button.addEventListener('click', async () => {
    if (!pendingPrompt) return;
    const prompt = pendingPrompt;
    pendingPrompt = null;
    button.hidden = true;
    try {
      await prompt.prompt();
    } catch {
      // The native prompt can expire. The browser menu instructions remain available.
    }
  });
  window.addEventListener('appinstalled', showInstalled);
})();
