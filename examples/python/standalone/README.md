# Standalone Python shipping labels

Copy any one script and run it with Python 3.11 or later. Every script uses only the standard library, embeds its sample parcel data, and logs the resulting label.

```sh
python -I team.py
```

| Script | Workflow | Expected label |
| --- | --- | --- |
| `prompt.py` | One fixture model call formats a handling label. | `FRAGILE \| Glass jars` |
| `chain.py` | The first model call normalizes the contents. The second uses the normalized text to format the label. | `FRAGILE \| Glass Laboratory Jars` |
| `tools.py` | A local manifest lookup supplies the destination for a routing label. | `P-104 \| ROUTE TO Dock 7` |
| `team.py` | The routing researcher passes the lookup result to the label writer. | `P-104 \| DISPATCH TO Dock 7` |

The chain uses two offline providers, `extract(entry)` and `write(text, instruction="FRAGILE")`. Import `run` from a copy of `chain.py` and call `run("  ceramic cups  ")` to get `FRAGILE | Ceramic Cups`.

## Observe the same file

From the project root, follow the [installation guide](../../standalone.md) for the SDK and this framework. Use the same interpreter for both commands.

```sh
python examples/python/standalone/team.py
python scripts/observe.py --config examples/python/standalone/observe.yaml python examples/python/standalone/team.py
```

Both runs produce the same answer. The second adds a summary of one model entry, two agent entries and one tool entry. The external YAML maps the existing shipping functions to their roles. To try a smaller workflow, replace `team.py` with `prompt.py`, `chain.py` or `tools.py`. The observer counts method entries. It does not collect prompt text, tool results or model responses.
