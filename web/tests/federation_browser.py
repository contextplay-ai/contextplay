"""Exercise real browser federation against disposable loopback services."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from playwright.sync_api import Browser, Page, Route, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
CLIENT = "studio-test-client"
AUDIENCE = "contextplay-browser"
ASSURANCE = "urn:example:mfa"


def base64url(value: bytes) -> str:
    """Encode a JOSE field or PKCE digest without padding."""
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


class Issuer(ThreadingHTTPServer):
    """Single-use test issuer that enforces code binding and PKCE."""

    def __init__(self, callback: str) -> None:
        super().__init__(("127.0.0.1", 0), OAuthHandler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.callback = callback
        self.workbench_origin = callback.removesuffix("/auth/callback")
        self.key = Ed25519PrivateKey.generate()
        self.pending: dict[str, str] = {}
        self.exchange_attempts = 0
        self.issued: list[str] = []
        self.bad_issuer = False

    def access_token(self) -> str:
        """Create a short-lived access JWT with the pilot's test member claims."""
        now = int(time.time())
        header = {"typ": "at+jwt", "alg": "Ed25519", "kid": "browser-test"}
        claims = {
            "iss": self.origin, "aud": AUDIENCE, "sub": "browser-subject",
            "org_id": "browser-org", "client_id": CLIENT, "jti": str(uuid4()),
            "iat": now, "exp": now + 180, "project": "studio", "scope": "contextplay",
            "acr": ASSURANCE, "auth_time": now,
        }
        encoded = ".".join(base64url(json.dumps(part).encode()) for part in (header, claims))
        return encoded + "." + base64url(self.key.sign(encoded.encode()))


class OAuthHandler(BaseHTTPRequestHandler):
    """Provide the authorization and CORS token endpoints for the test issuer."""

    server: Issuer

    def log_message(self, fmt: str, *args: object) -> None:
        """Keep authorization codes and request details out of test logs."""

    def do_GET(self) -> None:
        """Redirect an authorized PKCE challenge back with a one-time code."""
        path = urlsplit(self.path)
        query = parse_qs(path.query)
        required = {
            "client_id": [CLIENT], "redirect_uri": [self.server.callback],
            "response_type": ["code"], "code_challenge_method": ["S256"],
            "audience": [AUDIENCE],
        }
        state = query.get("state", [""])[0]
        challenge = query.get("code_challenge", [""])[0]
        if (
            path.path != "/authorize"
            or any(query.get(name) != value for name, value in required.items())
            or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", state)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge)
        ):
            self.send_error(400, "Invalid authorization request")
            return
        code = secrets.token_urlsafe(32)
        self.server.pending[code] = challenge
        issuer = "https://mismatched.example" if self.server.bad_issuer else self.server.origin
        self.send_response(302)
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Location", self.server.callback + "?" + urlencode({
                "code": code, "state": state, "iss": issuer,
            }),
        )
        self.end_headers()

    def do_POST(self) -> None:
        """Exchange a bound code only after verifying the original PKCE challenge."""
        self.server.exchange_attempts += 1
        if self.path != "/token" or self.headers.get("Origin") != self.server.workbench_origin:
            self.send_error(403, "Unexpected token request origin")
            return
        length = int(self.headers.get("Content-Length", "0"))
        fields = parse_qs(self.rfile.read(length).decode())
        required = {
            "client_id": [CLIENT], "redirect_uri": [self.server.callback],
            "grant_type": ["authorization_code"],
        }
        code = fields.get("code", [""])[0]
        verifier = fields.get("code_verifier", [""])[0]
        expected = self.server.pending.pop(code, None)
        if (
            any(fields.get(name) != value for name, value in required.items())
            or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
            or expected != base64url(hashlib.sha256(verifier.encode()).digest())
        ):
            self.send_error(400, "Invalid code exchange")
            return
        token = self.server.access_token()
        self.server.issued.append(token)
        body = json.dumps({"token_type": "Bearer", "access_token": token, "expires_in": 180}).encode()
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", self.server.workbench_origin)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def team_settings(issuer: Issuer, directory: Path) -> Path:
    """Write disposable team configuration with operator-owned public trust."""
    trust = directory / "identity.yaml"
    trust.write_text(json.dumps({
        "keys": [{"kid": "browser-test", "public_key": base64.b64encode(
            issuer.key.public_key().public_bytes_raw(),
        ).decode()}],
    }))
    path = directory / "team.yaml"
    path.write_text(json.dumps({
        "database_env": "CONTEXTPLAY_DB_URL", "signing_key_env": "CONTEXTPLAY_SIGNING_KEY",
        "objects": "objects", "manifest_seconds": 300, "review_seconds": 3600,
        "lease_seconds": 60, "poll_ms": 100,
        "federation": {
            "issuer": issuer.origin, "audience": AUDIENCE, "trust": trust.name,
            "max_token_seconds": 300, "step_up_acr": ASSURANCE, "step_up_seconds": 120,
            "browser": {
                "client_id": CLIENT, "authorization_endpoint": issuer.origin + "/authorize",
                "token_endpoint": issuer.origin + "/token", "redirect_uri": issuer.callback,
            },
        },
        "tenants": [{
            "name": "browser", "key_env": "CONTEXTPLAY_BROWSER_KEY", "members": [{
                "actor": "browser-author", "roles": ["viewer", "payload", "editor", "replay"],
                "identity": {
                    "organization": "browser-org", "subject": "browser-subject",
                    "client_id": CLIENT, "kind": "human",
                },
            }],
        }],
    }))
    return path


