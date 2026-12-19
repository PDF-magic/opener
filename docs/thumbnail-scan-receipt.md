# Scan-only PDF thumbnail receipt

The macOS Opener helper has a separate stdin-only mode for an explicitly selected, local PDF snapshot. It does not install anything, choose or launch an app, modify quarantine, render a page, write a clean-cache record, or log an opening decision. The normal PDF-opening command is unchanged.

The caller needs an existing, trusted Opener installation with supported ClamAV and fresh signatures. On a developer checkout, the corresponding source helper can be exercised with a benign PDF no larger than 1 MiB:

```sh
PDF_MAGIC_NATIVE_CANCEL=1 python3 src/scan/scan-and-open.py --scan-for-thumbnail < synthetic.pdf
```

Desktop must use the verified installed helper, not a repository or a command found on `PATH`. Spawn it without a shell and pass exactly `--scan-for-thumbnail`. Send the app-owned PDF bytes on stdin and close that pipe after writing. Do not set `PDF_MAGIC_PARENT_LIFETIME`, which is intended for the separate native opening path. Impose an overall timeout, cap output, and cancel the child if the user cancels. Do not pass paths, URLs, app names, output targets, or browser metadata.

The helper uses the installed Built-in ClamAV flags, scanner filesystem confinement, signature freshness checks, and file integrity verification. It stages the snapshot in a private directory, then forces a fresh scan with no clean-cache read or write, comparing both the scanned file and the signature/engine revisions before replying. The scan queue wait is at most 10 seconds; the thumbnail scan itself is capped at 90 seconds. Rejected, unavailable, interrupted, or unsupported inputs receive no approval. The private staging copy is removed on normal completion or handled error.

## Response

A completed command emits one bounded JSON object. Exit code 0 means `protocolVersion: 1` and `status: "clean"`, with these fields:

| Field | Meaning |
| --- | --- |
| `sha256` | Lowercase SHA-256 of the exact stdin snapshot |
| `effectivePolicy` | `built-in`, the actual installed policy |
| `scannerVersion` | Validated ClamAV engine version |
| `signatureDatabase` | Stable main/daily/bytecode revision identifiers, where present |
| `scannedAt`, `expiresAt` | Unix seconds; receipt lifetime is at most 30 seconds |

Other outcomes exit nonzero with only `protocolVersion: 1` and `status: "denied"` or `"unavailable"`. Missing, unexpected, malformed, nonzero, or late responses must fail closed. No path or scanner diagnostics are returned.

The JSON is not a portable or signed credential. Consume it only from the private stdout of the trusted process spawned for this request; never accept it from the renderer, a saved catalog, or a historical scan. Check the exact output shape, policy, freshness and SHA-256 against the exact immutable bytes entering a dedicated, isolated thumbnail renderer. Reject substituted content, changed policy or revoked authorization. A clean scan does not prove the PDF is safe or authorize opening it. Desktop wiring and the separate renderer boundary are not part of this change.
