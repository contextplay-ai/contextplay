package ai.contextplay;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.concurrent.Callable;
import java.util.concurrent.CancellationException;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;

/** Exercises native observation using application callbacks and no external services. */
public final class ObserverTest {
    private static final String PRIVATE_VALUE = "synthetic secret response";

    private ObserverTest() {}

    private static void check(boolean condition, String message) {
        if (!condition) {
            throw new AssertionError(message);
        }
    }

    private static String json(ObservationRecorder recorder) {
        return new String(recorder.snapshot().orElseThrow(), StandardCharsets.UTF_8);
    }

    private static List<String> events(ObservationRecorder recorder) {
        String batch = json(recorder);
        check(batch.startsWith("{\"events\":[{") && batch.endsWith("}]}"), "invalid batch wrapper");
        return List.of(batch.substring(11, batch.length() - 2).split("(?<=\\}),(?=\\{)"));
    }

    private static boolean token(String event, String key, String value) {
        return event.contains("\"" + key + "\":\"" + value + "\"");
    }

    private static String field(String event, String key) {
        var match = Pattern.compile("\"" + key + "\":\"([^\"]+)\"").matcher(event);
        check(match.find(), "missing " + key);
        return match.group(1);
    }

    private static String event(List<String> events, String kind) {
        return events.stream().filter(value -> token(value, "kind", kind)).findFirst().orElseThrow();
    }

    private static void await(CountDownLatch latch) throws InterruptedException {
        check(latch.await(10, TimeUnit.SECONDS), "observer fixture timed out");
    }

    private static void expectSame(Throwable wanted, Callable<?> call) throws Exception {
        try {
            call.call();
        } catch (Throwable failure) {
            check(failure == wanted, "observation changed the application exception");
            return;
        }
        throw new AssertionError("expected application failure");
    }

    private static void nestedCallbacks() throws Exception {
        var recorder = new ObservationRecorder("test.workflow-1");
        var payload = new Object();
        var error = new IOException(PRIVATE_VALUE);
        var result = recorder.where(() -> ObservationRecorder.graph("studio", () ->
                ObservationRecorder.agent("writer", () -> {
                    check(ObservationRecorder.tool("search", () -> PRIVATE_VALUE).equals(PRIVATE_VALUE),
                            "tool value changed");
                    return ObservationRecorder.model("answer", () -> {
                        expectSame(error, () -> ObservationRecorder.providerAttempt(() -> { throw error; }));
                        return ObservationRecorder.providerAttempt(() -> payload);
                    });
                })));
        check(result == payload, "model value changed");
        List<String> events = events(recorder);
        check(events.size() == 6 && recorder.droppedEvents() == 0, "nested callback count changed");
        var ids = new HashSet<String>();
        for (String event : events) {
            check(event.contains("\"format\":1,") && token(event, "framework", "jvm")
                    && token(event, "fidelity", "metadata") && token(event, "run_id", "test.workflow-1"),
                    "metadata classification changed");
            check(Pattern.compile("\"duration_ms\":[0-9]{1,8}\\}").matcher(event).find(), "missing elapsed time");
            check(ids.add(field(event, "id")), "duplicate event identity");
            check(!event.contains(PRIVATE_VALUE) && !event.contains("digest") && !event.contains("IOException"),
                    "captured application data");
        }
        String graph = event(events, "graph");
        String agent = event(events, "agent");
        String tool = event(events, "tool");
        String model = event(events, "model");
        check(!graph.contains("parent_id") && token(agent, "parent_id", field(graph, "invocation_id")),
                "graph and agent are disconnected");
        check(token(tool, "parent_id", field(agent, "invocation_id"))
                && tool.contains("\"path\":[\"studio\",\"writer\",\"search\"]"), "incorrect tool parent or path");
        List<String> attempts = events.stream().filter(value -> token(value, "kind", "provider")).toList();
        check(attempts.get(0).contains("\"attempt\":1,") && token(attempts.get(0), "status", "error")
                && attempts.get(1).contains("\"attempt\":2,") && token(attempts.get(1), "status", "complete"),
                "provider attempts lost their outcomes");
        for (String attempt : attempts) {
            check(token(attempt, "invocation_id", field(model, "invocation_id"))
                    && token(attempt, "parent_id", field(agent, "invocation_id"))
                    && token(attempt, "boundary", "client_request")
                    && attempt.contains("\"path\":[\"studio\",\"writer\",\"answer\"]"),
                    "provider attempt diverged from its model");
        }
        check(model.contains("\"attempt\":0,") && token(model, "boundary", "framework_hook"),
                "model hook was counted as a provider attempt");
    }

