//! Restricted local host for the pure ContextPlay planner and renderer.
#![forbid(unsafe_code)]

#[path = "sidecar/protocol.rs"]
mod protocol;

use base64::{Engine, engine::general_purpose::STANDARD};
use clap::Parser;
use rustix::{fs::Mode, process};
use serde::Deserialize;
use std::{
    fs::{self, File},
    io::{self, Read},
    os::unix::{
        fs::{FileTypeExt, MetadataExt, PermissionsExt},
        net::UnixListener as StdUnixListener,
    },
    path::{Component, Path, PathBuf},
    process::ExitCode,
    sync::Arc,
    time::Duration,
};
use tokio::{
    net::UnixListener,
    signal::unix::{SignalKind, signal},
    sync::Semaphore,
    task::JoinSet,
    time::timeout,
};

const MAX_CONFIG: u64 = 65536;
const MAX_CONNECTIONS: usize = 32;
const DRAIN_TIMEOUT: Duration = Duration::from_secs(5);
const COMPUTE_SHUTDOWN: Duration = Duration::from_millis(100);

#[derive(Parser)]
struct Args {
    #[arg(long)]
    config: PathBuf,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    socket: PathBuf,
    key_env: String,
    max_connections: usize,
    timeout_ms: u64,
}

impl Config {
    fn load(path: &Path) -> Option<(Self, Arc<[u8; 32]>)> {
        if !fs::metadata(path).ok()?.is_file() {
            return None;
        }
        let file = File::open(path).ok()?;
        if !file.metadata().ok()?.is_file() {
            return None;
        }
        let mut bytes = Vec::new();
        file.take(MAX_CONFIG + 1).read_to_end(&mut bytes).ok()?;
        if bytes.len() as u64 > MAX_CONFIG {
            return None;
        }
        let config: Self = serde_yaml::from_slice(&bytes).ok()?;
        if !config.socket.is_absolute()
            || !(1..=MAX_CONNECTIONS).contains(&config.max_connections)
            || !(1..=60000).contains(&config.timeout_ms)
            || !(1..=128).contains(&config.key_env.len())
            || !config
                .key_env
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_')
        {
            return None;
        }
        let encoded = std::env::var(&config.key_env).ok()?;
        if encoded.len() != 44 {
            return None;
        }
        let secret: [u8; 32] = STANDARD.decode(&encoded).ok()?.try_into().ok()?;
        if STANDARD.encode(secret) != encoded {
            return None;
        }
        Some((config, Arc::new(secret)))
    }
}

struct SocketPath {
    path: PathBuf,
    directory: PathBuf,
    directory_id: (u64, u64),
    socket_id: (u64, u64),
    uid: u32,
}

fn identity(meta: &fs::Metadata) -> (u64, u64) {
    (meta.dev(), meta.ino())
}

fn private_directory(path: &Path, uid: u32) -> io::Result<fs::Metadata> {
    let meta = fs::symlink_metadata(path)?;
    if !meta.is_dir() || meta.uid() != uid || meta.permissions().mode() & 0o7777 != 0o700 {
        return Err(io::Error::from(io::ErrorKind::PermissionDenied));
    }
    Ok(meta)
}

impl SocketPath {
    fn bind(path: &Path, uid: u32) -> io::Result<(StdUnixListener, Self)> {
        let parent = path
            .parent()
            .ok_or(io::Error::from(io::ErrorKind::InvalidInput))?;
        if !path.is_absolute()
            || path.file_name().is_none()
            || path.components().any(|part| part == Component::ParentDir)
            || parent.canonicalize()? != parent
        {
            return Err(io::Error::from(io::ErrorKind::InvalidInput));
        }
        let directory_id = identity(&private_directory(parent, uid)?);
        match fs::symlink_metadata(path) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => (),
            Err(error) => return Err(error),
            Ok(_) => return Err(io::Error::from(io::ErrorKind::AddrInUse)),
        }
        let listener = StdUnixListener::bind(path)?;
        let meta = fs::symlink_metadata(path)?;
        if !meta.file_type().is_socket()
            || meta.uid() != uid
            || meta.permissions().mode() & 0o7777 != 0o600
            || identity(&private_directory(parent, uid)?) != directory_id
        {
            return Err(io::Error::from(io::ErrorKind::PermissionDenied));
        }
        let endpoint = Self {
            path: path.to_owned(),
            directory: parent.to_owned(),
            directory_id,
            socket_id: identity(&meta),
            uid,
        };
        listener.set_nonblocking(true)?;
        Ok((listener, endpoint))
    }
}

