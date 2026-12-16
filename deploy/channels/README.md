# Earthquake Hub release channels

A reviewed PR publishes a compatible image pair. Use the exact Commons checkout
required by the release, usually the tested deployment commit that precedes the
release-record PR. Keep records on their authorized branches.

| Record | Branch | Server |
| --- | --- | --- |
| `staging.json` | `staging` | Staging |
| `latest.json` | `main` | Production |
| `stable.json` | `main` | Production |

Create a record using this format and replace each placeholder with the approved
value. Use a new release ID for every newly approved deployment attempt.

```json
{
  "release_id": "<release-id>",
  "commons_revision": "<40-character installed Commons commit SHA>",
  "frontend_image": "ghcr.io/upri-earthquake/earthquake-hub-frontend@sha256:<64 hex characters>",
  "backend_image": "ghcr.io/upri-earthquake/earthquake-hub-backend@sha256:<64 hex characters>"
}
```

See the [release deployment runbook](../../docs/release-deployment.md) for
publication, installation, and recovery.
