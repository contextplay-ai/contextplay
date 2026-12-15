package ai.contextplay;

import java.nio.channels.ClosedByInterruptException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Objects;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.Callable;
import java.util.concurrent.CancellationException;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReferenceArray;
import java.util.regex.Pattern;

/** Collects bounded version 1 observation metadata for one application run. */
public final class ObservationRecorder {
    private static final int MAX_EVENTS = 128;
    private static final int MAX_BYTES = 262_144;
    private static final int MAX_DEPTH = 24;
    private static final int MAX_ATTEMPT = 65_535;
    private static final int MAX_STREAM_CHUNKS = 1_000_000_000;
    private static final int MAX_DURATION_MS = 86_400_000;
    private static final String PREFIX = "{\"events\":[";
    private static final String SUFFIX = "]}";
    private static final long ONE_EVENT = 1L << 32;
    private static final String LABEL_START = "[A-Za-z0-9]";
    private static final Pattern RUN_ID = Pattern.compile(LABEL_START + "[A-Za-z0-9_.-]{0,127}");
    private static final Pattern LABEL = Pattern.compile(LABEL_START + "[A-Za-z0-9._:/@-]{0,127}");
    private static final Pattern SECRET = Pattern.compile("(?:^|[._:/@-])(?:sk-|AIza)",
            Pattern.CASE_INSENSITIVE);
    private static final ScopedValue<Frame> CURRENT = ScopedValue.newInstance();
    private static final Frame NO_CAPTURE = new Frame(null, null, false);

    private static final class Run {
        private final ObservationRecorder recorder;
        private volatile boolean active = true;

        private Run(ObservationRecorder recorder) {
            this.recorder = recorder;
        }
    }

    private static final class Invocation {
        private final String id;
        private final String parent;
        private final String kind;
        private final List<String> path;
        private final AtomicInteger attempts = new AtomicInteger();
        private volatile boolean active = true;

        private Invocation(String id, String parent, String kind, List<String> path) {
            this.id = id;
            this.parent = parent;
            this.kind = kind;
            this.path = path;
        }
    }

    private record Frame(Run run, Invocation invocation, boolean suppressed) {
        private boolean active() {
            return run != null && run.active && (invocation == null || invocation.active);
        }
    }

    private final String runId;
    private final String nonce;
    private final int maxBytes;
    private final AtomicReferenceArray<String> events;
    // Updates reserve an item and its exact encoded bytes together without waiting on readers.
    private final AtomicLong budget = new AtomicLong();
    private final AtomicLong ids = new AtomicLong();
    private final AtomicLong invalid = new AtomicLong();
    private final AtomicLong eventLimit = new AtomicLong();
    private final AtomicLong byteLimit = new AtomicLong();

    /** Cumulative losses from invalid metadata or scope, event capacity, and encoded byte capacity. */
    public record Loss(long invalid, long eventLimit, long byteLimit) {}

    /** One native chunk with its caller-supplied, one-based sequence and explicit final marker. */
    public record StreamChunk<C>(C value, long sequence, boolean finalChunk) {
        /** Wraps the non-null native value without interpreting or copying it. */
        public StreamChunk {
            Objects.requireNonNull(value, "value");
        }
    }

    /** Pulls one chunk or signals explicit EOF by returning an empty optional. */
    @FunctionalInterface
    public interface StreamPull<C, E extends Throwable> {
        /** Performs one pull. */
        Optional<C> next() throws E;
    }

    /** Releases a native stream. */
    @FunctionalInterface
    public interface StreamClose<E extends Throwable> {
        /** Closes the stream. */
        void close() throws E;
    }

    /** Connects native pull and close operations to one opened provider stream. */
    public record StreamSource<C, E extends Throwable>(StreamPull<StreamChunk<C>, E> pull, StreamClose<E> close) {
        /** Captures the operations for an opened stream. */
        public StreamSource {
            Objects.requireNonNull(pull, "pull");
            Objects.requireNonNull(close, "close");
        }
    }

    /** Consumes native chunks within the stream's lifetime. */
    @FunctionalInterface
    public interface StreamConsumer<C, T, E extends Throwable> {
        /** Pulls as needed and returns the application's result. */
        T consume(StreamPull<C, E> pull) throws E;
    }

    private static final class StreamState<C, E extends Throwable> {
        private volatile Thread owner;
        private Frame frame;
        private StreamSource<C, E> source;
        private int chunks;
        private boolean sequenceOk = true;
        private boolean finalSeen;
        private boolean exhausted;
        private boolean pulling;
        private String pullFailure;

