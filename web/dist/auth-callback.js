// Isolated redirect page. Never place a credential in a URL, cookie or web storage.
(() => {
  const query = new URLSearchParams(location.search);
  history.replaceState(null, '', '/auth/callback');
  const single = key => query.getAll(key).length === 1 ? query.get(key) : null;
  const state = single('state');
  if (!/^[A-Za-z0-9_-]{43}$/.test(state || '')) {
    document.body.textContent = 'Sign-in could not be verified. Close this window and try again.';
    return;
  }
  const channel = new BroadcastChannel('contextplay.auth.' + state);
  channel.postMessage({state, iss:single('iss'), code:query.has('error') ? null : single('code')});
  channel.close();
  document.body.textContent = 'You can close this window and return to ContextPlay.';
  window.close();
})();
