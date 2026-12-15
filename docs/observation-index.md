# Observation run lookup

When an observation batch changes a run, the registry rebuilds that run's observed graph from the stored metadata. SQLite's partial `observation_run_order` index covers observation records only. It keys the project, workflow, run identifier and event identifier, so projection seeks directly to the requested run and reads its events in ascending ID order. The existing per-run metadata limit still applies.

A capture creates the index in the same transaction as the first changed-run projection. Reads and duplicate batches leave older registries untouched. Projection names the index explicitly so a planner cannot choose a project-and-workflow scan to satisfy the event sort. Stored records and graph responses retain their format. The query-plan regression opens a fixture with the previous table schema, verifies that graph reads and duplicate captures leave the index absent, and checks that a changed-run capture creates it. The regression confirms that the projection seeks the requested run without a temporary sort and preserves event order and project and workflow scope.

Run `cargo test --locked --lib platform::observations::tests` and `cargo test --locked --test observations` from the repository root.
