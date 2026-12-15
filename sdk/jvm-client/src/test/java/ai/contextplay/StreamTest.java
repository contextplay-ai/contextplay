package ai.contextplay;

import ai.contextplay.ObservationRecorder.StreamChunk;
import ai.contextplay.ObservationRecorder.StreamPull;
import ai.contextplay.ObservationRecorder.StreamSource;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Optional;
import java.util.concurrent.Callable;
import java.util.concurrent.CancellationException;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** In-process provider stream conformance checks. */
public final class StreamTest {
    private static final Object NATIVE = new Object() {
        @Override
        public String toString() {
            throw new AssertionError("recorder inspected a native chunk");
        }
    };
    private static final String PRIVATE = "private-native-error-detail";
    private static final Pattern INVOCATION = Pattern.compile("\"invocation_id\":\"([^\"]+)\"");

    private static void check(boolean condition, String message) {
        if (!condition) {
            throw new AssertionError(message);
        }
    }

    private static String json(ObservationRecorder recorder) {
        return new String(recorder.snapshot().orElseThrow(), StandardCharsets.UTF_8);
    }

    private static String evidence(int chunks, boolean sequence, boolean finalSeen, boolean exhausted) {
        return "\"stream\":{\"chunks\":" + chunks + ",\"sequence_ok\":" + sequence
                + ",\"final_seen\":" + finalSeen + ",\"exhausted\":" + exhausted + '}';
    }

    private static void checkSingle(ObservationRecorder recorder, String status, String summary) {
        String json = json(recorder);
        check(json.contains("\"kind\":\"provider\",\"boundary\":\"client_request\""), "wrong provider boundary");
        check(json.contains("\"status\":\"" + status + "\"") && json.contains(summary), "wrong stream outcome");
        check(json.indexOf("\"stream\"") == json.lastIndexOf("\"stream\""), "stream evidence leaked to another event");
        check(!json.contains(PRIVATE), "provider exception text reached a snapshot");
    }

    private static StreamSource<Object, IOException> oneChunk() {
        AtomicInteger pulls = new AtomicInteger();
        return new StreamSource<>(() -> pulls.getAndIncrement() == 0
                ? Optional.of(new StreamChunk<>(NATIVE, 1, true)) : Optional.empty(), () -> {});
    }

    private static void sequences() throws IOException {
        for (List<Long> markers : List.of(List.of(1L, 2L, -3L), List.of(1L, 3L, -4L),
                List.of(-1L, 2L), List.of(1L, 1L, -3L), List.of(2L, 1L, -3L), List.of(1L), List.<Long>of())) {
            var recorder = new ObservationRecorder("sequence");
            var calls = new AtomicInteger();
            var closes = new AtomicInteger();
            AtomicReference<StreamPull<Object, IOException>> escaped = new AtomicReference<>();
            var result = recorder.where(() -> ObservationRecorder.model("answer", () ->
                    ObservationRecorder.providerStream(() -> new StreamSource<Object, IOException>(() -> {
                        int index = calls.getAndIncrement();
                        if (index == markers.size()) {
                            return Optional.empty();
                        }
                        long marker = markers.get(index);
                        return Optional.of(new StreamChunk<>(NATIVE, Math.abs(marker), marker < 0));
                    }, () -> {
                        check(recorder.snapshot().isEmpty(), "provider published before close");
                        closes.incrementAndGet();
                    }), pull -> {
                        escaped.set(pull);
                        for (var next = pull.next(); next.isPresent(); next = pull.next()) {
                            check(next.orElseThrow() == NATIVE, "native chunk object changed");
                        }
                        check(pull.next().isEmpty(), "EOF was not retained");
                        return NATIVE;
                    })));
            boolean finalSeen = markers.stream().anyMatch(marker -> marker < 0);
            boolean sequenceOk = markers.size() <= 1 || markers.equals(List.of(1L, 2L, -3L));
            checkSingle(recorder, sequenceOk && finalSeen ? "complete" : "incomplete",
                    evidence(markers.size(), sequenceOk, finalSeen, true));
            check(result == NATIVE && calls.get() == markers.size() + 1 && closes.get() == 1, "incorrect lifecycle");
            try {
                escaped.get().next();
                throw new AssertionError("escaped pull remained active");
            } catch (IllegalStateException expected) {
                check(calls.get() == markers.size() + 1, "escaped pull reached the source");
            }
        }
    }