def wait_for_api(process: subprocess.Popen[bytes], origin: str) -> None:
    """Wait for the local API's public identity configuration."""
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with urlopen(origin + "/v1/auth/config", timeout=1) as response:
                assert response.status == 200
                return
        except URLError:
            time.sleep(0.05)
    raise AssertionError("Disposable team API did not start")


@contextmanager
def pilot() -> Iterator[Issuer]:
    """Start the synthetic issuer and a team server on a dedicated PostgreSQL cluster."""
    with TemporaryDirectory(prefix="cp-browser-", dir="/tmp") as folder:
        directory = Path(folder)
        cluster = directory / "pg"
        env = {
            "PATH": os.environ["PATH"], "TMPDIR": folder, "LC_ALL": "C",
            "CONTEXTPLAY_DB_URL": f"host={folder} dbname=postgres user=contextplay",
            "CONTEXTPLAY_SIGNING_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
            "CONTEXTPLAY_BROWSER_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
        }
        subprocess.run(
            ["initdb", "-D", cluster, "-U", "contextplay", "-A", "trust", "--no-locale", "-E", "UTF8"],
            env=env, check=True, timeout=30, stdout=subprocess.DEVNULL,
        )
        postgres_log = directory / "postgres.log"
        try:
            subprocess.run(
                ["pg_ctl", "-D", cluster, "-l", postgres_log, "-o",
                 f"-k {folder} -c listen_addresses='' -c shared_buffers=16MB", "-w", "start"],
                env=env, check=True, timeout=30, stdout=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(postgres_log.read_text()) from error
        try:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            with Issuer(f"http://127.0.0.1:{port}/auth/callback") as issuer:
                thread = Thread(target=issuer.serve_forever, daemon=True)
                thread.start()
                try:
                    path = team_settings(issuer, directory)
                    with (directory / "team.log").open("wb") as log, subprocess.Popen(
                        [ROOT / "target/debug/contextplay", "serve", "--team", path,
                         "--listen", f"127.0.0.1:{port}"],
                        cwd=ROOT, env=env, stderr=log, stdout=log,
                    ) as process:
                        try:
                            wait_for_api(process, issuer.workbench_origin)
                            yield issuer
                        finally:
                            process.terminate()
                            process.wait(timeout=10)
                finally:
                    issuer.shutdown()
                    thread.join(timeout=5)
        finally:
            subprocess.run(
                ["pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop"],
                env=env, check=True, timeout=30, stdout=subprocess.DEVNULL,
            )


def sign_in(page: Page) -> None:
    """Open the real authorization popup from the unsigned workbench."""
    sign_in_button = page.get_by_role("button", name="Sign in with organization", exact=True)
    expect(sign_in_button).to_be_visible()
    with page.context.expect_page() as popup:
        sign_in_button.click()
    # The same-origin callback can close the popup immediately after reporting the result.
    if not popup.value.is_closed():
        popup.value.wait_for_event("close", timeout=10_000)


def layout_fits(page: Page) -> bool:
    """Return whether the visible workbench fits the device width."""
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def verify_browser(browser: Browser, issuer: Issuer) -> None:
    """Confirm navigation, issuer validation, responsive layouts and token lifetime in memory."""
    nonlocal_origins: list[str] = []

    def loopback_only(route: Route) -> None:
        url = urlsplit(route.request.url)
        origin = f"{url.scheme}://{url.netloc}"
        if origin in {issuer.origin, issuer.workbench_origin}:
            route.continue_()
        else:
            nonlocal_origins.append(origin)
            route.abort()

    for width, height in ((320, 740), (768, 1024), (1440, 940)):
        for path in ("/", "/slides.html"):
            with browser.new_context(viewport={"width": width, "height": height}) as context:
                context.route("**/*", loopback_only)
                page = context.new_page()
                page.goto(issuer.workbench_origin + path)
                page_errors: list[str] = []
                page.on("pageerror", lambda error: page_errors.append(error.name))
                expect(page.locator(".auth-brand img")).to_have_attribute("src", "/mark.svg")
                expect(page.locator("#auth-title em")).to_have_text("workspace")
                assert page.locator("#auth-title em").evaluate(
                    "(heading) => getComputedStyle(heading).fontFamily.startsWith('Fraunces')",
                )
                assert layout_fits(page), f"{path} sign-in overflows at {width}px"
                if width == 1440 and path == "/":
                    issuer.bad_issuer = True
                    before = issuer.exchange_attempts
                    try:
                        sign_in(page)
                        expect(page.get_by_text(
                            "Sign-in could not be verified. Please try again.",
                            exact=True,
                        )).to_be_visible()
                        assert before == issuer.exchange_attempts, "Exchanged a code for the wrong issuer"
                    finally:
                        issuer.bad_issuer = False

                before = len(issuer.issued)
                with page.expect_response(lambda response: response.url.endswith("/v1/auth/session")) as session:
                    sign_in(page)
                assert session.value.status == 200
                assert len(issuer.issued) == before + 1
                expect(page.get_by_role(
                    "heading", name="Sign in to your workspace", exact=True,
                )).not_to_be_attached()
                # The startup load replaces the page, which can swallow a click.
                expect(page.get_by_text(re.compile("^Loading"))).not_to_be_attached(timeout=15_000)
                sign_out = page.get_by_role("button", name="Sign out", exact=True)
                if not sign_out.is_visible():
                    toggle = page.get_by_role("button", name="Toggle navigation", exact=True)
                    if toggle.is_visible():
                        toggle.click()
                expect(sign_out).to_be_visible()
                access_token = issuer.issued[-1]
                assert layout_fits(page), f"{path} workbench overflows at {width}px"
                assert not page.evaluate(
                    """secret => [
                        ...Object.values(localStorage),
                        ...Object.values(sessionStorage),
                        document.documentElement.outerHTML, location.href
                    ].some(value => value.includes(secret))""",
                    access_token,
                ), "Bearer appeared in browser storage, page markup or URL"
                assert access_token not in json.dumps(context.storage_state(indexed_db=True)), (
                    "Bearer appeared in persisted browser state"
                )
                sign_out.click()
                expect(page.get_by_role("button", name="Sign in with organization", exact=True)).to_be_visible()
                assert not page_errors, page_errors
    with browser.new_context() as context:
        context.route("**/*", loopback_only)
        context.route("**/v1/auth/config", lambda route: route.fulfill(
            json={"issuer": issuer.origin, "browser": None},
        ))
        for path in ("/", "/slides.html"):
            page = context.new_page()
            page.goto(issuer.workbench_origin + path)
            expect(page.get_by_text("Browser sign-in is disabled", exact=False)).to_be_visible()
            expect(page.get_by_role("button", name="Connection", exact=True)).not_to_be_attached()
            expect(page.get_by_role("button", name="Sign in with organization")).not_to_be_attached()
            page.close()
    assert not nonlocal_origins, nonlocal_origins


def verify_session_edges(browser: Browser, issuer: Issuer) -> None:
    """Report a failed sign-in restart and keep a session longer than the browser timer limit."""
    def far_expiry(route: Route) -> None:
        """Extend only the expiry that the workbench reads."""
        # 30 days overflows a 32-bit millisecond timer to a negative delay. 60 days would wrap to a positive one.
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "expires_at": int(time.time()) + 30 * 86_400})

    with browser.new_context(viewport={"width": 1440, "height": 940}) as context:
        page = context.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(issuer.workbench_origin)
        page.evaluate("() => { window.open = () => null; }")
        page.get_by_role("button", name="Sign in with organization", exact=True).click()
        page.evaluate("""() => {
            crypto.subtle.digest = () => Promise.reject(new Error('Synthetic digest failure'));
        }""")
        page.get_by_role("button", name="Cancel", exact=True).click()
        expect(page.get_by_role("heading", name="Sign-in unavailable", exact=True)).to_be_visible()

        page.route("**/v1/auth/session", far_expiry)
        page.get_by_role("button", name="Reload", exact=True).click()
        sign_in(page)
        expect(page.locator("#workflow-picker")).to_be_visible(timeout=15_000)
        expect(page.get_by_role("button", name="Sign out", exact=True)).to_be_visible()
        assert not page_errors, page_errors


def main() -> None:
    """Run the federation browser matrix on Chromium and WebKit."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logger = logging.getLogger(__name__)
    with pilot() as issuer, sync_playwright() as playwright:
        for engine in (playwright.chromium, playwright.webkit):
            with engine.launch() as browser:
                verify_browser(browser, issuer)
                verify_session_edges(browser, issuer)
            logger.info(
                "%s: organization sign-in and sign-out on phone, tablet and desktop, "
                "PKCE, wrong-issuer rejection, and API-only browser denial passed",
                engine.name,
            )


if __name__ == "__main__":
    main()
