# Contributing

Changes belong to the artifact that owns their behavior. Describe the observable
change and include focused regression evidence. Preserve user configuration,
external dependencies and credentials.

## Validation

Run the same macOS plugin suite as CI before opening a pull request. It needs
Swift, Python 3.12 or newer, Node.js, `jq` and `ripgrep`.

```sh
scripts/test.sh .build/plugin-validation
```

Use a new output directory for each run. The suite builds a release ZIP,
verifies its receipt, and exercises the relocated adapter over MCP with private
Host-service and vendor fixtures. It needs no installed Host or vendor account.
Use [the exact-pair gate](Documentation/Reference/Release.md#runtime-acceptance)
when changing the Host-facing contract or implementation.

## Documentation

The [documentation index](Documentation/README.md) links current architecture
and reference material. Agent work routes live in AGENTS.md; public usage lives
in the root README. GitHub collaboration files belong in .github/ and contributor
policy belongs in root governance files.

Contributions are licensed under this repository's [LICENSE](LICENSE),
FSL-1.1-ALv2.