    private static void earlyAndLoss() throws IOException {
        for (var recorder : List.of(new ObservationRecorder("early"), new ObservationRecorder("dropped", 128, 13))) {
            var calls = new AtomicInteger();
            var closes = new AtomicInteger();
            Object result = recorder.where(() -> ObservationRecorder.model("answer", () ->
                    ObservationRecorder.providerStream(() -> new StreamSource<Object, IOException>(() -> {
                        calls.incrementAndGet();
                        return Optional.of(new StreamChunk<>(NATIVE, 1, true));
                    }, closes::incrementAndGet), pull -> pull.next().orElseThrow())));
            check(result == NATIVE && calls.get() == 1 && closes.get() == 1, "early stop changed execution");
            if (recorder.snapshot().isPresent()) {
                checkSingle(recorder, "incomplete", evidence(1, true, true, false));
            } else {
                check(recorder.loss().byteLimit() == 2, "stream metadata was not counted against the byte limit");
            }
        }
        check(ObservationRecorder.providerStream(StreamTest::oneChunk, pull -> pull.next().orElseThrow()) == NATIVE,
                "inactive recorder changed application behavior");
    }

    private static void failures() throws IOException {
        for (String stage : List.of("open", "pull", "caught", "consumer", "close", "double", "same")) {
            var recorder = new ObservationRecorder("failure");
            var failure = new IOException(PRIVATE);
            var closeFailure = new IOException(PRIVATE);
            var closes = new AtomicInteger();
            recorder.where(() -> ObservationRecorder.model("answer", () -> {
                try {
                    Object result = ObservationRecorder.providerStream(() -> {
                        if (stage.equals("open")) {
                            throw failure;
                        }
                        return new StreamSource<Object, IOException>(() -> {
                            if (stage.equals("pull") || stage.equals("caught")) {
                                throw failure;
                            }
                            return Optional.empty();
                        }, () -> {
                            closes.incrementAndGet();
                            switch (stage) {
                                case "close", "double" -> throw closeFailure;
                                case "same" -> throw failure;
                                default -> { }
                            }
                        });
                    }, pull -> {
                        if (List.of("consumer", "double", "same").contains(stage)) {
                            throw failure;
                        }
                        try {
                            pull.next();
                        } catch (IOException thrown) {
                            if (!stage.equals("caught") || thrown != failure) {
                                throw thrown;
                            }
                            try {
                                pull.next();
                                throw new AssertionError("pull continued after its producer failed");
                            } catch (IllegalStateException expected) {
                                check(expected.getCause() == null, "rejected pull disclosed its prior failure");
                            }
                        }
                        return NATIVE;
                    });
                    check(stage.equals("caught") && result == NATIVE, "provider swallowed failure or changed result");
                } catch (IOException thrown) {
                    check(thrown == (stage.equals("close") ? closeFailure : failure), "exception identity changed");
                    Throwable[] suppressed = thrown.getSuppressed();
                    check(stage.equals("double") ? suppressed.length == 1 && suppressed[0] == closeFailure
                            : suppressed.length == 0, "double failure changed exception precedence");
                }
                return null;
            }));
            check(closes.get() == (stage.equals("open") ? 0 : 1), "wrong close count");
            checkSingle(recorder, "error", evidence(0, true, false, stage.equals("close")));
        }
    }

    private static void reentrantPull() throws IOException {
        var recorder = new ObservationRecorder("reentrant");
        var calls = new AtomicInteger();
        var active = new AtomicReference<StreamPull<Object, IOException>>();
        recorder.where(() -> ObservationRecorder.model("answer", () ->
                ObservationRecorder.providerStream(() -> new StreamSource<Object, IOException>(() -> {
                    if (calls.incrementAndGet() == 2) {
                        return Optional.empty();
                    }
                    try {
                        active.get().next();
                        throw new AssertionError("reentrant pull reached its producer");
                    } catch (IllegalStateException expected) {
                        return Optional.of(new StreamChunk<>(NATIVE, 1, true));
                    }
                }, () -> {}), pull -> {
                    active.set(pull);
                    check(pull.next().orElseThrow() == NATIVE && pull.next().isEmpty(),
                            "reentrant rejection changed native chunks");
                    return null;
                })));
        check(calls.get() == 2, "reentrant rejection dispatched a native pull");
        checkSingle(recorder, "complete", evidence(1, true, true, true));
    }

