//! Bounded I/O and process lifetime for trusted local worker attempts.

use crate::{Error, Result};
use std::{
    process::{Command, ExitStatus},
    time::Duration,
};

/// Allocate scratch space without granting access to other host users.
pub(crate) fn scratch() -> Result<tempfile::TempDir> {
    let mut builder = tempfile::Builder::new();
    builder.prefix("contextplay-worker-");
    #[cfg(unix)]
    {
        use std::{fs::Permissions, os::unix::fs::PermissionsExt};
        builder.permissions(Permissions::from_mode(0o700));
    }
    builder.tempdir().map_err(failure)
}

/// Run one worker attempt with a private input file and a bounded response pipe.
#[cfg(any(target_os = "linux", target_os = "macos"))]
pub(crate) fn run(
    command: &mut Command,
    scratch: tempfile::TempDir,
    input: &[u8],
    max_output: usize,
    timeout: Duration,
    timeout_message: &str,
) -> Result<(ExitStatus, Vec<u8>)> {
    use rustix::{
        fs::{OFlags, fcntl_getfl, fcntl_setfl},
        process::{
            Pid, Signal, WaitId, WaitIdOptions, getpgid, getpid, getsid, kill_process_group, waitid,
        },
    };
    use std::{
        io::{self, Read, Seek, Write},
        os::unix::process::CommandExt,
        process::Stdio,
        time::Instant,
    };

    let started = Instant::now();
    let mut stdin = tempfile::tempfile_in(scratch.path())
        .map_err(|error| failure(format_args!("input file: {error}")))?;
    stdin.write_all(input).map_err(failure)?;
    stdin.rewind().map_err(failure)?;
    if started.elapsed() >= timeout {
        return Err(Error::new("BUDGET_EXCEEDED", timeout_message));
    }
    // The customer supervisor owns a fresh session for each CLI invocation.
    // Keep its worker in that group so an outer cancellation reaches both.
    let supervised = std::env::var_os("CONTEXTPLAY_SUPERVISED_WORKER_GROUP").is_some();
    if supervised {
        let own = getpid();
        if getpgid(None).ok() != Some(own) || getsid(None).ok() != Some(own) {
            return Err(failure(
                "supervised worker requires an isolated CLI session",
            ));
        }
    } else {
        command.process_group(0);
    }
    let mut child = command
        .stdin(Stdio::from(stdin))
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|error| failure(format_args!("start: {error}")))?;

    let pid = Pid::from_child(&child);
    let mut stdout = child.stdout.take().expect("piped stdout");
    let mut response = Vec::new();
    let mut buffer = [0; 16_384];
    let mut drain =
        |stdout: &mut std::process::ChildStdout, response: &mut Vec<u8>| -> Result<bool> {
            let available = (max_output + 1 - response.len()).min(buffer.len());
            match stdout.read(&mut buffer[..available]) {
                Ok(0) => Ok(false),
                Ok(count) => {
                    response.extend_from_slice(&buffer[..count]);
                    if response.len() > max_output {
                        return Err(Error::new(
                            "BUDGET_EXCEEDED",
                            "Workflow worker output exceeds the transport capacity",
                        ));
                    }
                    Ok(true)
                }
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => Ok(false),
                Err(error) if error.kind() == io::ErrorKind::Interrupted => Ok(true),
                Err(error) => Err(failure(error)),
            }
        };

    let observe_exit = || {
        waitid(
            WaitId::Pid(pid),
            WaitIdOptions::EXITED | WaitIdOptions::NOHANG | WaitIdOptions::NOWAIT,
        )
    };
    let completed = (|| {
        let flags = fcntl_getfl(&stdout).map_err(failure)?;
        fcntl_setfl(&stdout, flags | OFlags::NONBLOCK).map_err(failure)?;
        loop {
            let remaining = timeout.saturating_sub(started.elapsed());
            if remaining.is_zero() {
                return Err(Error::new("BUDGET_EXCEEDED", timeout_message));
            }
            // Keep the leader unreaped until signaling its original process group.
            match observe_exit() {
                Ok(Some(_)) => return Ok(()),
                Ok(None) => {}
                Err(rustix::io::Errno::INTR) => continue,
                Err(error) => return Err(failure(format_args!("wait: {error}"))),
            }
            if !drain(&mut stdout, &mut response)? {
                std::thread::sleep(remaining.min(Duration::from_millis(5)));
            }
        }
    })();

    let cleanup = if supervised {
        // The supervisor signals the entire group while its CLI leader is
        // still unreaped. The CLI only owns this direct child.
        rustix::process::kill_process(pid, Signal::KILL)
    } else {
        kill_process_group(pid, Signal::KILL)
    };
    match cleanup {
        Ok(()) | Err(rustix::io::Errno::SRCH) => {}
        // Darwin returns EPERM for a group containing only the unreaped
        // leader. The trusted launcher runs all descendants at its own UID.
        #[cfg(target_os = "macos")]
        Err(rustix::io::Errno::PERM) if matches!(observe_exit(), Ok(Some(_))) => {}
        Err(error) => {
            if child.kill().is_ok() {
                let _ = child.wait();
            }
            return Err(failure(format_args!("process group cleanup: {error}")));
        }
    }
    let status = child.wait().map_err(failure)?;
    let result = completed.and_then(|()| {
        // The leader's output is already in the pipe. Avoid waiting for EOF
        // from a descriptor held outside the group.
        while drain(&mut stdout, &mut response)? {}
        Ok((status, response))
    });
    scratch
        .close()
        .map_err(|error| failure(format_args!("scratch cleanup: {error}")))?;
    result
}

