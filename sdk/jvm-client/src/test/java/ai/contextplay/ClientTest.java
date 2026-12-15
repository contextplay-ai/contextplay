package ai.contextplay;

import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.security.KeyPairGenerator;
import java.security.Signature;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Base64;
import java.util.List;
import java.util.concurrent.Callable;
import java.util.concurrent.CancellationException;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

/** Exercises the HTTP transport and scoped execution against a disposable server. */
public final class ClientTest {
    private static final int OVERLAP = 50;
    private static final byte[] OBJECT = bytes("{}");
    private static final byte[] CONFLICT = bytes("{\"code\":\"STALE_GENERATION\"}");

    private ClientTest() {}

    private static byte[] bytes(String text) {
        return text.getBytes(StandardCharsets.UTF_8);
    }

    private static byte[] draft(int index) {
        return bytes("{\"draft\":\"題名 " + index + " \\\\ line\"}");
    }

    private static String text(Response response) {
        return new String(response.body(), StandardCharsets.UTF_8);
    }

    private static void check(boolean condition, String message) {
        if (!condition) {
            throw new AssertionError(message);
        }
    }

    private static void expect(Class<? extends Exception> type, Callable<?> action) throws Exception {
        try {
            action.call();
        } catch (Exception failure) {
            if (!type.isInstance(failure)) {
                throw failure;
            }
            return;
        }
        throw new AssertionError("expected " + type.getSimpleName());
    }

    private static void await(CountDownLatch latch) throws InterruptedException {
        check(latch.await(15, TimeUnit.SECONDS), "fixture timed out");
    }

    private static void send(HttpExchange request, int code, byte[] body) throws IOException {
        request.sendResponseHeaders(code, body.length);
        request.getResponseBody().write(body);
    }

    private record Fixture(CountDownLatch arrived, CountDownLatch[] release,
                           CountDownLatch[] cancelled, AtomicInteger[] visits, AtomicInteger traps) {
        private Fixture() {
            this(new CountDownLatch(OVERLAP), new CountDownLatch[OVERLAP],
                    new CountDownLatch[OVERLAP], new AtomicInteger[OVERLAP], new AtomicInteger());
            for (int i = 0; i < OVERLAP; i++) {
                release[i] = new CountDownLatch(1);
                cancelled[i] = new CountDownLatch(1);
                visits[i] = new AtomicInteger();
            }
        }

        private void handle(HttpExchange request) throws IOException {
            try (request) {
                String path = request.getRequestURI().getRawPath();
                String[] parts = path.split("/");
                check(parts.length >= 5 && path.startsWith("/v1/projects/"), "invalid path");
                String project = parts[3];
                var headers = request.getRequestHeaders();
                byte[] body = request.getRequestBody().readAllBytes();
                if (path.endsWith("/channels/production") || project.equals("reference-conflict")) {
                    check(List.of("kit-v1").equals(headers.get("X-ContextPlay-Contract")),
                            "missing reference profile");
                    if (path.endsWith("/channels/production")) {
                        request.getResponseHeaders().set("X-ContextPlay-Contract", "kit-v1");
                    }
                } else {
                    check(headers.get("X-ContextPlay-Contract") == null, "profile leaked to live operation");
                }
                if (project.startsWith("parallel-")) {
                    int index = Integer.parseInt(project.substring("parallel-".length()));
                    try {
                        check(parts.length == 5 && parts[4].equals("drafts"), "wrong draft route");
                        check(request.getRequestMethod().equals("POST"), "wrong draft method");
                        check(("Bearer fixture-" + index).equals(headers.getFirst("Authorization")),
                                "bearer scope mismatch");
                        check(("draft-key-" + index).equals(headers.getFirst("Idempotency-Key")),
                                "wrong draft key");
                        check("application/json".equals(headers.getFirst("Content-Type")),
                                "wrong draft content type");
                        check(Arrays.equals(draft(index), body), "draft payload scope mismatch");
                        visits[index].incrementAndGet();
                    } finally {
                        arrived.countDown();
                    }
                    try {
                        await(release[index]);
                        send(request, 200, body);
                    } catch (InterruptedException interrupted) {
                        Thread.currentThread().interrupt();
                    } catch (IOException disconnected) {
                        if (index % 10 != 0) {
                            throw disconnected;
                        }
                    }
                    return;
                }
                switch (project) {
                    case "conflict", "reference-conflict" -> {
                        check(path.endsWith("/channels/production/transitions")
                                && "POST".equals(request.getRequestMethod()), "wrong transition route");
                        String match = headers.getFirst("If-Match");
                        boolean valid = project.equals("conflict")
                                ? "1".equals(match) || "18446744073709551615".equals(match)
                                : "\"ref-v1\"".equals(match);
                        check(valid, "missing condition");
                        check("change-key".equals(headers.getFirst("Idempotency-Key")), "missing key");
                        check(Arrays.equals(OBJECT, body), "wrong transition body");
                        request.getResponseHeaders().set("ETag", "\"2\"");
                        send(request, 412, CONFLICT);
                    }
                    case "redirect" -> {
                        request.getResponseHeaders().set("Location", "/v1/projects/trap/workspace");
                        send(request, 302, OBJECT);
                    }
                    case "trap" -> {
                        traps.incrementAndGet();
                        send(request, 400, OBJECT);
                    }
                    case "wrong-status" -> send(request, 201, OBJECT);
                    case "oversize" -> {
                        request.sendResponseHeaders(200, 0);
                        byte[] block = new byte[1024 * 1024];
                        try {
                            for (int i = 0; i < 33; i++) {
                                request.getResponseBody().write(block);
                            }
                        } catch (IOException disconnected) {
                            // Reaching the body limit can close the connection.
                        }
                    }
                    default -> {
                        check(("Bearer fixture-" + project).equals(headers.getFirst("Authorization")),
                                "bearer scope mismatch");
                        check("GET".equals(request.getRequestMethod()) && body.length == 0
                                && headers.getFirst("Idempotency-Key") == null
                                && headers.getFirst("If-Match") == null, "wrong read request");
                        send(request, 200, bytes(project));
                    }
                }
            }
        }
    }