        private <T> T consume(ScopedValue.CallableOp<StreamSource<C, E>, E> open,
                StreamConsumer<C, T, E> consumer) throws E {
            checkInterrupted();
            Frame openedUnder = CURRENT.orElse(NO_CAPTURE);
            source = Objects.requireNonNull(open.call(), "open result");
            frame = openedUnder;
            owner = Thread.currentThread();
            Throwable failure = null;
            try {
                return consumer.consume(this::next);
            } catch (Throwable thrown) {
                failure = thrown;
                throw thrown;
            } finally {
                owner = null;
                frame = null;
                StreamSource<C, E> opened = source;
                source = null;
                Thread thread = Thread.currentThread();
                boolean interrupted = thread.isInterrupted();
                try {
                    opened.close.close();
                } catch (Throwable closeFailure) {
                    if (failure == null) {
                        throw closeFailure;
                    }
                    if (closeFailure instanceof InterruptedException) {
                        thread.interrupt();
                    }
                    if (failure != closeFailure) {
                        failure.addSuppressed(closeFailure);
                    }
                } finally {
                    if (interrupted) {
                        thread.interrupt();
                    }
                    if (thread.isInterrupted() && pullFailure == null) {
                        pullFailure = "cancelled";
                    }
                }
            }
        }

        private Optional<C> next() throws E {
            if (owner != Thread.currentThread() || CURRENT.orElse(NO_CAPTURE) != frame
                    || (frame.run != null && !frame.active())) {
                throw new IllegalStateException("provider pull is outside its consumer scope");
            }
            if (pulling) {
                throw new IllegalStateException("provider pull is already in progress");
            }
            if (pullFailure != null) {
                checkInterrupted();
                throw new IllegalStateException("provider pull already failed");
            }
            pulling = true;
            try {
                checkInterrupted();
                if (exhausted) {
                    return Optional.empty();
                }
                Optional<StreamChunk<C>> pulled = source.pull.next();
                if (pulled.isEmpty()) {
                    exhausted = true;
                    return Optional.empty();
                }
                StreamChunk<C> chunk = pulled.orElseThrow();
                sequenceOk &= !finalSeen && chunks < MAX_STREAM_CHUNKS && chunk.sequence == chunks + 1L;
                chunks = Math.min(chunks + 1, MAX_STREAM_CHUNKS);
                finalSeen |= chunk.finalChunk;
                return Optional.of(chunk.value);
            } catch (Throwable failure) {
                if (pullFailure == null) {
                    pullFailure = failureStatus(failure);
                }
                throw failure;
            } finally {
                pulling = false;
            }
        }

        private static void checkInterrupted() {
            if (Thread.currentThread().isInterrupted()) {
                throw new CancellationException("provider stream interrupted");
            }
        }

        private String status(String terminalStatus) {
            if (!terminalStatus.equals("complete")) {
                return terminalStatus;
            }
            if (pullFailure != null) {
                return pullFailure;
            }
            return exhausted && sequenceOk && finalSeen ? "complete" : "incomplete";
        }

        private String json() {
            return ",\"stream\":{\"chunks\":" + chunks + ",\"sequence_ok\":" + sequenceOk
                    + ",\"final_seen\":" + finalSeen + ",\"exhausted\":" + exhausted + '}';
        }
    }

    /** Creates a recorder with limits of 128 events and 262,144 JSON bytes. */
    public ObservationRecorder(String runId) {
        this(runId, MAX_EVENTS, MAX_BYTES);
    }

    /**
     * Creates a recorder with cumulative limits for this run.
     *
     * @param runId an opaque, non-sensitive identifier suitable for an API path segment
     * @param maxEvents the maximum number of accepted events, between 1 and 128
     * @param maxBytes the maximum encoded batch size including JSON framing, up to 262,144 bytes
     */
    public ObservationRecorder(String runId, int maxEvents, int maxBytes) {
        if (!validLabel(runId, RUN_ID)) {
            throw new IllegalArgumentException("invalid observation run identifier");
        }
        if (maxEvents < 1 || maxEvents > MAX_EVENTS || maxBytes < PREFIX.length() + SUFFIX.length()
                || maxBytes > MAX_BYTES) {
            throw new IllegalArgumentException("invalid observation limits");
        }
        this.runId = runId;
        this.maxBytes = maxBytes;
        this.events = new AtomicReferenceArray<>(maxEvents);
        this.nonce = UUID.randomUUID().toString();
    }

