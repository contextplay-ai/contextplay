# ContextPlay website

The landing page shares its illustration, typography and replay example with the brand guide. The offline demo uses native radio controls to compare a release-notes prompt edit with saved inputs or with a freshly retrieved fixture note. Both modes show the baseline and edited response. The demo runs with JavaScript disabled and uses local files.

Build the site below to preview the shared logo and navigation. In a complete Pages build, the contents of this directory sit at the publication root alongside `docs/` and `docs/handbook/`. The relative links support a project Pages path such as `/contextplay/`.

Check that both replay options work with the keyboard and that the page fits phone, tablet and desktop widths. Check the docs and handbook links from the assembled site.

The [brand guide](brand.html) shows how to test prompt and instruction changes, compare isolated and full-workflow outputs and release approved context without editing application code. In the mark, the violet C represents the fixed workflow, and the lilac fold represents the context you can change before replay. Use the static mark when reduced motion is enabled.

Keep the guide's published assets directly in `brand/` and use project-relative links so the guide and downloads work under a Pages project prefix. The build publishes local CSS, JavaScript, JSON, SVG, PNG, WOFF2 and text files from that folder. It bundles the brand assets and licenses into `brand/contextplay-brand-kit.zip`, excluding the guide's stylesheet and script. Open the assembled guide for a direct file preview with the download available.

## Theme assets

Use the transparent `lockup` and `mark` files on light pages and their `-reverse` versions on dark pages. Each has an SVG and a transparent PNG. The motion symbols follow the same naming convention.

The [phone icons](brand.html#phone-icons) use a solid Paper or Ink background. Each SVG keeps the original 26-unit symbol centered in a 40-unit square. Export each square in RGB with no transparency or corner mask at 180, 192, 512 and 1024 pixels. Check both themes at 64 pixels before publishing.

## Publish and verify

From a recursive clone, use a new output directory under `tmp/` for each build.

```sh
python3 -m venv tmp/pages-env
tmp/pages-env/bin/python -m pip install --require-hashes -r scripts/ci/pages-requirements.txt
tmp/pages-env/bin/python scripts/build_pages.py tmp/public/contextplay
tmp/pages-env/bin/python tests/pages.py tmp/public/contextplay
python3 -m http.server 8000 --bind 127.0.0.1 --directory tmp/public
```

Open [the preview](http://127.0.0.1:8000/contextplay/). The assembly uses the website assets, the Studio mark at `web/dist/mark.svg` and public files in the pinned docs repository. Every pull request checks the generated links. The Pages workflow deploys from main when the website, docs pin or publishing pipeline changes. The deployment job alone can publish the artifact. To roll back, revert the website change or docs pin through a reviewed PR and check [the live website](https://contextplay-ai.github.io/contextplay/) and [handbook](https://contextplay-ai.github.io/contextplay/docs/handbook/).

Check the headline and illustration caption in Chromium and WebKit at 320, 768 and 1440 pixels. Use Tab to reach the replay controls and the arrow keys to switch scopes. Check that the source note, edited response and scope explanation all update together.

The handbook index includes a local filter by guide title. The README uses [replay.svg](assets/replay.svg), an animated release-note comparison with light, dark and reduced-motion treatments. The logo and scope highlights respect the browser's reduced-motion setting.
