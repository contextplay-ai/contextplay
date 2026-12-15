import ai.contextplay.ObservationRecorder;
import java.nio.charset.StandardCharsets;
import java.util.UUID;

/** Four offline application callbacks with explicit ContextPlay observation. */
final class Museum {
    private static final String FACT = "Orbit opens at 10:30 in Hall B.";

    private int catalogReads;
    private String stagedMessage;

    private String lookup() {
        return ObservationRecorder.tool("lookup", () -> {
            catalogReads++;
            return FACT;
        });
    }

    private static String research(String fact) {
        return ObservationRecorder.model("research", () -> ObservationRecorder.providerAttempt(() -> fact));
    }

    private static String answer(String fact) {
        return ObservationRecorder.model("answer", () -> ObservationRecorder.providerAttempt(() -> "Today: " + fact));
    }

    private String team() {
        String notes = ObservationRecorder.agent("researcher", () -> research(lookup()));
        return ObservationRecorder.agent("writer", () -> {
            // Staging holds one preview in memory. There is no delivery client.
            stagedMessage = answer(notes);
            return stagedMessage;
        });
    }

    private String run(String lesson) {
        return switch (lesson) {
            case "prompt" -> answer(FACT);
            case "chain" -> ObservationRecorder.graph("museum", () -> answer(research(FACT)));
            case "tools" -> ObservationRecorder.graph("museum", () -> answer(lookup()));
            case "team" -> ObservationRecorder.graph("museum", this::team);
            default -> throw new IllegalArgumentException("choose prompt, chain, tools, or team");
        };
    }

    public static void main(String[] args) {
        if (args.length > 1) {
            throw new IllegalArgumentException("choose one museum lesson");
        }
        String lesson = args.length == 0 ? "team" : args[0];
        var museum = new Museum();
        var observations = new ObservationRecorder("museum-" + UUID.randomUUID());
        String result = observations.where(() -> museum.run(lesson));

        String batch = new String(observations.snapshot().orElseThrow(), StandardCharsets.UTF_8);
        String events = batch.substring("{\"events\":".length(), batch.length() - 1);
        // Only the selected lesson and the fixed synthetic answer enter the output beside the event array.
        System.out.printf("{\"lesson\":\"%s\",\"answer\":\"%s\",\"catalog_reads\":%d,\"messages_staged\":%d,\"events\":%s}%n",
                lesson, result, museum.catalogReads, museum.stagedMessage == null ? 0 : 1, events);
    }
}