    private static void scopeChecks(Client client, Client second) throws Exception {
        expect(IllegalStateException.class, client::workspace);
        expect(IllegalStateException.class, () -> client.capture(client::workspace));
        expect(IllegalArgumentException.class, () -> client.where("../bad", "fixture", client::workspace));
        expect(IllegalArgumentException.class, () -> client.where("outer", "x\r\ny", client::workspace));
        try (var worker = Executors.newSingleThreadExecutor()) {
            var captured = client.where("outer", "fixture-outer", () -> {
                var inner = client.where("inner", "fixture-inner", () -> client.capture(client::workspace));
                expect(IOException.class, () -> client.where("unused", "fixture-unused", () -> {
                    throw new IOException("callback failed");
                }));
                check("outer".equals(text(client.workspace())), "nested scope not restored");
                expect(IllegalStateException.class, second::workspace);
                expect(IllegalStateException.class, () -> second.capture(second::workspace));
                worker.submit(() -> {
                    expect(IllegalStateException.class, client::workspace);
                    return null;
                }).get();
                return inner;
            });
            check("inner".equals(text(worker.submit(captured).get())), "callback scope missing");
            worker.submit(() -> {
                expect(IllegalStateException.class, client::workspace);
                return null;
            }).get();
        }
        expect(IllegalStateException.class, client::workspace);
        client.where("live.project", "fixture-live.project", () -> {
            check("live.project".equals(text(client.workspace())), "live project rejected interior dot");
            expect(IllegalArgumentException.class, () -> client.referenceChannel("production"));
            return null;
        });
        check("outer".equals(text(client.where("outer", "fixture-outer",
                () -> client.referenceChannel("production")))), "reference project rejected valid identifier");
    }

    private static void transportChecks(Client client, Fixture fixture) throws Exception {
        for (String invalid : List.of("http://example.invalid", "ftp://127.0.0.1",
                "https://user:secret@example.invalid", "https://example.invalid/subpath",
                "https://example.invalid?query=bad", "https://example.invalid/#bad")) {
            expect(IllegalArgumentException.class, () -> new Client(invalid));
        }
        Response conflict = client.where("conflict", "fixture-conflict",
                () -> client.transition(OBJECT, "change-key", "1"));
        check(conflict.status() == 412 && !conflict.isSuccessful() && conflict.etag().equals("\"2\""),
                "error status or ETag lost");
        check(client.where("conflict", "fixture-conflict",
                () -> client.transition(OBJECT, "change-key", "18446744073709551615")).status() == 412,
                "maximum unsigned generation rejected");
        check(client.where("reference-conflict", "fixture-reference-conflict",
                () -> client.referenceTransition("production", OBJECT, "change-key", "\"ref-v1\""))
                .status() == 412, "strong reference ETag rejected");
        conflict.body()[0] = 0;
        check(Arrays.equals(conflict.body(), CONFLICT), "failure body lost or mutated");
        check(!conflict.toString().contains("STALE_GENERATION"), "response summary exposed body");
        check(client.where("redirect", "fixture-redirect", client::workspace).status() == 302,
                "followed redirect");
        expect(IOException.class, () -> client.where("wrong-status", "fixture-wrong-status", client::workspace));
        expect(IOException.class, () -> client.where("oversize", "fixture-oversize", client::workspace));
        client.where("trap", "fixture-trap", () -> {
            expect(IllegalArgumentException.class, () -> client.experiment("%2e%2e"));
            expect(IllegalArgumentException.class, () -> client.preview(OBJECT, "key\r\n"));
            expect(IllegalArgumentException.class, () -> client.transition(OBJECT, "key", "bad\ncondition"));
            expect(IllegalArgumentException.class, () -> client.preview(OBJECT, "key with space"));
            expect(IllegalArgumentException.class,
                    () -> client.transition(OBJECT, "key", "18446744073709551616"));
            expect(IllegalArgumentException.class, () -> client.transition(OBJECT, "key", "W/\"v1\""));
            Thread.currentThread().interrupt();
            expect(InterruptedException.class, client::workspace);
            return null;
        });
        check(fixture.traps.get() == 0, "redirect, invalid argument or cancelled call reached fixture");
    }

