package ai.contextplay;

import java.io.IOException;
import java.net.URI;
import java.net.URISyntaxException;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.net.http.HttpTimeoutException;
import java.time.Duration;
import java.util.Arrays;
import java.util.List;
import java.util.Objects;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.regex.Pattern;

/** A reusable HTTP transport for the generated ContextPlay project operations. */
public final class Client extends Operations implements AutoCloseable {
    private static final Pattern PROJECT = Pattern.compile("[A-Za-z0-9._-]{1,128}");
    private static final Pattern REFERENCE_PROJECT = Pattern.compile("[A-Za-z0-9_-]{1,128}");
    private static final Pattern SEGMENT = Pattern.compile("[A-Za-z0-9._:-]{1,128}");
    private static final Pattern TOKEN = Pattern.compile("[A-Za-z0-9._~+/-]++=*");
    private static final Pattern KEY = Pattern.compile("[!-~]{0,128}");
    private static final Pattern STRONG_ETAG = Pattern.compile("\"[!#-~]{1,126}\"");
    private static final Pattern GENERATION = Pattern.compile("[0-9]{1,20}");
    private static final Duration TOTAL_TIMEOUT = Duration.ofSeconds(30);
    private static final String CONTRACT_HEADER = "X-ContextPlay-Contract";
    private static final String KIT_CONTRACT = "kit-v1";
    private static final String SIGNATURE_HEADER = "X-ContextPlay-Signature";
    private static final long MAX_RESPONSE_BYTES = 32L * 1024 * 1024;

    // The scope is accessible only through this class and must not be logged.
    private static final class Scope {
        private final String project;
        private final String token;

        private Scope(String project, String token) {
            this.project = project;
            this.token = token;
        }
    }

    private final ScopedValue<Scope> credentials = ScopedValue.newInstance();
    private final URI origin;
    private final HttpClient http;

    /**
     * Opens a client for a trusted HTTPS origin or an HTTP loopback literal.
     *
     * @param baseUrl the scheme, host and optional port of the service
     * @throws IllegalArgumentException if the origin is invalid
     */
    public Client(String baseUrl) {
        origin = validateOrigin(baseUrl);
        http = HttpClient.newBuilder()
                .connectTimeout(Duration.ofSeconds(5))
                .followRedirects(HttpClient.Redirect.NEVER)
                .proxy(HttpClient.Builder.NO_PROXY)
                .build();
    }

    /**
     * Calls an action within the given project and bearer scope.
     *
     * @param project the project identifier
     * @param token the bearer token without the scheme prefix
     * @param action the action to call
     * @param <T> the action's result type
     * @return the action's result
     * @throws Exception if the action fails
     */
    public <T> T where(String project, String token, Callable<T> action) throws Exception {
        if (project == null || !PROJECT.matcher(project).matches() || dotSegment(project)) {
            throw new IllegalArgumentException("invalid project identifier");
        }
        if (token == null || token.length() > 8192 || !TOKEN.matcher(token).matches()) {
            throw new IllegalArgumentException("invalid bearer token");
        }
        Objects.requireNonNull(action, "action");
        return ScopedValue.where(credentials, new Scope(project, token)).call(action::call);
    }

    /**
     * Captures the current project and bearer scope for an explicitly handed-off action.
     * The returned callback holds the bearer and should be used as a credential.
     *
     * @param action the action to call on the receiving thread
     * @param <T> the action's result type
     * @return a callback that binds the captured scope for its duration
     * @throws IllegalStateException if no project scope is bound
     */
    public <T> Callable<T> capture(Callable<T> action) {
        Scope scope = currentScope();
        Objects.requireNonNull(action, "action");
        return () -> ScopedValue.where(credentials, scope).call(action::call);
    }

    @Override
    boolean referenceProject() {
        return REFERENCE_PROJECT.matcher(currentScope().project).matches();
    }

    private Scope currentScope() {
        if (!credentials.isBound()) {
            throw new IllegalStateException("ContextPlay project scope required");
        }
        return credentials.get();
    }

    private static URI validateOrigin(String baseUrl) {
        URI value;
        try {
            value = new URI(Objects.requireNonNull(baseUrl, "baseUrl"));
        } catch (URISyntaxException invalid) {
            throw new IllegalArgumentException("invalid service origin");
        }
        String host = value.getHost();
        String scheme = value.getScheme();
        boolean secure = "https".equalsIgnoreCase(scheme);
        boolean local = "http".equalsIgnoreCase(scheme)
                && ("127.0.0.1".equals(host) || "[::1]".equals(host));
        if ((!secure && !local) || host == null || value.getPort() == 0
                || value.getPort() > 65535 || value.getRawUserInfo() != null
                || value.getRawQuery() != null || value.getRawFragment() != null
                || !(value.getRawPath().isEmpty() || value.getRawPath().equals("/"))) {
            throw new IllegalArgumentException("invalid service origin");
        }
        return value;
    }