    private static void interruption() {
        var recorder = new ObservationRecorder("interrupt");
        var opens = new AtomicInteger();
        var calls = new AtomicInteger();
        var closes = new AtomicInteger();
        recorder.where(() -> ObservationRecorder.model("answer", () -> {
            for (boolean preInterrupted : List.of(true, false)) {
                if (preInterrupted) {
                    Thread.currentThread().interrupt();
                }
                try {
                    ObservationRecorder.providerStream(() -> {
                        opens.incrementAndGet();
                        return new StreamSource<Object, RuntimeException>(() -> {
                            calls.incrementAndGet();
                            Thread.currentThread().interrupt();
                            return Optional.of(new StreamChunk<>(NATIVE, 1, false));
                        }, () -> {
                            closes.incrementAndGet();
                            Thread.interrupted();
                        });
                    }, pull -> {
                        check(pull.next().orElseThrow() == NATIVE, "interrupt replaced the returned chunk");
                        pull.next();
                        throw new AssertionError("an interrupted pull was dispatched");
                    });
                    throw new AssertionError("interruption was swallowed");
                } catch (CancellationException expected) {
                    check(Thread.currentThread().isInterrupted(), "interrupt flag cleared");
                } finally {
                    Thread.interrupted();
                }
            }
            return null;
        }));
        check(opens.get() == 1 && calls.get() == 1 && closes.get() == 1, "interrupt dispatched extra native work");
        String json = json(recorder);
        check(json.split("\"status\":\"cancelled\"", -1).length == 3
                && json.contains(evidence(0, true, false, false)) && json.contains(evidence(1, true, false, false)),
                "missing interruption evidence");
    }

    private static void interruptedClose() throws Exception {
        var recorder = new ObservationRecorder("interrupted-close");
        var primary = new IOException(PRIVATE);
        var secondary = new InterruptedException(PRIVATE);
        recorder.where(() -> ObservationRecorder.model("answer", () -> {
            try {
                ObservationRecorder.providerStream(
                        () -> new StreamSource<Object, Exception>(Optional::empty, () -> {
                            throw secondary;
                        }), pull -> {
                            throw primary;
                        });
                throw new AssertionError("close changed the primary outcome");
            } catch (IOException thrown) {
                check(thrown == primary && thrown.getSuppressed()[0] == secondary,
                        "suppressed interruption changed exception identity");
                check(Thread.currentThread().isInterrupted(), "suppressed interruption did not reach the caller");
            } finally {
                Thread.interrupted();
            }
            return null;
        }));
        checkSingle(recorder, "error", evidence(0, true, false, false));
    }

    private static void wrongFrame(StreamPull<Object, IOException> pull) throws IOException {
        try {
            pull.next();
            throw new AssertionError("pull moved to another observation frame");
        } catch (IllegalStateException expected) {
            check(expected.getCause() == null, "scope rejection disclosed a native error");
        }
    }

