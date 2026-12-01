# Contributing

Changes belong to the artifact that owns their behavior. Describe the observable
change and include focused regression evidence. Preserve user configuration,
external dependencies and credentials.

## Validation

Run the same macOS plugin suite as CI before opening a pull request. It needs
Swift, Python 3.12 or newer, Node.js, `jq`, `ripgrep`, and the provisioned
Host fixture for the commit in [the Host pin](.github/computer-mcp-host.sha).

```sh
COMPUTER_MCP_TEST_HOST=/absolute/path/to/fixture scripts/test.sh .build/plugin-validation
```

Use a new output directory for each run. The suite builds a release ZIP,
verifies its receipt, and exercises the relocated adapter over MCP with private
Host-service and vendor fixtures. The prebuilt Host then installs the same ZIP
and checks a public catalog call. The tests use no vendor account.

Use `scripts/test.sh --plugin-only .build/plugin-validation` for macOS native
checks while developing without the Host fixture. On Linux or with the
minimum Python 3.11 interpreter, `scripts/test-portable.sh` runs the source
and script checks. The portable checks need Bash, zsh, Git, Node.js,
`jq` and `ripgrep`. Use [the exact-pair gate](Documentation/Reference/Release.md#runtime-acceptance)
when changing the Host-facing contract or implementation.

## Documentation

The [documentation index](Documentation/README.md) links current architecture
and reference material. Agent work routes live in AGENTS.md; public usage lives
in the root README. GitHub collaboration files belong in .github/ and contributor
policy belongs in root governance files.

Contributions are licensed under this repository's [LICENSE](LICENSE),
FSL-1.1-ALv2.