    private static void signatureChecks() throws Exception {
        var key = KeyPairGenerator.getInstance("Ed25519").generateKeyPair();
        byte[] encoded = key.getPublic().getEncoded();
        byte[] pinned = Arrays.copyOfRange(encoded, encoded.length - 32, encoded.length);
        String manifest = "a".repeat(64);
        String index = "{\"channel\":\"production\",\"generation\":3,\"manifest\":\"" + manifest + "\"}";
        var signer = Signature.getInstance("Ed25519");
        signer.initSign(key.getPrivate());
        signer.update(bytes("ContextPlay\0kit-channel\0v1\0[\"tenant.a\",\"studio\"," + index + "]"));
        String signature = Base64.getEncoder().encodeToString(signer.sign());
        String etag = "\"generation-3\"";
        var valid = new Response(200, bytes(index), etag, signature);
        check(valid.verifyKitChannel(pinned, "tenant.a", "studio"), "valid signature refused");
        check(!valid.verifyKitChannel(pinned, "tenant.b", "studio"), "wrong tenant accepted");
        check(!valid.verifyKitChannel(pinned, "tenant.a", "elsewhere"), "wrong project accepted");
        check(!valid.verifyKitChannel(new byte[32], "tenant.a", "studio"), "wrong key accepted");

        for (Response invalid : List.of(new Response(200, bytes(index), etag),
                new Response(200, bytes(index), "W/" + etag, signature),
                new Response(200, bytes(index), "\"generation-2\"", signature),
                new Response(200, bytes(index + "\n"), etag, signature),
                new Response(200, bytes(index.replace(manifest, "b".repeat(64))), etag, signature),
                new Response(304, new byte[0], etag, signature))) {
            check(!invalid.verifyKitChannel(pinned, "tenant.a", "studio"),
                    "unauthenticated channel was accepted");
        }
    }

    private static void overlapping(Client client, Fixture fixture) throws Exception {
        try (var workers = Executors.newVirtualThreadPerTaskExecutor()) {
            List<Future<Response>> calls = new ArrayList<>();
            try {
                for (int i = 0; i < OVERLAP; i++) {
                    int index = i;
                    calls.add(workers.submit(() -> {
                        try {
                            return client.where("parallel-" + index, "fixture-" + index,
                                    () -> client.draft(draft(index), "draft-key-" + index));
                        } catch (InterruptedException interrupted) {
                            expect(IllegalStateException.class, client::workspace);
                            fixture.cancelled[index].countDown();
                            throw interrupted;
                        }
                    }));
                }
                await(fixture.arrived);
                for (int i = OVERLAP - 1; i >= 0; i--) {
                    var call = calls.get(i);
                    if (i % 10 == 0) {
                        check(call.cancel(true), "cancellation raced a reply");
                        expect(CancellationException.class, call::get);
                        await(fixture.cancelled[i]);
                        fixture.release[i].countDown();
                    } else {
                        fixture.release[i].countDown();
                        Response result = call.get(15, TimeUnit.SECONDS);
                        check(result.isSuccessful() && Arrays.equals(result.body(), draft(i)),
                                "draft response crossed scope boundaries");
                    }
                }
                for (AtomicInteger count : fixture.visits) {
                    check(count.get() == 1, "missing or repeated request");
                }
            } finally {
                for (CountDownLatch latch : fixture.release) {
                    latch.countDown();
                }
                for (Future<Response> call : calls) {
                    call.cancel(true);
                }
            }
        }
    }

    /** Runs all cases with a JDK and no external services. */
    public static void main(String[] args) throws Exception {
        signatureChecks();
        var fixture = new Fixture();
        var server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 64);
        try (var handlers = Executors.newVirtualThreadPerTaskExecutor()) {
            server.setExecutor(handlers);
            server.createContext("/", fixture::handle);
            server.start();
            String origin = "http://127.0.0.1:" + server.getAddress().getPort();
            try (var client = new Client(origin); var second = new Client(origin)) {
                scopeChecks(client, second);
                transportChecks(client, fixture);
                overlapping(client, fixture);
            } finally {
                server.stop(0);
            }
        }
        System.getLogger(ClientTest.class.getName()).log(System.Logger.Level.INFO, "JVM client checks passed");
    }
}