    /** Runs application code with this recorder bound for the callback's lifetime. */
    public <T, E extends Throwable> T where(ScopedValue.CallableOp<T, E> action) throws E {
        var run = new Run(this);
        try {
            return ScopedValue.where(CURRENT, new Frame(run, null, false)).call(action);
        } finally {
            run.active = false;
        }
    }

    /** Captures the current observation frame for an explicitly handed-off executor action. */
    public static <T> Callable<T> capture(Callable<T> action) {
        Objects.requireNonNull(action, "action");
        Frame frame = CURRENT.orElse(NO_CAPTURE);
        return () -> ScopedValue.where(CURRENT, frame.active() ? frame : NO_CAPTURE)
                .call(action::call);
    }

    /** Wraps an application graph callback. Labels should be static application names. */
    public static <T, E extends Throwable> T graph(String label, ScopedValue.CallableOp<T, E> action) throws E {
        return observe("graph", label, action);
    }

    /** Wraps an agent callback. Labels should be static application names. */
    public static <T, E extends Throwable> T agent(String label, ScopedValue.CallableOp<T, E> action) throws E {
        return observe("agent", label, action);
    }

    /** Wraps a task callback. Labels should be static application names. */
    public static <T, E extends Throwable> T task(String label, ScopedValue.CallableOp<T, E> action) throws E {
        return observe("task", label, action);
    }

    /** Wraps a tool callback. Labels should be static application names. */
    public static <T, E extends Throwable> T tool(String label, ScopedValue.CallableOp<T, E> action) throws E {
        return observe("tool", label, action);
    }

    /** Wraps a model callback. Labels should be static application names. */
    public static <T, E extends Throwable> T model(String label, ScopedValue.CallableOp<T, E> action) throws E {
        return observe("model", label, action);
    }

    /**
     * Wraps one actual provider request inside a model callback. Retries remain application-owned.
     * Concurrent attempts receive their numbers when they enter this method.
     */
    public static <T, E extends Throwable> T providerAttempt(ScopedValue.CallableOp<T, E> action) throws E {
        return provider(action, null);
    }

    /**
     * Opens one provider stream, gives the consumer scoped pulls, and closes the source once.
     * Pulls belong to the consumer thread and originating observation scope. They expire before close.
     * The consumer decides when to stop. An interrupted thread is cancelled before native open or pull.
     * The recorder publishes one terminal provider observation after close when a model scope is active.
     */
    public static <C, T, E extends Throwable> T providerStream(
            ScopedValue.CallableOp<StreamSource<C, E>, E> open, StreamConsumer<C, T, E> consumer) throws E {
        var stream = new StreamState<C, E>();
        return provider(() -> stream.consume(open, consumer), stream);
    }

    private static <T, E extends Throwable> T provider(ScopedValue.CallableOp<T, E> action,
            StreamState<?, ?> stream) throws E {
        Frame frame = CURRENT.orElse(NO_CAPTURE);
        if (!frame.active()) {
            return action.call();
        }
        Invocation invocation = frame.invocation;
        if (frame.suppressed || invocation == null || !invocation.kind.equals("model")) {
            return suppress(frame, action);
        }
        int attempt = invocation.attempts.updateAndGet(number -> Math.min(number + 1, MAX_ATTEMPT + 1));
        if (attempt > MAX_ATTEMPT) {
            return suppress(frame, action);
        }
        return terminal(frame.run, invocation, attempt, action, stream);
    }

    /** Returns detached, repeatable JSON bytes for the completed events currently visible. */
    public Optional<byte[]> snapshot() {
        long reserved = budget.get();
        var json = new StringBuilder().append(PREFIX);
        for (int index = 0; index < reserved >>> 32; index++) {
            String event = events.get(index);
            if (event != null) {
                if (json.length() > PREFIX.length()) {
                    json.append(',');
                }
                json.append(event);
            }
        }
        return json.length() == PREFIX.length() ? Optional.empty()
                : Optional.of(json.append(SUFFIX).toString().getBytes(StandardCharsets.UTF_8));
    }

    /** Returns the cumulative number of observations dropped during this run. */
    public long droppedEvents() {
        Loss loss = loss();
        return saturatedAdd(saturatedAdd(loss.invalid, loss.eventLimit), loss.byteLimit);
    }

    /** Returns cumulative losses split by invalid observation, event limit, and byte limit. */
    public Loss loss() {
        return new Loss(invalid.get(), eventLimit.get(), byteLimit.get());
    }

