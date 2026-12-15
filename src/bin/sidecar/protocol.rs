//! Bounded authenticated framing for one pure operation per connection.
use aes_gcm::aead::{OsRng, rand_core::RngCore};
use hmac::{Hmac, KeyInit, Mac};
use sha2_11::Sha256;
use std::{io, sync::Arc};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::UnixStream,
    sync::OwnedSemaphorePermit,
};

const HELLO_BYTES: usize = 37;
const NONCE_BYTES: usize = 32;
const MAC_BYTES: usize = 32;
const INPUT_MAX: usize = 262_144;
const PLAN_OUTPUT_MAX: usize = 263_168;
const RENDER_OUTPUT_MAX: usize = 16_777_216;

type Keyed = Hmac<Sha256>;

#[derive(Clone, Copy)]
enum Operation {
    Plan,
    Render,
}

impl Operation {
    fn from_hello(hello: &[u8; HELLO_BYTES]) -> io::Result<Self> {
        if &hello[..4] != b"CP01" {
            return Err(invalid());
        }
        match hello[4] {
            1 => Ok(Self::Plan),
            2 => Ok(Self::Render),
            _ => Err(invalid()),
        }
    }

    fn run(self, input: &[u8]) -> io::Result<Vec<u8>> {
        let output = match self {
            Self::Plan => contextplay_plan::decide_json(input),
            Self::Render => contextplay_plan::render::render_json(input),
        }
        .map_err(|_| invalid())?;
        let limit = match self {
            Self::Plan => PLAN_OUTPUT_MAX,
            Self::Render => RENDER_OUTPUT_MAX,
        };
        if output.len() > limit {
            return Err(invalid());
        }
        Ok(output)
    }
}

fn invalid() -> io::Error {
    io::Error::from(io::ErrorKind::InvalidData)
}

fn mac(key: &[u8; MAC_BYTES], parts: &[&[u8]]) -> Keyed {
    let mut mac = Keyed::new_from_slice(key).expect("fixed-size HMAC key");
    for part in parts {
        mac.update(part);
    }
    mac
}

