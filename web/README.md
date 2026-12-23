# Browser workbench

The workflow Playground at `/`, Slides Studio at `/slides.html` and organization sign-in share the visual identity in the [brand guide](../website/brand.html). Manrope handles interface copy and editing controls, Fraunces Italic accents the entry headings, and IBM Plex Mono identifies code and evidence. The fonts and their Open Font License files live in `dist/` so the app, packaged images and `contextplay init` workspaces can serve them locally.

`dist/mark.svg` uses the [same animated mark](../website/brand/mark-motion.svg) as the brand guide. The lilac fold moves once and remains still when the operating system requests reduced motion. The workbench pulses only the graph steps present in a completed run. The paper, ink and violet tokens in `dist/brand.css` support the editor and evidence views, with explicit text for run and release status. The workbench, website and brand guide are light-only by design.

When a direct title test has a blank Topic, Slides Studio identifies the field, moves focus to it, and clears the error when the editor corrects the topic, switches input sources or leaves Workbench.

## Verify the browser

Run `CONTEXTPLAY_WEBKIT=1 scripts/test-web.sh` with the locked application dependencies and Python Playwright installed. The script starts a fresh local workspace for each path.

Point the focused brand check at a disposable local service with the synthetic example enabled. It checks local font loading, navigation and fit at 320, 768 and 1440 pixels in Chromium and WebKit. It also runs both workflows to check the trace pulses and reduced-motion behavior.

```sh
CONTEXTPLAY_WEB_URL=http://127.0.0.1:8417 \
CONTEXTPLAY_BRAND_SCREENSHOTS=output/playwright/redesign \
python3 web/tests/brand_browser.py
```

Use the actual port printed by the disposable service. Omit `CONTEXTPLAY_BRAND_SCREENSHOTS` to run the assertions without writing images.

Run `python3 web/tests/federation_browser.py` with PostgreSQL tools on PATH to check the branded sign-in at the same widths. The test starts a disposable database and loopback identity provider.