    private static void scopeAndConcurrency() throws Exception {
        var recorder = new ObservationRecorder("parallel");
        var isolated = new ObservationRecorder("isolated");
        check(ObservationRecorder.agent("disabled", () -> 7) == 7 && recorder.snapshot().isEmpty(),
                "capture was active by default");
        try (var workers = Executors.newVirtualThreadPerTaskExecutor()) {
            recorder.where(() -> {
                var expired = ObservationRecorder.agent("expired", () ->
                        ObservationRecorder.capture(() -> ObservationRecorder.tool("stale", () -> 17)));
                isolated.where(() -> ObservationRecorder.graph("other", () -> {
                    check(expired.call() == 17, "stale handoff changed the application result");
                    return null;
                }));
                return ObservationRecorder.agent("parallel", () -> {
                    check(workers.submit(() -> ObservationRecorder.tool("uncaptured", () -> true)).get(),
                            "uncaptured callback changed");
                    var arrived = new CountDownLatch(24);
                    var release = new CountDownLatch(1);
                    List<Future<Integer>> tasks = new ArrayList<>();
                    try {
                        for (int index = 0; index < 24; index++) {
                            int number = index;
                            tasks.add(workers.submit(ObservationRecorder.capture(() ->
                                    ObservationRecorder.tool("worker-" + number, () -> {
                                        arrived.countDown();
                                        await(release);
                                        return number;
                                    }))));
                        }
                        await(arrived);
                        release.countDown();
                        for (int index = 0; index < tasks.size(); index++) {
                            check(tasks.get(index).get(10, TimeUnit.SECONDS) == index, "executor result crossed scopes");
                        }
                    } finally {
                        release.countDown();
                    }
                    return null;
                });
            });

            var rootCapture = recorder.where(() ->
                    ObservationRecorder.capture(() -> ObservationRecorder.agent("expired-root", () -> 19)));
            check(workers.submit(rootCapture).get() == 19, "expired run changed the executor result");
            check(events(isolated).size() == 1, "handoff captured an executor's unrelated scope");

            var firstEntered = new CountDownLatch(1);
            var firstRelease = new CountDownLatch(1);
            recorder.where(() -> ObservationRecorder.model("out-of-order", () -> {
                var first = workers.submit(ObservationRecorder.capture(() -> ObservationRecorder.providerAttempt(() -> {
                    firstEntered.countDown();
                    await(firstRelease);
                    throw new IOException(PRIVATE_VALUE);
                })));
                try {
                    await(firstEntered);
                    check(workers.submit(ObservationRecorder.capture(() ->
                            ObservationRecorder.providerAttempt(() -> 2))).get() == 2, "second attempt result changed");
                } finally {
                    firstRelease.countDown();
                }
                try {
                    first.get();
                    throw new AssertionError("first attempt should fail");
                } catch (ExecutionException failure) {
                    check(failure.getCause() instanceof IOException, "first attempt exception changed");
                }
                return null;
            }));
        }
        List<String> events = events(recorder);
        String batch = json(recorder);
        check(events.size() == 29 && recorder.droppedEvents() == 0, "unexpected concurrent observation loss");
        check(!batch.contains("expired-root") && !batch.contains("stale") && !batch.contains("uncaptured")
                && !batch.contains("isolated"), "observation crossed an inactive or unrelated scope");
        String parent = events.stream().filter(value -> value.contains("\"path\":[\"parallel\"]"))
                .findFirst().orElseThrow();
        var toolIds = new HashSet<String>();
        for (String tool : events.stream().filter(value -> token(value, "kind", "tool")).toList()) {
            check(token(tool, "parent_id", field(parent, "invocation_id"))
                    && toolIds.add(field(tool, "invocation_id")), "executor lost the unique child of the captured frame");
        }
        check(toolIds.size() == 24, "missing executor tool invocation");
        List<String> attempts = events.stream().filter(value -> token(value, "kind", "provider")).toList();
        check(attempts.get(0).contains("\"attempt\":2,") && attempts.get(1).contains("\"attempt\":1,"),
                "attempts were numbered by completion instead of entry");
    }

