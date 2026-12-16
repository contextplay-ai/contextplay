# ContextPlay website

This static landing page uses local HTML and CSS. The replay preview switches between a supplied tide time and a complete synthetic workflow using native radio controls. Both scopes show a baseline and edited output. The page runs without JavaScript, a model, an API or a network request for the demo.

Build the site below to preview the shared logo and navigation. In a complete Pages build, the contents of this directory sit at the publication root alongside `docs/` and `docs/handbook/`. The relative links support a project Pages path such as `/contextplay/`.

Check that both replay options work with the keyboard and that the page fits phone, tablet and desktop widths. Check the docs and handbook links from the assembled site.

The [brand guide](brand.html) shows how to test prompt and instruction changes, compare isolated and full-workflow outputs and release approved context without editing application code. In the mark, the violet C represents the fixed workflow, and the lilac fold represents the context you can change before replay. Use the static mark when reduced motion is enabled.

Keep the guide's published assets directly in `brand/` and use project-relative links so the guide and downloads work under a Pages project prefix. The build publishes local CSS, JavaScript, JSON, SVG, WOFF2 and text files from that folder. It bundles the brand assets and licenses into `brand/contextplay-brand-kit.zip`, excluding the guide's stylesheet and script. Open the assembled guide for a direct file preview with the download available.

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

Compare the line breaks and letter spacing of the main headline on both browser engines at 320, 768 and 1440 pixels. Verify that the offline label and scope selector stay inside the demo.

The handbook index includes a local filter by guide title. The README uses [replay.svg](assets/replay.svg), a fixed illustration of both scopes with light and dark palettes. The logo and scope highlights respect the browser's reduced-motion setting.