#[cfg(not(any(target_os = "linux", target_os = "macos")))]
pub(crate) fn run(
    _command: &mut Command,
    _scratch: tempfile::TempDir,
    _input: &[u8],
    _max_output: usize,
    _timeout: Duration,
    _timeout_message: &str,
) -> Result<(ExitStatus, Vec<u8>)> {
    Err(Error::new(
        "WORKER_ERROR",
        "The local worker requires Linux or macOS process controls",
    ))
}

fn failure(error: impl std::fmt::Display) -> Error {
    Error::new("WORKER_ERROR", format!("Workflow worker failed: {error}"))
}

#[cfg(all(test, any(target_os = "linux", target_os = "macos")))]
mod tests {
    use super::*;
    use std::{fs, time::Instant};

    #[test]
    fn accepts_a_clean_exit_without_descendants() {
        let scratch = tempfile::tempdir().unwrap();
        let mut command = Command::new("/usr/bin/true");
        command.env_clear().current_dir(scratch.path());
        let (status, output) = run(
            &mut command,
            scratch,
            b"",
            8,
            Duration::from_secs(1),
            "deadline",
        )
        .unwrap();
        assert!(status.success());
        assert!(output.is_empty());
    }

    #[test]
    fn clears_scratch_and_stops_descendants_on_exit_or_failure() {
        let fixture = tempfile::tempdir().unwrap();
        for (mode, error) in [
            ("exit", None),
            ("timeout", Some("deadline")),
            ("output", Some("output exceeds")),
        ] {
            let scratch = tempfile::tempdir().unwrap();
            let scratch_path = scratch.path().to_owned();
            let marker = fixture.path().join(mode);
            let mut command = Command::new("/bin/sh");
            command
                .env_clear()
                .current_dir(&scratch_path)
                .args([
                    "-c",
                    r#"
                    (echo ready > started; /bin/sleep 2; echo leaked > "$1") &
                    while [ ! -f started ]; do /bin/sleep 0.01; done
                    case $2 in
                      exit) echo OK ;;
                      timeout) /bin/sleep 10 ;;
                      output) echo 'this exceeds the response budget' ;;
                    esac
                    "#,
                    "worker-test",
                ])
                .arg(&marker)
                .arg(mode);
            let started = Instant::now();
            let result = run(
                &mut command,
                scratch,
                b"private input",
                8,
                Duration::from_secs(1),
                "deadline",
            );
            assert!(started.elapsed() < Duration::from_secs(2));
            match error {
                Some(fragment) => {
                    let error = result.unwrap_err();
                    assert_eq!(error.code, "BUDGET_EXCEEDED");
                    assert!(error.message.contains(fragment), "{error:?}");
                }
                None => {
                    let (status, bytes) = result.unwrap();
                    assert!(status.success());
                    assert_eq!(bytes, b"OK\n");
                }
            }
            assert!(!scratch_path.exists());
        }
        std::thread::sleep(Duration::from_secs(2));
        assert_eq!(fs::read_dir(fixture.path()).unwrap().count(), 0);
    }
}
