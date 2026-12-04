# Versioning

This repository adopts the organization's
[VERSIONING.md](https://github.com/computer-mcp/.github/blob/master/VERSIONING.md)
with the following differences.

## Native artifact promotion

Codex's native archives cannot be reproduced byte for byte. This repository
uses its own release workflow to promote accepted CI archives and native build
receipts under the organization's Codex promotion contract, with
`reproduction: ci-artifact-promotion`, instead of the reusable rebuild workflow.

## Editable release assets

Codex release assets can be edited by a maintainer after publication, and
publication does not require the GitHub release immutability setting. The
publisher verifies existing assets against the accepted CI artifacts and the
current release workflow. A public repeat is read-only and requires retained CI
evidence. Draft recovery creates missing assets and requires an operator to
resolve incomplete or conflicting assets. Manual edits must update corresponding
receipts and checksums. Consumers that pin digests require a separate approval
and update.

## Release notes

Breaking changes include migration guidance in the Release notes.

The [release reference](Documentation/Reference/Release.md) owns this
repository's release facts, mechanics and checks.
