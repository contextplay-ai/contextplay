package ai.contextplay;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyFactory;
import java.security.Signature;
import java.security.spec.X509EncodedKeySpec;
import java.util.Arrays;
import java.util.Base64;
import java.util.HexFormat;
import java.util.Objects;
import java.util.regex.Pattern;

/**
 * A bounded HTTP response from the ContextPlay project API.
 *
 * @param status the HTTP status code
 * @param body the original response bytes, including any failure envelope
 * @param etag the HTTP entity tag or an empty string when absent or ambiguous
 * @param signature the detached reference signature or an empty string when absent or ambiguous
 */
public record Response(int status, byte[] body, String etag, String signature) {
    private static final Pattern CHANNEL = Pattern.compile(
            "\\{\"channel\":\"production\",\"generation\":([1-9][0-9]{0,19}),"
                    + "\"manifest\":\"[a-f0-9]{64}\"\\}");
    private static final Pattern TENANT = Pattern.compile("[A-Za-z0-9._-]{1,128}");
    private static final Pattern PROJECT = Pattern.compile("[A-Za-z0-9_-]{1,128}");
    // SubjectPublicKeyInfo header for a 32-byte Ed25519 key (RFC 8410).
    private static final byte[] ED25519_SPKI_PREFIX = HexFormat.of().parseHex("302a300506032b6570032100");
    private static final String CHANNEL_DOMAIN = "ContextPlay\0kit-channel\0v1\0";

    /** Creates a response without a detached signature. */
    public Response(int status, byte[] body, String etag) {
        this(status, body, etag, "");
    }

    public Response {
        body = Objects.requireNonNull(body, "body").clone();
        Objects.requireNonNull(etag, "etag");
        Objects.requireNonNull(signature, "signature");
    }

    /** Returns an independent copy of the response bytes. */
    @Override
    public byte[] body() {
        return body.clone();
    }

    /** Returns whether the response has an HTTP 2xx status. */
    public boolean isSuccessful() {
        return status >= 200 && status < 300;
    }

    /**
     * Verifies the canonical channel body and strong generation ETag with a pinned key.
     * A valid signature authenticates the response and its scope. Callers manage freshness.
     *
     * @param pinnedKey the caller-pinned 32-byte Ed25519 public key
     * @param tenant the independently expected tenant identifier
     * @param project the independently expected project identifier
     * @return whether the channel matches the expected identity
     */
    public boolean verifyKitChannel(byte[] pinnedKey, String tenant, String project) {
        if (status != 200 || pinnedKey == null || pinnedKey.length != 32
                || tenant == null || !TENANT.matcher(tenant).matches()
                || tenant.equals(".") || tenant.equals("..")
                || project == null || !PROJECT.matcher(project).matches()
                || body.length > 160 || signature.length() != 88) {
            return false;
        }
        String index = new String(body, StandardCharsets.US_ASCII);
        var channel = CHANNEL.matcher(index);
        if (!channel.matches()) {
            return false;
        }
        String generation = channel.group(1);
        if (!etag.equals("\"generation-" + generation + "\"")) {
            return false;
        }
        try {
            Long.parseUnsignedLong(generation);
            byte[] detached = Base64.getDecoder().decode(signature);
            if (detached.length != 64 || !Base64.getEncoder().encodeToString(detached).equals(signature)) {
                return false;
            }
            byte[] key = Arrays.copyOf(ED25519_SPKI_PREFIX, ED25519_SPKI_PREFIX.length + 32);
            System.arraycopy(pinnedKey, 0, key, ED25519_SPKI_PREFIX.length, 32);
            var publicKey = KeyFactory.getInstance("Ed25519").generatePublic(new X509EncodedKeySpec(key));
            var verifier = Signature.getInstance("Ed25519");
            verifier.initVerify(publicKey);
            String message = CHANNEL_DOMAIN + "[\"" + tenant + "\",\"" + project + "\"," + index + "]";
            verifier.update(message.getBytes(StandardCharsets.US_ASCII));
            return verifier.verify(detached);
        } catch (IllegalArgumentException | GeneralSecurityException invalid) {
            return false;
        }
    }

    /** Returns a summary without response data or entity tags. */
    @Override
    public String toString() {
        return "Response[status=" + status + ", bytes=" + body.length + "]";
    }
}
