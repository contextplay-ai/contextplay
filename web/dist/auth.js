// Authorization code + PKCE. The main tab alone holds the verifier and bearer.
function encode(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes))).replaceAll('+','-').replaceAll('/','_').replace(/=+$/,'');
}
const random = () => encode(crypto.getRandomValues(new Uint8Array(32)));
const options = {cache:'no-store', redirect:'error', credentials:'omit', referrerPolicy:'no-referrer'};

async function exchange(config, code, verifier, signal) {
  const {client_id, redirect_uri, token_endpoint} = config.browser;
  const response = await fetch(token_endpoint, {...options, signal, method:'POST',
    body:new URLSearchParams({grant_type:'authorization_code', client_id, redirect_uri, code, code_verifier:verifier})});
  if (!response.ok) throw new Error();
  const {access_token:token, token_type:type} = await response.json();
  if (typeof token !== 'string' || token.length > 8192 || !/^bearer$/i.test(type)) throw new Error();
  const verified = await fetch('/v1/auth/session', {...options,signal,headers:{Authorization:'Bearer ' + token}});
  if (!verified.ok) throw new Error();
  const {project, expires_at:expires, actor} = await verified.json();
  if (project !== config.project || !Number.isSafeInteger(expires) || expires * 1000 <= Date.now()) throw new Error();
  return {project,token,actor,expires,federated:true};
}

function start(config, root, resolve, reject) {
  const {authorization_endpoint, client_id, redirect_uri} = config.browser;
  const button = root.querySelector('button');
  const status = root.querySelector('[role="status"]');
  const cancel = root.querySelector('[data-cancel]');
  let current;
  async function prepare(message) {
    status.textContent = message;
    button.hidden = false;
    button.disabled = true;
    cancel.hidden = true;
    const state = random();
    const verifier = random();
    const code_challenge = encode(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier)));
    const url = new URL(authorization_endpoint);
    url.search = new URLSearchParams({response_type:'code', client_id, redirect_uri, scope:'contextplay', audience:config.audience,
      state, code_challenge, code_challenge_method:'S256', acr_values:config.step_up_acr,
      max_age:String(config.step_up_seconds)});
    button.onclick = () => {
      const controller = new AbortController();
      const channel = new BroadcastChannel('contextplay.auth.' + state);
      const timer = setTimeout(() => reset('Sign-in timed out. Please try again.'), 120000);
      current = controller;
      function reset(text) {
        if (current !== controller) return;
        current = null;
        clearTimeout(timer);
        channel.close();
        controller.abort();
        prepare(text).catch(reject);
      }
      cancel.onclick = () => reset('Sign-in cancelled.');
      channel.onmessage = async ({data}) => {
        channel.close();
        if (!data?.code || data.state !== state || data.iss !== config.issuer) {
          reset('Sign-in could not be verified. Please try again.');
          return;
        }
        try {
          const connection = await exchange(config, data.code, verifier, controller.signal);
          if (current !== controller) return;
          clearTimeout(timer);
          current = null;
          resolve(connection);
        } catch {
          reset('Sign-in could not be verified. Please try again.');
        }
      };
      button.disabled = true;
      button.hidden = true;
      cancel.hidden = false;
      status.textContent = 'Complete sign-in in the new window. If it didn’t open, allow pop-ups and try again.';
      window.open(url.href, '_blank', 'noopener,noreferrer');
    };
    button.disabled = false;
  }
  prepare('').catch(reject);
}

export function signOut(connection) {
  if (!connection.federated || connection.ended) return;
  connection.ended = true;
  connection.token = '';
  document.body.replaceChildren();
  location.reload();
}

const authBrand = '<div class="auth-brand"><img src="/mark.svg" width="26" height="26" alt="">ContextPlay</div>';

export async function connectWorkspace(root, project) {
  try {
    const response = await fetch('/v1/auth/config', options);
    if (!response.ok) throw new Error();
    const config = await response.json();
    if (config.issuer && !config.browser) {
      root.innerHTML = '<main class="auth-screen" id="workspace"><section>' + authBrand + '<h1>Browser sign-in is disabled</h1><p>This workspace accepts API clients only. Ask the operator to configure an interactive client to use the workbench.</p></section></main>';
      return new Promise(() => {});
    }
    if (!config.browser) return {project,token:''};
    if (!window.isSecureContext || new URL(config.browser.redirect_uri).origin !== location.origin) throw new Error();
    root.innerHTML = '<main class="auth-screen" id="workspace"><section aria-labelledby="auth-title">' +
      authBrand +
      '<h1 id="auth-title">Sign in to your <em>workspace</em></h1><p>Use your organization account to open <strong></strong>.</p>' +
      '<button type="button" disabled>Sign in with organization</button><button type="button" data-cancel hidden>Cancel</button>' +
      '<p role="status"></p><small>Access lasts for this tab only. Sign in again when your session expires.</small></section></main>';
    root.querySelector('strong').textContent = config.project;
    const session = await new Promise((resolve,reject) => start(config,root,resolve,reject));
    const expire = () => signOut(session);
    // shortcut: setTimeout overflows above 2^31-1 ms and would fire at once, so a session over ~24 days ends early.
    setTimeout(expire, Math.min(2 ** 31 - 1, Math.max(0, session.expires*1000 - Date.now())));
    window.addEventListener('pageshow', event => { if (event.persisted) expire(); });
    window.addEventListener('pagehide', () => { session.token=''; document.body.replaceChildren(); });
    document.addEventListener('visibilitychange', () => { if (Date.now() >= session.expires*1000) expire(); });
    return session;
  } catch {
    root.innerHTML = '<main class="auth-screen" id="workspace"><section>' + authBrand + '<h1>Sign-in unavailable</h1><p>Check the workspace address and sign-in settings, then reload this page.</p><button type="button">Reload</button></section></main>';
    root.querySelector('button').onclick = () => location.reload();
    return new Promise(() => {});
  }
}