    private static boolean validLabel(String value, Pattern syntax) {
        return value != null && value.length() <= 128 && syntax.matcher(value).matches()
                && !SECRET.matcher(value).find();
    }

    private static <T, E extends Throwable> T observe(String kind, String label, ScopedValue.CallableOp<T, E> action)
            throws E {
        Frame frame = CURRENT.orElse(NO_CAPTURE);
        if (!frame.active()) {
            return action.call();
        }
        Invocation parent = frame.invocation;
        List<String> path = parent == null ? List.of() : parent.path;
        if (frame.suppressed || path.size() == MAX_DEPTH || !validLabel(label, LABEL)) {
            return suppress(frame, action);
        }
        var childPath = new ArrayList<>(path);
        childPath.add(label);
        var invocation = new Invocation(frame.run.recorder.nextId(), parent == null ? null : parent.id,
                kind, List.copyOf(childPath));
        try {
            return ScopedValue.where(CURRENT, new Frame(frame.run, invocation, false))
                    .call(() -> terminal(frame.run, invocation, 0, action, null));
        } finally {
            invocation.active = false;
        }
    }

    private static <T, E extends Throwable> T suppress(Frame frame, ScopedValue.CallableOp<T, E> action) throws E {
        increment(frame.run.recorder.invalid);
        return ScopedValue.where(CURRENT, new Frame(frame.run, frame.invocation, true)).call(action);
    }

    private static <T, E extends Throwable> T terminal(Run run, Invocation invocation, int attempt,
            ScopedValue.CallableOp<T, E> action, StreamState<?, ?> stream) throws E {
        long started = System.nanoTime();
        String status = "error";
        try {
            T result = action.call();
            status = "complete";
            return result;
        } catch (Throwable failure) {
            status = failureStatus(failure);
            throw failure;
        } finally {
            if (run.active && (stream == null || invocation.active)) {
                long durationMs = Math.clamp((System.nanoTime() - started) / 1_000_000, 0, MAX_DURATION_MS);
                run.recorder.record(invocation, attempt, stream == null ? status : stream.status(status),
                        durationMs, stream);
            } else {
                increment(run.recorder.invalid);
            }
        }
    }

    private static String failureStatus(Throwable failure) {
        return failure instanceof InterruptedException || failure instanceof CancellationException
                || failure instanceof ClosedByInterruptException ? "cancelled" : "error";
    }

    private String nextId() {
        return nonce + "-" + Long.toUnsignedString(ids.incrementAndGet());
    }

    private static void increment(AtomicLong counter) {
        counter.updateAndGet(count -> saturatedAdd(count, 1));
    }

    private static long saturatedAdd(long left, long right) {
        return Long.MAX_VALUE - left < right ? Long.MAX_VALUE : left + right;
    }

    private void record(Invocation invocation, int attempt, String status, long durationMs, StreamState<?, ?> stream) {
        String kind = attempt == 0 ? invocation.kind : "provider";
        String boundary = attempt == 0 ? "framework_hook" : "client_request";
        // The validated ASCII alphabet omits JSON escapes and makes characters equal bytes.
        String parent = invocation.parent == null ? "" : ",\"parent_id\":\"" + invocation.parent + '"';
        String event = "{\"format\":1,\"id\":\"" + nextId() + "\",\"run_id\":\"" + runId
                + "\",\"invocation_id\":\"" + invocation.id + "\",\"attempt\":" + attempt
                + ",\"framework\":\"jvm\",\"kind\":\"" + kind + "\",\"boundary\":\"" + boundary
                + "\",\"fidelity\":\"metadata\",\"path\":[\"" + String.join("\",\"", invocation.path)
                + "\"],\"status\":\"" + status + '"' + parent + ",\"duration_ms\":" + durationMs
                + (stream == null ? "" : stream.json()) + '}';

        // Each reservation counts one comma. The batch uses one fewer comma than it has events.
        int bytes = event.length() + 1;
        long reserved;
        int index;
        do {
            reserved = budget.get();
            index = (int) (reserved >>> 32);
            if (index == events.length()) {
                increment(eventLimit);
                return;
            }
            if ((int) reserved + bytes + PREFIX.length() + SUFFIX.length() - 1 > maxBytes) {
                increment(byteLimit);
                return;
            }
        } while (!budget.compareAndSet(reserved, reserved + ONE_EVENT + bytes));
        events.set(index, event);
    }
}