/// Serve a single authenticated request. Ownership of the permit follows any blocking compute.
pub(super) async fn exchange(
    mut socket: UnixStream,
    key: Arc<[u8; MAC_BYTES]>,
    permit: OwnedSemaphorePermit,
) -> io::Result<()> {
    let mut hello = [0; HELLO_BYTES];
    socket.read_exact(&mut hello).await?;
    let operation = Operation::from_hello(&hello)?;
    let mut server_nonce = [0; NONCE_BYTES];
    OsRng
        .try_fill_bytes(&mut server_nonce)
        .map_err(|_| io::Error::other("Nonce generation failed"))?;
    let challenge = mac(&key, &[b"server", &hello, &server_nonce])
        .finalize()
        .into_bytes();
    socket.write_all(&server_nonce).await?;
    socket.write_all(&challenge).await?;

    let mut length = [0; 4];
    socket.read_exact(&mut length).await?;
    let size = u32::from_be_bytes(length) as usize;
    if size > INPUT_MAX {
        return Err(invalid());
    }
    let mut input = vec![0; size];
    socket.read_exact(&mut input).await?;
    let mut request_tag = [0; MAC_BYTES];
    socket.read_exact(&mut request_tag).await?;
    mac(&key, &[b"request", &hello, &server_nonce, &length, &input])
        .verify_slice(&request_tag)
        .map_err(|_| invalid())?;
    let mut trailing = [0];
    if socket.read(&mut trailing).await? != 0 {
        return Err(invalid());
    }

    // The blocking task holds the permit through rendering and authentication.
    // On success the connection retains it until the response has been sent.
    let (response, _permit) = tokio::task::spawn_blocking(move || {
        let response = operation.run(&input).map(|output| {
            let length = (output.len() as u32).to_be_bytes();
            let tag = mac(
                &key,
                &[
                    b"response",
                    &hello,
                    &server_nonce,
                    &request_tag,
                    &length,
                    &output,
                ],
            )
            .finalize()
            .into_bytes();
            (length, output, tag)
        });
        (response, permit)
    })
    .await
    .map_err(|_| invalid())?;
    let (length, output, response_tag) = response?;
    socket.write_all(&length).await?;
    socket.write_all(&output).await?;
    socket.write_all(&response_tag).await?;
    socket.shutdown().await
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::sync::Semaphore;

    async fn client(
        operation: u8,
        document: &[u8],
        altered_mac: bool,
        trailing: bool,
    ) -> io::Result<Vec<u8>> {
        let key = Arc::new([7; 32]);
        let (mut socket, server) = UnixStream::pair()?;
        let permit = Arc::new(Semaphore::new(1)).acquire_owned().await.unwrap();
        let worker = tokio::spawn(exchange(server, Arc::clone(&key), permit));
        let mut hello = [0; HELLO_BYTES];
        hello[..4].copy_from_slice(b"CP01");
        hello[4] = operation;
        hello[5..].fill(3);
        socket.write_all(&hello).await?;
        let mut challenge = [0; NONCE_BYTES + MAC_BYTES];
        socket.read_exact(&mut challenge).await?;
        let (server_nonce, server_tag) = challenge.split_at(NONCE_BYTES);
        mac(&key, &[b"server", &hello, server_nonce])
            .verify_slice(server_tag)
            .unwrap();
        let length = (document.len() as u32).to_be_bytes();
        let mut tag = mac(&key, &[b"request", &hello, server_nonce, &length, document])
            .finalize()
            .into_bytes();
        if altered_mac {
            tag[0] ^= 1;
        }
        socket.write_all(&length).await?;
        socket.write_all(document).await?;
        socket.write_all(&tag).await?;
        if trailing {
            socket.write_all(b"x").await?;
        }
        socket.shutdown().await?;
        let mut frame = Vec::new();
        socket.read_to_end(&mut frame).await?;
        if altered_mac || trailing {
            assert!(worker.await.unwrap().is_err());
            assert!(frame.is_empty());
            return Ok(frame);
        }
        worker.await.unwrap()?;
        let (length, rest) = frame.split_at(4);
        let size = u32::from_be_bytes(length.try_into().unwrap()) as usize;
        let (response, signature) = rest.split_at(size);
        mac(
            &key,
            &[b"response", &hello, server_nonce, &tag, length, response],
        )
        .verify_slice(signature)
        .unwrap();
        Ok(response.to_vec())
    }

    #[tokio::test]
    async fn sidecar_preserves_pure_operation_bytes() {
        let document = b"{}";
        assert_eq!(
            client(1, document, false, false).await.unwrap(),
            contextplay_plan::decide_json(document).unwrap()
        );
        assert_eq!(
            client(2, document, false, false).await.unwrap(),
            contextplay_plan::render::render_json(document).unwrap()
        );
    }

    #[tokio::test]
    async fn sidecar_rejects_tampering_and_trailing_input() {
        assert!(client(1, b"{}", true, false).await.unwrap().is_empty());
        assert!(client(1, b"{}", false, true).await.unwrap().is_empty());
    }

    #[tokio::test]
    async fn sidecar_rejects_an_unknown_operation_before_sending_a_challenge() {
        let (mut socket, server) = UnixStream::pair().unwrap();
        let permit = Arc::new(Semaphore::new(1)).acquire_owned().await.unwrap();
        let worker = tokio::spawn(exchange(server, Arc::new([7; 32]), permit));
        let mut hello = [0; HELLO_BYTES];
        hello[..4].copy_from_slice(b"CP01");
        hello[4] = 3;
        socket.write_all(&hello).await.unwrap();
        let mut response = Vec::new();
        socket.read_to_end(&mut response).await.unwrap();
        assert!(response.is_empty());
        assert!(worker.await.unwrap().is_err());
    }
}
