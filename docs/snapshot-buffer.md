# Encrypted snapshot buffers

Team snapshot materialization authenticates the existing encrypted blob in its
owned buffer. The plaintext is moved to the front of the same allocation and
passed to the scratch writer only after authentication succeeds.

Publication reads the completed SQLite file into a buffer sized for the
snapshot and its 28-byte AES-GCM envelope. It encrypts the SQLite bytes in
place and writes the nonce and authentication tag into that buffer. The
immutable snapshot writer receives the finished envelope.

Existing snapshots can be read by either implementation. The envelope
contains a 12-byte nonce, ciphertext, and a 16-byte authentication tag.
The associated data still binds the tenant-project scope and snapshot object
ID. Admission still counts the full encrypted envelope alongside scoped
receipt bytes. Receipt, job, and study encryption continue to use their
existing helpers.

Run the compatibility and boundary checks with
`cargo test --locked --bin contextplay snapshot_buffer`. They cover both
directions of compatibility, size arithmetic, and rejection of truncated,
modified, or mis-scoped snapshots. Compare memory usage with the same
optimized split-collector workload before drawing conclusions about peak RSS.

To reduce repeated allocation of slightly larger objects, buffers reserve
64 KiB steps below 1 MiB and 1 MiB steps from that point on. Padding is
never written, charged or shared between requests. Tests check sizes on
both sides of each threshold. The [ARMv8 benchmark](collector-load.md#after-snapshot-and-observation-changes)
uses explicit local compiler flags. Generic builds retain their defaults.