    private static void separateCredentialScope() throws Exception {
        var recorder = new ObservationRecorder("credential-scope");
        try (var client = new Client("http://127.0.0.1:1"); var worker = Executors.newSingleThreadExecutor()) {
            recorder.where(() -> client.where("studio", "fixture-bearer", () -> {
                var captured = ObservationRecorder.capture(() -> ObservationRecorder.task("handoff", () -> {
                    try {
                        client.capture(() -> null);
                        throw new AssertionError("observation handoff carried HTTP credentials");
                    } catch (IllegalStateException expected) {
                        return 5;
                    }
                }));
                check(worker.submit(captured).get() == 5, "credential scope changed the task result");
                return null;
            }));
        }
        check(token(events(recorder).getFirst(), "kind", "task") && !json(recorder).contains("fixture-bearer"),
                "task observation lost the callback or captured credentials");
    }

    private static int nestedTasks(int remaining) {
        return remaining == 0 ? 0 : ObservationRecorder.task("task", () -> 1 + nestedTasks(remaining - 1));
    }

    private static void privacyAndLimits() throws Exception {
        for (String id : List.of("invalid/site", "bad:key", "bad@site", "sk-fixture", "prefix_AIzaFixture")) {
            try {
                new ObservationRecorder(id);
                throw new AssertionError("invalid run identifier accepted");
            } catch (IllegalArgumentException expected) {
                check(!expected.getMessage().contains(id), "run identifier reached error text");
            }
        }
        var recorder = new ObservationRecorder("privacy");
        recorder.where(() -> ObservationRecorder.agent("safe", () -> {
            for (String label : List.of("account/SK-secret", "label:AIzaSynthetic", "bad\"quote", "a".repeat(129))) {
                check(ObservationRecorder.tool(label, () -> ObservationRecorder.model("masked", () -> 1)) == 1,
                        "invalid metadata interrupted a callback");
            }
            check(ObservationRecorder.providerAttempt(() -> 2) == 2, "unscoped provider callback was interrupted");
            return ObservationRecorder.tool("continued", () -> 3);
        }));
        check(recorder.droppedEvents() == 9 && recorder.loss().equals(new ObservationRecorder.Loss(9, 0, 0))
                && events(recorder).size() == 2, "invalid labels were captured");
        String batch = json(recorder);
        check(batch.contains("continued") && !batch.contains("masked") && !batch.contains("secret")
                && !batch.contains("AIzaSynthetic"), "invalid metadata leaked through a nested callback");

        var template = new ObservationRecorder("budget");
        template.where(() -> ObservationRecorder.tool("one", () -> null));
        int byteCeiling = json(template).replaceFirst("\"duration_ms\":[0-9]+", "\"duration_ms\":86400000").length();
        var bytesLimited = new ObservationRecorder("budget", 128, byteCeiling);
        bytesLimited.where(() -> {
            ObservationRecorder.tool("one", () -> null);
            check(bytesLimited.snapshot().orElseThrow().length <= byteCeiling, "batch exceeded its byte limit");
            ObservationRecorder.tool("two", () -> null);
            return null;
        });
        check(bytesLimited.loss().equals(new ObservationRecorder.Loss(0, 0, 1))
                && events(bytesLimited).size() == 1, "byte budget failed");
        var belowMinimumEvent = new ObservationRecorder("budget", 128, byteCeiling - 8);
        belowMinimumEvent.where(() -> ObservationRecorder.tool("one", () -> null));
        check(belowMinimumEvent.snapshot().isEmpty() && belowMinimumEvent.loss().byteLimit() == 1,
                "JSON framing was not included in the byte budget");
        byte[] detached = bytesLimited.snapshot().orElseThrow();
        detached[0] = 0;
        check(bytesLimited.snapshot().orElseThrow()[0] == '{', "snapshot mutation reached internal state");

        var itemLimited = new ObservationRecorder("items");
        itemLimited.where(() -> {
            for (int count = 0; count < 128; count++) {
                ObservationRecorder.tool("item", () -> null);
            }
            return null;
        });
        check(events(itemLimited).size() == 128 && itemLimited.droppedEvents() == 0, "default item ceiling incorrect");
        for (int count = 1; count <= 3; count++) {
            itemLimited.where(() -> ObservationRecorder.tool("extra", () -> null));
            check(itemLimited.droppedEvents() == count && itemLimited.loss().eventLimit() == count,
                    "loss count was not cumulative");
        }
        check(events(itemLimited).size() == 128, "snapshots replenished the run budget");

        var depthLimited = new ObservationRecorder("depth");
        check(depthLimited.where(() -> nestedTasks(26)) == 26 && events(depthLimited).size() == 24
                && depthLimited.droppedEvents() == 2, "excessive depth changed nested callbacks or leaked their labels");
    }

