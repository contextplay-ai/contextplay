# Encrypted release snapshots

The Python and TypeScript SDKs can explicitly persist verified release cache state in a private file. Use a separate caller-managed key containing 32 random bytes encoded as canonical, padded standard Base64. The file store does not fetch a release or verify its signature, expiry or scope. Use the [verified cache and authority methods](signing.md#optional-restart-checkpoints) for application restores. The functions below describe the internal storage contract.

## File format

Version 1 stores the seven bytes `43 50 53 4e 41 50 01`, a 12-byte random nonce, the ciphertext and a final 16-byte authentication tag. AES-256-GCM authenticates the exact ASCII associated data `contextplay.release-snapshot.v1`. The plaintext is a UTF-8 [RFC 8785 JSON object](https://www.rfc-editor.org/rfc/rfc8785) of at most 4 MiB.

`write_snapshot(path, key, value)` and `writeSnapshot(path, key, value)` return a lowercase SHA-256 hex digest of the complete encrypted file. Keep that digest in trusted state separate from the snapshot. Reads require it and will reject an earlier file that has a different digest. A new write produces a new digest, including when the JSON value is unchanged. If the external digest can also be rolled back, the snapshot reader cannot detect that rollback.

## Filesystem

Use a dedicated POSIX directory owned by the current user with mode `0700`. Its ancestors must be trusted. A write creates the containing directory if its immediate parent already exists. Snapshots have mode `0600`. Reads reject links at the file or containing directory and reject special files.

Writers flush a uniquely named temporary file before atomically replacing the destination. They then sync the containing directory and its parent. Concurrent writes can each succeed, and the final rename determines which digest matches the path. Serialize writers when publishing digest updates for a shared path. If cancellation or an error leaves publication uncertain, verify the path against trusted state before using it.

Run the cross-language checks with `npm run build --prefix sdk/typescript` and `node --test tests/snapshots.mjs`.
