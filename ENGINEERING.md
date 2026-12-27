# Causeway: engineering guide

## Business requirements

Observability engineers need to rank likely sources of a cascading incident before opening individual traces.

**Required outcome**: Preserve event order and label an inferred origin as a hypothesis.

**Acceptance scenario**: Seed the synthetic incident. Inspect db-pool and its downstream services at successive minutes, then repeat outside the incident window. Verify that the incident view changes with the selected time.

## Architecture

```mermaid
flowchart LR
    A["OTLP spans"] ==> B["SQLite span store"] ==> C["Minute buckets"] ==> D["Causal graph and anomaly scores"] ==> E["React replay"]
```

**Implementation and design references**: [src/causeway/api/main.py](src/causeway/api/main.py) · [src/causeway/pipeline.py](src/causeway/pipeline.py) · [frontend](frontend) · [ARCHITECTURE.md](ARCHITECTURE.md)

**Design tradeoff**: A lagged association can reflect shared load. Compare the suspected service with the raw timeline before assigning ownership.

## Software development lifecycle

This is a proposed change and release process. The checks below are acceptance criteria, not a historical test report.

1. **Plan**: Record the affected user journey and a reproducible example of the current behavior. Use the acceptance scenario above as the starting point.
2. **Design**: Identify the boundary that changes in the diagram. Describe the input, expected result and failure behavior before changing the implementation.
3. **Build**: Keep the change and its fixture together. Update the linked reference if the observable behavior changes.
4. **Verify**: Run pytest and the dashboard build against an isolated demo database. Capture the incident window and the graph configuration.
5. **Release and maintain**: Record the revision, environment and observed results. Recheck the acceptance scenario after publication. If it regresses, restore the last verified revision and attach the failing example to the follow-up issue.

## Future enhancements

These proposals are outside the current release commitment.

* **Next**: Compare two baseline windows side by side. Show when the top candidate changes.
* **Later**: Add a shareable incident permalink that restores the selected time and service.

## Reuse

The [MIT license](LICENSE) covers original contributions by Rupeshwar Rao. Other contributors retain their rights. Third-party code, course materials, datasets, media and dependencies remain subject to their respective terms.
