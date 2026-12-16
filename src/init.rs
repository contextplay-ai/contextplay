//! Scaffold an offline workspace and locate its installed worker.
use anyhow::{Context, Result, bail, ensure};
use contextplay::Config;

const WORKER_ROOT: &str = ".venv";

#[cfg(unix)]
mod files {
    use super::*;
    use rustix::fs::{Mode, OFlags, mkdirat, openat};
    use std::{fs::File, io::Write, os::fd::AsFd};

    macro_rules! web_assets {
        ($($name:literal),+ $(,)?) => {
            &[$(($name, include_bytes!(concat!("../web/dist/", $name)) as &[u8])),+]
        };
    }

    const WEB: &[(&str, &[u8])] = web_assets!(
        "api.js",
        "auth-callback.js",
        "auth.css",
        "auth.js",
        "brand.css",
        "components.css",
        "fraunces-italic-OFL.txt",
        "fraunces-italic.woff2",
        "icons.js",
        "index.html",
        "manrope-OFL.txt",
        "manrope.woff2",
        "mark.svg",
        "platform-bindings.js",
        "platform-components.js",
        "platform-dialogs.js",
        "platform-fields.js",
        "platform-graph.js",
        "platform-results.js",
        "platform-views.js",
        "platform.css",
        "platform.js",
        "plex-mono-OFL.txt",
        "plex-mono.woff2",
        "slides.html",
        "workbench.css",
        "workbench.js",
    );

    fn open_dir(parent: impl AsFd, name: &str) -> Result<File> {
        mkdirat(&parent, name, Mode::from_raw_mode(0o755))
            .with_context(|| format!("Create directory {name}"))?;
        let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        Ok(openat(parent, name, flags, Mode::empty())
            .with_context(|| format!("Open newly created directory {name}"))?
            .into())
    }

    fn write(parent: impl AsFd, name: &str, content: &[u8]) -> Result<()> {
        let flags =
            OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        let mut file = File::from(
            openat(parent, name, flags, Mode::from_raw_mode(0o644))
                .with_context(|| format!("Create file {name}"))?,
        );
        file.write_all(content)
            .with_context(|| format!("Write {name}"))
    }

    pub(super) fn create() -> Result<()> {
        let root = File::open(".")?;
        ensure!(
            std::fs::read_dir(".")?.next().transpose()?.is_none(),
            "Run contextplay init in an empty directory"
        );
        let template = include_str!("../config.yaml");
        let original = "  pythonpath: sdk/python";
        ensure!(
            template.contains(original),
            "Missing worker path in the embedded config"
        );
        let config = template.replacen(
            original,
            &format!(
                "  # The CLI finds the installed worker in this virtual environment.\n  pythonpath: {WORKER_ROOT}"
            ),
            1,
        );
        let workflows = open_dir(&root, "workflows")?;
        write(
            &workflows,
            "research.yaml",
            include_bytes!("../workflows/research.yaml"),
        )?;
        let web = open_dir(&root, "web")?;
        let dist = open_dir(&web, "dist")?;
        for (name, content) in WEB {
            write(&dist, name, content)?;
        }
        // Publish the entry configuration after its referenced assets exist.
        write(&root, "config.yaml", config.as_bytes())
    }
}

/// Create the embedded starter in the current directory.
pub(super) fn create() -> Result<()> {
    #[cfg(unix)]
    return files::create();
    #[cfg(not(unix))]
    bail!("contextplay init requires Linux or macOS");
}

/// Resolve the starter's venv marker without running an interpreter or installing packages.
pub(super) fn resolve_worker(config: &mut Config) -> Result<()> {
    let worker = &mut config.worker;
    let venv = &worker.pythonpath;
    if !venv.ends_with(WORKER_ROOT) || venv.join("bin/python") != worker.executable {
        return Ok(());
    }
    ensure!(
        worker.attestation.is_none() && worker.admission.is_none(),
        "Set worker.pythonpath to the exact reviewed site-packages directory for an attested worker"
    );
    let missing = || {
        format!(
            "Create .venv and install contextplay[worker]=={} in it before running this workspace",
            env!("CARGO_PKG_VERSION")
        )
    };
    let mut installations = std::fs::read_dir(venv.join("lib"))
        .with_context(missing)?
        .map(|entry| entry.map(|item| item.path().join("site-packages")))
        .filter(|result| match result {
            Ok(path) => path.join("contextplay/runtime/worker.py").is_file(),
            Err(_) => true,
        });
    let Some(installed) = installations.next().transpose()? else {
        bail!("{}", missing());
    };
    ensure!(
        installations.next().transpose()?.is_none(),
        "Multiple ContextPlay workers found in .venv. Set worker.pythonpath to the intended site-packages directory"
    );
    worker.pythonpath = installed;
    Ok(())
}