impl Drop for SocketPath {
    fn drop(&mut self) {
        let parent_matches = private_directory(&self.directory, self.uid)
            .is_ok_and(|meta| identity(&meta) == self.directory_id)
            && self
                .directory
                .canonicalize()
                .is_ok_and(|path| path == self.directory);
        if parent_matches
            && fs::symlink_metadata(&self.path).is_ok_and(|meta| {
                meta.file_type().is_socket()
                    && meta.uid() == self.uid
                    && identity(&meta) == self.socket_id
            })
        {
            let _ = fs::remove_file(&self.path);
        }
    }
}

async fn serve(
    listener: StdUnixListener,
    config: &Config,
    key: Arc<[u8; 32]>,
    uid: u32,
) -> io::Result<()> {
    let listener = UnixListener::from_std(listener)?;
    let mut terminate = signal(SignalKind::terminate())?;
    let mut interrupt = signal(SignalKind::interrupt())?;
    let permits = Arc::new(Semaphore::new(config.max_connections));
    let deadline = Duration::from_millis(config.timeout_ms);
    let mut tasks = JoinSet::new();
    eprintln!("ContextPlay sidecar ready");
    let outcome = loop {
        tokio::select! {
            biased;
            _ = terminate.recv() => break Ok(()),
            _ = interrupt.recv() => break Ok(()),
            _ = tasks.join_next(), if !tasks.is_empty() => {},
            accepted = async {
                let permit = Arc::clone(&permits).acquire_owned().await
                    .map_err(|_| io::Error::from(io::ErrorKind::BrokenPipe))?;
                let (socket, _) = listener.accept().await?;
                Ok::<_, io::Error>((socket,permit))
            } => {
                let (socket,permit) = match accepted {
                    Ok(accepted) => accepted,
                    Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                    Err(error) => break Err(error),
                };
                if socket.peer_cred().is_ok_and(|credential| credential.uid() == uid) {
                    let key = Arc::clone(&key);
                    tasks.spawn(async move {
                        let _ = timeout(deadline,protocol::exchange(socket,key,permit)).await;
                    });
                }
            }
        }
    };
    drop(listener);
    let _ = timeout(DRAIN_TIMEOUT, async {
        while tasks.join_next().await.is_some() {}
    })
    .await;
    outcome
}

fn start(args: Args) -> Result<(), &'static str> {
    let (config, key) = Config::load(&args.config).ok_or("invalid settings")?;
    let uid = process::geteuid().as_raw();

    // Set before spawning threads, so bind creates a 0600 socket without a
    // separate chmod that could follow a replaced directory entry.
    process::umask(Mode::from_bits_truncate(0o177));
    let (listener, _endpoint) =
        SocketPath::bind(&config.socket, uid).map_err(|_| "socket unavailable")?;
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .max_blocking_threads(config.max_connections)
        .enable_all()
        .build()
        .map_err(|_| "runtime unavailable")?;
    let result = runtime.block_on(serve(listener, &config, key, uid));
    runtime.shutdown_timeout(COMPUTE_SHUTDOWN);
    result.map_err(|_| "listener unavailable")
}

fn main() -> ExitCode {
    // The pure engines can see request bytes. Even a panic hook must never log them.
    std::panic::set_hook(Box::new(|_| {}));
    let result = match Args::try_parse() {
        Ok(args) => start(args),
        Err(error)
            if matches!(
                error.kind(),
                clap::error::ErrorKind::DisplayHelp | clap::error::ErrorKind::DisplayVersion
            ) =>
        {
            error.exit()
        }
        Err(_) => Err("invalid arguments"),
    };
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(reason) => {
            eprintln!("ContextPlay sidecar failed ({reason})");
            ExitCode::FAILURE
        }
    }
}
