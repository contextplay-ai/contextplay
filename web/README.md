# Browser workbench

The registered workflow app at `/` and Slides Studio at `/slides.html` use the same color palette and system type as the ContextPlay website. The paper background, violet controls and plum workflow maps carry through navigation, editing, datasets, experiments, version history, releases and operational views. The browser sign-in screen uses the same local assets.

`dist/mark.svg` is the canonical double-diamond mark for the site, handbook and app. Its two layers enter once and remain still when the operating system requests reduced motion. The workbench pulses only the graph steps present in a completed run. The animation makes no claims about steps that are still running or absent from the evidence.

## Verify the browser

Run `CONTEXTPLAY_WEBKIT=1 scripts/test-web.sh` with the locked application dependencies and Python Playwright installed. The script starts a fresh local workspace for each path.

Point the focused brand check at a disposable local service with the synthetic example enabled. It checks navigation and fit at 320, 768 and 1440 pixels in Chromium and WebKit. It also runs both workflows to check the trace pulses and reduced-motion behavior.

```sh
CONTEXTPLAY_WEB_URL=http://127.0.0.1:8417 \
CONTEXTPLAY_BRAND_SCREENSHOTS=output/playwright/redesign \
python3 web/tests/brand_browser.py
```

Use the actual port printed by the disposable service. Omit `CONTEXTPLAY_BRAND_SCREENSHOTS` to run the assertions without writing images.
