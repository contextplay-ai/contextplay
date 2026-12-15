# Verify browser federation locally

Run the federation browser suite from the repository root after building the Rust service. Use Python with Playwright and cryptography, installed Chromium and WebKit binaries, and PostgreSQL's `initdb` and `pg_ctl` on the executable path.

```sh
cargo build --locked
python3 web/tests/federation_browser.py
```

The same check runs through `scripts/verify.sh --browsers`. Use `PLAYWRIGHT_PYTHON` there when the browser dependencies live in a different interpreter.

The suite starts a temporary PostgreSQL cluster, a team API, and a synthetic OAuth issuer on loopback. The issuer generates a disposable Ed25519 key and checks that the authorization code is bound to the registered client, redirect URL, and S256 PKCE verifier. The browser context allows requests only to the two test HTTP origins. Test data and credentials are discarded when the processes exit.

Chromium and WebKit exercise organization sign-in and sign-out on the workflow workbench and Slides Studio at phone, tablet, and desktop widths. The suite checks that a mismatched issuer response prevents the code exchange, that a successful exchange opens an authenticated team session, and that the bearer stays out of browser persistence, URLs and page markup. See [the federation configuration](federation.md) for the operator settings this suite exercises.
