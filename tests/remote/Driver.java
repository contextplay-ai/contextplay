import ai.contextplay.Client;
import ai.contextplay.Response;
import java.util.Base64;

/** Exercises the same operations as the Go bridge with synthetic data. */
final class Driver {
    public static void main(String[] args) throws Exception {
        try (Client client = new Client(args[0])) {
            byte[] body = System.in.readAllBytes();
            String key = System.getenv("TEST_KEY");
            String tag = System.getenv("TEST_TAG");
            String id = args[2];
            Response result = client.where("studio", System.getenv("TEST_TOKEN"), () -> switch (args[1]) {
                case "workspace" -> client.workspace();
                case "draft" -> client.draft(body, key);
                case "preview" -> client.preview(body, key);
                case "run" -> client.run(body, key);
                case "experiment" -> client.experiment(id);
                case "capture" -> client.capture(body, key);
                case "invocation" -> client.invocation(id);
                case "version" -> client.version(body, key);
                case "evaluate" -> client.evaluate(body, key);
                case "enqueueWorkflow" -> client.enqueueWorkflow("research", body, key);
                case "manifest" -> client.manifest();
                case "transition" -> client.transition(body, key, tag);
                case "enqueue" -> client.enqueue(body, key);
                case "job" -> client.job(id);
                case "cancel" -> client.cancel(id, body, key);
                case "workflow" -> client.workflow("research");
                case "planWorkflow" -> client.planWorkflow("research", body, key);
                case "runWorkflow" -> client.runWorkflow("research", body, key);
                case "observeWorkflow" -> client.observeWorkflow("research", body, key);
                case "observedGraph" -> client.observedGraph("research", id);
                case "getRun" -> client.getRun("research", id);
                case "referenceInputs" -> client.referenceInputs();
                case "referencePreview" -> client.referencePreview(body, key);
                case "referenceSubmit" -> client.referenceSubmit(body, key);
                case "referenceStatus" -> client.referenceStatus(id);
                case "referenceChannel" -> client.referenceChannel(id);
                case "referenceTransition" -> client.referenceTransition(id, body, key, tag);
                default -> throw new IllegalArgumentException("unknown test method");
            });
            String wanted = System.getenv("TEST_SIGNATURE_EXPECT");
            if (wanted != null && !wanted.isEmpty()) {
                byte[] pinnedKey = Base64.getDecoder().decode(System.getenv("TEST_SIGNATURE_KEY"));
                if (result.signature().isEmpty()) {
                    throw new AssertionError("missing detached signature");
                }
                boolean verified = result.verifyKitChannel(pinnedKey, System.getenv("TEST_SIGNATURE_TENANT"),
                        System.getenv("TEST_SIGNATURE_PROJECT"));
                if (verified != wanted.equals("valid")) {
                    throw new AssertionError("unexpected kit signature verification result");
                }
            }
            System.out.println(result.status() + "\t" + result.etag());
            System.out.write(result.body());
            System.out.flush();
        }
    }
}
