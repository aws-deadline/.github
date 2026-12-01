# Dependency bundle smoke test

Call `reusable_dependency_bundle_smoke.yml` from a pull request workflow to build
the real installer dependency bundle on Linux, Windows, and macOS. The check
resolves current dependencies and downloads native wheels through the repository's
own bundler, then imports modules from the extracted zip in each target Python.
It needs no AWS credentials, DCC application, or InstallBuilder license.

```yaml
name: Dependency bundle smoke test

on:
  pull_request:
    branches: [mainline, release, 'patch_*']
  workflow_dispatch:

permissions:
  contents: read

jobs:
  bundle:
    uses: aws-deadline/.github/.github/workflows/reusable_dependency_bundle_smoke.yml@mainline
    with:
      python-versions: '["3.9", "3.10", "3.11", "3.13"]'
      bundle-path: dependency_bundle/*_submitter-deps.zip
```

Keep `python-versions` aligned with the repository's supported embedded Python
versions. The default build command is `python scripts/deps_bundle.py`, run with
Python 3.13. Override `build-command`, `build-python-version`, `oses`, or
`import-modules` for repositories with different installer conventions.

The default imports cover the Deadline client, AWS SDK and console sign-in
dependencies, and native modules used by the DCC submitters. Explicitly importing
`yaml._yaml` catches a missing PyYAML extension that its pure Python fallback
would otherwise hide. Imports run with `-I -S` so installed packages and
`PYTHONPATH` cannot mask a broken bundle.

This tests dependency packaging, not the full installer or DCC integration.
Runner images may differ from the release build machines. The check downloads
live dependencies on every run so upstream compatibility changes remain visible.
