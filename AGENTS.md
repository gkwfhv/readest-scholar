# Readest Scholar fix builds

For each Readest Scholar fix pushed to GitHub, trigger the builds for the affected targets by default and verify that the runs use the commit containing the fix.

- Shared native client changes use `build-scholar-linux` and `build-scholar-desktop` for the Linux, macOS, and Windows candidates, plus `e2e-scholar-ios` and `e2e-scholar-android` for the Scholar mobile build and smoke lanes. Platform-specific changes use the labels for their affected targets.
- Web and API changes use the production Web build. Docker and worker changes also use the build for the affected service image.
- When delivering an installer, check its checksum and share a verified local file when available. For GitHub-hosted artifacts, link to the run's Artifacts section and mention the GitHub sign-in requirement.
