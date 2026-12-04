# Baseline results

No baseline has been committed yet. Record one on a documented host shape and
add the resulting `<run-id>-matrix.json` files here.

Suggested host documentation:

- CPU model and core count
- RAM
- Disk type and free space
- Docker Engine and BuildKit versions
- `SANDBOX_RUNTIME` (`runc` or `runsc`)
- Whether the build worker, registry, and tap sidecar were warm
- BranchBox commit SHA
- Fixture repository and pinned commits

Record at least three runs per cache state and keep the raw JSON. The harness
targets ±15% reproducibility across three runs on the same host.