    private static boolean dotSegment(String value) {
        return value.equals(".") || value.equals("..");
    }

    private static boolean validMatch(String value) {
        if (value.isEmpty() || STRONG_ETAG.matcher(value).matches()) {
            return true;
        }
        if (!GENERATION.matcher(value).matches()) {
            return false;
        }
        try {
            Long.parseUnsignedLong(value);
            return true;
        } catch (NumberFormatException outOfRange) {
            return false;
        }
    }

    @Override
    protected Response request(
            String method, String[] path, byte[] body, String key, String etag,
            boolean kit, int... statuses)
            throws IOException, InterruptedException {
        Scope scope = currentScope();
        StringBuilder route = new StringBuilder("/v1/projects/").append(scope.project);
        for (String segment : path) {
            if (segment == null || !SEGMENT.matcher(segment).matches()
                    || dotSegment(segment)) {
                throw new IllegalArgumentException("invalid API path segment");
            }
            route.append('/').append(segment);
        }
        HttpRequest.Builder request = HttpRequest.newBuilder(origin.resolve(route.toString()))
                .timeout(TOTAL_TIMEOUT)
                .header("Authorization", "Bearer " + scope.token)
                .header("Accept", "application/json");
        if (kit) {
            request.header(CONTRACT_HEADER, KIT_CONTRACT);
        }
        if (key == null || !KEY.matcher(key).matches()) {
            throw new IllegalArgumentException("invalid Idempotency-Key header");
        }
        if (etag == null || !validMatch(etag)) {
            throw new IllegalArgumentException("invalid If-Match header");
        }
        if (!key.isEmpty()) {
            request.header("Idempotency-Key", key);
        }
        if (!etag.isEmpty()) {
            request.header("If-Match", etag);
        }
        if (body == null) {
            request.method(method, HttpRequest.BodyPublishers.noBody());
        } else {
            request.header("Content-Type", "application/json")
                    .method(method, HttpRequest.BodyPublishers.ofByteArray(body.clone()));
        }

        if (Thread.interrupted()) {
            throw new InterruptedException("ContextPlay request interrupted");
        }

        var pending = http.sendAsync(request.build(),
                HttpResponse.BodyHandlers.limiting(HttpResponse.BodyHandlers.ofByteArray(),
                        MAX_RESPONSE_BYTES));
        HttpResponse<byte[]> response;
        try {
            // This wait includes the response body, including on HTTP runtimes
            // that apply the request timeout only through receipt of headers.
            response = pending.get(TOTAL_TIMEOUT.toMillis(), TimeUnit.MILLISECONDS);
        } catch (InterruptedException interrupted) {
            pending.cancel(true);
            throw interrupted;
        } catch (TimeoutException timeout) {
            pending.cancel(true);
            throw new HttpTimeoutException("ContextPlay response deadline exceeded");
        } catch (ExecutionException failed) {
            if (failed.getCause() instanceof HttpTimeoutException) {
                throw new HttpTimeoutException("ContextPlay response deadline exceeded");
            }
            throw new IOException("ContextPlay HTTP exchange failed");
        }

        String tag = response.headers().firstValue("ETag").orElse("");
        String signature = "";
        if (kit) {
            if (response.headers().allValues("ETag").size() != 1) {
                tag = "";
            }
            List<String> signatures = response.headers().allValues(SIGNATURE_HEADER);
            if (signatures.size() == 1) {
                signature = signatures.getFirst();
            }
        }
        Response result = new Response(response.statusCode(), response.body(), tag, signature);
        if (result.isSuccessful()) {
            if (kit && !response.headers().allValues(CONTRACT_HEADER).equals(List.of(KIT_CONTRACT))) {
                throw new IOException("ContextPlay response does not match the operation contract");
            }
            if (Arrays.stream(statuses).noneMatch(status -> result.status() == status)) {
                throw new IOException("unexpected ContextPlay success status " + result.status());
            }
        }
        return result;
    }

    /** Releases the underlying HTTP connection pool. */
    @Override
    public void close() {
        http.close();
    }
}
