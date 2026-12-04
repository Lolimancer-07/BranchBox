# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in BranchBox, please **do not** open a public GitHub issue.
Report it privately to the maintainers via GitHub Security Advisories (`Security -> Advisories -> Report a vulnerability`) on the repository or contact the repository owner directly.

Please include:
- A clear description of the issue and affected component (`orchestrator`, `docker-proxy`, `build-worker`, `tap-sidecar`, `web`, or Compose/Traefik configuration).
- Minimal steps or a proof-of-concept to reproduce.
- Any suggested remediation if known.

## Security Architecture & Trust Boundaries

- **Untrusted branch containers** execute under gVisor (`runsc --platform=systrap`) in production with `cap_drop=ALL`, `read_only=true` OS rootfs, `no-new-privileges:true`, strict memory/CPU/PID cgroup caps, and `internal=true` Docker networks with no outbound internet egress.
- **Untrusted builds** execute in a rootless BuildKit daemon attached exclusively to an `internal=true` build sandbox network (`branchbox-build-sandbox`) whose only outbound path is an allowlisted registry/git proxy (`build-egress-proxy`) blocking private/RFC1918/link-local destinations.
- **Control plane** (`orchestrator`) runs as a non-root user without a direct `/var/run/docker.sock` mount; Docker operations pass through `docker-proxy`, which rejects privileged containers, host binds, host namespaces, and missing sandbox hardening flags.
- **Redis** requires ACL authentication (`orchestrator` vs restricted `tap` user).
- **Web & API** require signed session authentication (`__Host-branchbox_auth` / Bearer / scoped WS capability tokens) and enforce per-session ownership and preview iframe sandboxing on a separate preview domain.
