import ai.contextplay.Client;
import ai.contextplay.ObservationRecorder;
import java.io.IOException;
import java.net.URI;
import java.util.regex.Pattern;

/** Publishes observations from a synthetic application run to a disposable loopback service. */
final class Observe {
    private static final Pattern LOOPBACK = Pattern.compile("http://(?:127\\.0\\.0\\.1|\\[::1\\]):[0-9]{1,5}/?");
    private static final Pattern KEY = Pattern.compile("[!-~]{1,128}");

    public static void main(String[] args) throws Exception {
        if (args.length != 2 || !LOOPBACK.matcher(args[0]).matches()) {
            throw new IllegalArgumentException("expected loopback origin and run identifier");
        }
        int port = URI.create(args[0]).getPort();
        if (port < 1 || port > 65_535) {
            throw new IllegalArgumentException("invalid loopback port");
        }
        String token = System.getenv("TEST_TOKEN");
        String key = System.getenv("TEST_KEY");
        if (token == null || token.isEmpty() || key == null || !KEY.matcher(key).matches()) {
            throw new IllegalArgumentException("test credentials required");
        }

        var recorder = new ObservationRecorder(args[1]);
        String answer = recorder.where(() -> ObservationRecorder.agent("writer", () -> {
            String fact = ObservationRecorder.tool("lookup", () -> "synthetic fixture fact");
            return ObservationRecorder.model("answer", () -> {
                var transientFailure = new IOException("synthetic provider failure");
                try {
                    ObservationRecorder.providerAttempt(() -> {
                        throw transientFailure;
                    });
                    throw new AssertionError("expected first attempt to throw");
                } catch (IOException failure) {
                    if (failure != transientFailure) {
                        throw failure;
                    }
                }
                return ObservationRecorder.providerAttempt(() -> "answer from " + fact);
            });
        }));
        if (!answer.equals("answer from synthetic fixture fact") || recorder.droppedEvents() != 0) {
            throw new AssertionError("unexpected synthetic application result");
        }
        byte[] batch = recorder.snapshot().orElseThrow();
        try (var client = new Client(args[0])) {
            var response = client.where("studio", token, () -> client.observeWorkflow("research", batch, key));
            if (!response.isSuccessful()) {
                throw new IOException("observation submission failed with HTTP " + response.status());
            }
        }
        System.out.write(batch);
        System.out.flush();
    }
}
