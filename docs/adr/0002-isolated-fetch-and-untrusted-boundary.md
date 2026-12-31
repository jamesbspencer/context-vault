# Isolated fetch service and untrusted-document boundary

Ingested content comes from external URLs and local files that may contain malicious redirects, internal network targets, or prompt injections. We isolate URL fetching in a separate `memd-fetch` container with strict egress policy (blocking loopback, link-local, metadata, and the container's own networks even when allowlisted), and require every path returning **Document** text to apply both secret redaction and untrusted-content wrapping.

## Considered Options

- **Inline fetching inside `memd`**: simpler deployment, but merges database/token privileges with outbound network access and widens the SSRF blast radius.
- **Wrapping only at ingest time**: cheaper on read, but risks exposing raw untrusted text if stored content is queried or exported directly.
