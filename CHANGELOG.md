# Changelog

## 0.7.0

- Lock local project directories as verified wheels or live PEP 660
  editables. Remap paths under the same source identity.
- Resolve hash-verified PEP 625 source distributions from a JSON Simple
  index or explicit HTTPS requirement. Resolve runtime metadata through
  an isolated PEP 517 build and record the source, build, and generated
  wheel identities. Offline replay uses the verified cached wheel.
- Build and replay declared workspace editables with locked index build
  wheels. Verify metadata inputs and preserve the active environment
  after an unsuccessful replacement.
- Require Evok Build 0.1.1 or later for reproducible native builds.
- See the [CLI guide](docs/cli.md) for supported source formats, cache
  requirements, editable metadata inputs, and interpreter constraints.