    private static void cancellation() throws Exception {
        var recorder = new ObservationRecorder("cancellation");
        var cancellation = new CancellationException(PRIVATE_VALUE);
        var error = new AssertionError(PRIVATE_VALUE);
        expectSame(cancellation, () -> recorder.where(() -> ObservationRecorder.model("cancelled", () -> {
            throw cancellation;
        })));
        expectSame(error, () -> recorder.where(() -> ObservationRecorder.agent("error", () -> { throw error; })));
        var entered = new CountDownLatch(1);
        var finished = new CountDownLatch(1);
        try (var workers = Executors.newSingleThreadExecutor()) {
            var future = workers.submit(() -> {
                try {
                    return recorder.where(() -> ObservationRecorder.model("interrupted", () ->
                            ObservationRecorder.providerAttempt(() -> {
                                entered.countDown();
                                try {
                                    Thread.sleep(30_000);
                                } catch (InterruptedException interrupted) {
                                    Thread.currentThread().interrupt();
                                    throw interrupted;
                                }
                                return null;
                            })));
                } catch (InterruptedException interrupted) {
                    check(Thread.currentThread().isInterrupted(), "observation cleared application interrupt flag");
                    finished.countDown();
                    throw interrupted;
                }
            });
            await(entered);
            check(future.cancel(true), "failed to interrupt callback");
            await(finished);
        }
        List<String> events = events(recorder);
        check(events.size() == 4 && events.stream().filter(value -> token(value, "status", "cancelled")).count() == 3,
                "cancellation outcome missing or duplicated");
        check(token(event(events, "agent"), "status", "error") && !json(recorder).contains(PRIVATE_VALUE),
                "error event had the wrong status or captured the exception");
    }

    /** Runs native observation conformance checks. */
    public static void main(String[] args) throws Exception {
        nestedCallbacks();
        scopeAndConcurrency();
        separateCredentialScope();
        privacyAndLimits();
        cancellation();
        System.getLogger(ObserverTest.class.getName()).log(System.Logger.Level.INFO, "JVM observer checks passed");
    }
}
