# Readest Scholar fix builds

For each Readest Scholar fix pushed to GitHub, trigger the builds for the affected targets by default and verify that the runs use the commit containing the fix.

- Shared native client changes use `build-scholar-linux` and `build-scholar-desktop` for the Linux, macOS, and Windows candidates, plus `e2e-scholar-ios` and `e2e-scholar-android` for the Scholar mobile build and smoke lanes. Platform-specific changes use the labels for their affected targets.
- Web and API changes use the production Web build. Docker and worker changes also use the build for the affected service image.
- When delivering an installer, check its checksum and share a verified local file when available. For GitHub-hosted artifacts, link to the run's Artifacts section and mention the GitHub sign-in requirement.

## GitHub Releases

Publish a separate GitHub Release for each completed Readest Scholar change. Use the next patch version by default and update the release version metadata and notes together.

After the release commit reaches protected `main`, push its matching `vX.Y.Z` tag to start the release workflow. Verify that GitHub publishes the Release for that commit with its installers and `SHA256SUMS`, then share the Release link.
