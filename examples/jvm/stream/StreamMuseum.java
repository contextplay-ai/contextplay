import ai.contextplay.ObservationRecorder;
import ai.contextplay.ObservationRecorder.StreamChunk;
import ai.contextplay.ObservationRecorder.StreamSource;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Optional;
import java.util.concurrent.CancellationException;

/** Exercises a synthetic native pull stream without a provider or network access. */
final class StreamMuseum {
    private record NativeChunk(int partIndex, String text, String toolFragment) {}

    private final List<NativeChunk> chunks = List.of(
            new NativeChunk(0, "Orbit opens at", ""),
            new NativeChunk(1, "", "{\"hall\":"),
            new NativeChunk(1, "", "\"B\"}"));
    private final IOException failure = new IOException("synthetic native failure");
    private final CancellationException cancellation = new CancellationException("synthetic native cancellation");
    private int opens;
    private int closes;

    private void attempt(String mode) throws IOException {
        int indexBefore = opens;
        int[] pulled = {0};
        int[] received = {0};
        boolean[] hasEof = {false};
        try {
            ObservationRecorder.providerStream(() -> {
                opens++;
                return new StreamSource<NativeChunk, IOException>(() -> {
                    int index = pulled[0]++;
                    if (index == 1 && mode.equals("failure")) {
                        throw failure;
                    }
                    if (index == 1 && mode.equals("cancel")) {
                        throw cancellation;
                    }
                    if (index == chunks.size()) {
                        hasEof[0] = true;
                        return Optional.empty();
                    }
                    long sequence = index + 1L + (index > 0 && mode.equals("gap") ? 1 : 0);
                    boolean finalChunk = index == chunks.size() - 1 && !mode.equals("missing");
                    return Optional.of(new StreamChunk<>(chunks.get(index), sequence, finalChunk));
                }, () -> closes++);
            }, pull -> {
                for (var next = pull.next(); next.isPresent(); next = pull.next()) {
                    NativeChunk expected = chunks.get(received[0]++);
                    if (next.orElseThrow() != expected) {
                        throw new AssertionError("the native chunk identity changed");
                    }
                    if (mode.equals("early")) {
                        break;
                    }
                }
                if (mode.equals("failure") || mode.equals("cancel")) {
                    throw new AssertionError("missing native exception");
                }
                return null;
            });
        } catch (IOException thrown) {
            if (!mode.equals("failure") || thrown != failure) {
                throw thrown;
            }
        } catch (CancellationException thrown) {
            if (!mode.equals("cancel") || thrown != cancellation) {
                throw thrown;
            }
        }
        boolean drains = !List.of("early", "cancel", "failure").contains(mode);
        if (opens != indexBefore + 1 || closes != opens
                || received[0] != (drains ? 3 : 1) || hasEof[0] != drains
                || pulled[0] != (drains ? 4 : mode.equals("early") ? 1 : 2)) {
            throw new AssertionError("unexpected stream lifecycle");
        }
    }

    public static void main(String[] args) throws IOException {
        String mode = args.length == 0 ? "complete" : args[0];
        if (args.length > 1 || !List.of("complete", "early", "gap", "missing", "cancel", "failure", "retry")
                .contains(mode)) {
            throw new IllegalArgumentException("choose complete, early, gap, missing, cancel, failure, or retry");
        }
        var museum = new StreamMuseum();
        var recorder = new ObservationRecorder("stream-demo");
        recorder.where(() -> ObservationRecorder.model("answer", () -> {
            if (mode.equals("retry")) {
                museum.attempt("failure");
                museum.attempt("complete");
            } else {
                museum.attempt(mode);
            }
            return null;
        }));
        System.out.println(new String(recorder.snapshot().orElseThrow(), StandardCharsets.UTF_8));
    }
}