    private static void frameIsolation() throws Exception {
        var recorder = new ObservationRecorder("stream-frame");
        var other = new ObservationRecorder("other-frame");
        var calls = new AtomicInteger();
        var closes = new AtomicInteger();
        var entered = new CountDownLatch(1);
        var release = new CountDownLatch(1);
        try (var pool = Executors.newSingleThreadExecutor()) {
            recorder.where(() -> {
                var future = ObservationRecorder.model("answer", () -> {
                    var captured = ObservationRecorder.capture(() ->
                            ObservationRecorder.providerStream(() -> new StreamSource<Object, IOException>(() -> {
                                calls.incrementAndGet();
                                return Optional.of(new StreamChunk<>(NATIVE, 1, true));
                            }, closes::incrementAndGet), pull -> {
                                other.where(() -> {
                                    wrongFrame(pull);
                                    return null;
                                });
                                ObservationRecorder.model("inner", () -> {
                                    wrongFrame(pull);
                                    return null;
                                });
                                check(pull.next().orElseThrow() == NATIVE, "restored frame changed the native chunk");
                                entered.countDown();
                                await(release);
                                wrongFrame(pull);
                                return NATIVE;
                            }));
                    var job = pool.submit(captured);
                    await(entered);
                    return job;
                });
                release.countDown();
                check(future.get(10, TimeUnit.SECONDS) == NATIVE, "expired model changed the application result");
                return null;
            });
        }
        check(calls.get() == 1 && closes.get() == 1, "inactive or foreign model dispatched extra native work");
        check(!json(recorder).contains("\"stream\"") && recorder.loss().invalid() == 1
                && other.snapshot().isEmpty(), "expired stream published its provider event");
    }

    private static void attemptsAndConcurrency() throws Exception {
        var recorder = new ObservationRecorder("parallel-stream");
        var entered = new CountDownLatch(1);
        var release = new CountDownLatch(1);
        try (var pool = Executors.newFixedThreadPool(2)) {
            recorder.where(() -> ObservationRecorder.agent("writer", () -> ObservationRecorder.model("answer", () -> {
                Callable<Object> captured = ObservationRecorder.capture(() ->
                        ObservationRecorder.providerStream(StreamTest::oneChunk, pull -> {
                            var wrongThread = pool.submit(() -> {
                                try {
                                    pull.next();
                                    return false;
                                } catch (IllegalStateException expected) {
                                    return true;
                                }
                            });
                            complete(wrongThread);
                            entered.countDown();
                            await(release);
                            Object result = pull.next().orElseThrow();
                            check(pull.next().isEmpty(), "missing EOF");
                            return result;
                        }));
                var first = pool.submit(captured);
                await(entered);
                try {
                    check(ObservationRecorder.providerAttempt(() -> NATIVE) == NATIVE, "unary retry result changed");
                } finally {
                    release.countDown();
                }
                check(first.get(10, TimeUnit.SECONDS) == NATIVE, "stream retry result changed");
                return null;
            })));
        }
        String json = json(recorder);
        check(json.indexOf("\"attempt\":2") < json.indexOf("\"attempt\":1"), "attempts were numbered by completion");
        Matcher ids = INVOCATION.matcher(json);
        check(ids.find(), "missing unary attempt");
        String invocation = ids.group(1);
        for (int count = 0; count < 2; count++) {
            check(ids.find() && ids.group(1).equals(invocation), "stream, unary and model identities differ");
        }
        check(ids.find() && !ids.group(1).equals(invocation), "missing agent invocation");
        check(json.split("\"parent_id\":\"" + ids.group(1) + "\"", -1).length == 4
                && json.split("\"path\":\\[\"writer\",\"answer\"\\]", -1).length == 4,
                "stream did not share its model's parent and path");
        checkSingle(recorder, "complete", evidence(1, true, true, true));
    }

    private static void complete(java.util.concurrent.Future<Boolean> wrongThread) throws IOException {
        try {
            check(wrongThread.get(10, TimeUnit.SECONDS), "native pull escaped to another thread");
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            throw new IOException(interrupted);
        } catch (java.util.concurrent.ExecutionException | java.util.concurrent.TimeoutException failure) {
            throw new AssertionError(failure);
        }
    }

    private static void await(CountDownLatch latch) {
        try {
            check(latch.await(10, TimeUnit.SECONDS), "concurrent attempt timed out");
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            throw new AssertionError(interrupted);
        }
    }

    /** Runs synthetic pull stream checks. */
    public static void main(String[] args) throws Exception {
        sequences();
        earlyAndLoss();
        failures();
        reentrantPull();
        interruption();
        interruptedClose();
        frameIsolation();
        attemptsAndConcurrency();
        System.getLogger(StreamTest.class.getName()).log(System.Logger.Level.INFO, "JVM provider stream checks passed");
    }
}
