# Download release runbook

Use this for a downloadable release or installer change. Ordinary PRs and backend
releases follow [CI and release preparation](../CI-AND-RELEASES.md). Run commands
from the repository root, using one reviewed commit. Keep private input manifests,
test instances and reports outside every artifact.

The manual `Release checks` workflow performs Linux preparation and qualification
and retains the checked downloads. Supply the release version and the connectors
being released. Reuse those exact artifacts for publication; do not rebuild them
merely to copy them to the release channel.

For a local build:

1. Run the relevant current application and tooling tests. The `Checks` workflow
   lists their installation requirements and executable commands; obsolete test
   inventories are not release gates.
2. Export the exact commit with `python3 qorqut-code/tools/export-unified.py --repository /absolute/repo --commit COMMIT --output EXPORT`.
   Git metadata and private working files are never exported.
3. Run `python3 qorqut-code/tools/distribution/runtime_source.py project --source EXPORT --output RUNTIME_SOURCE --report PROJECTION.json`.
4. Build the WhatsApp helper and its corresponding-source archive with
   `python3 qorqut-code/extensions/whatsapp/tools/build.py --work WHATSAPP` (Mac:
   `--target macos-arm64 --sign-identity IDENTITY`), then run
   `python3 qorqut-code/tools/prepare-local.py --source-root RUNTIME_SOURCE --output PREPARED --with-whatsapp WHATSAPP/WHEEL.whl`.
   The helper build's wheel is checked against the export, and its helper, build record
   and notices are put into the WhatsApp extension folder of `PREPARED/src`; no
   WhatsApp wheel is installed, and the copy's source manifest is sealed again for those files.
   Unchanged pure-Python first-party wheels reuse the content-checked cache. The
   receipt records source, wheel hashes, reuse and resolved dependencies. No
   native toolchain is built or copied.
5. Run `python3 qorqut-code/tools/distribution/native_build.py --prepared PREPARED --output BUILD --report BUILD_REPORT.json --version VERSION`.
   The builder audits source, wheels, notices/resources and console entry points
   once, retaining the findings in `source_audit`. It assembles the verified
   wheelhouse and archive. Python and Git stay external; Claude Code and Codex are
   downloaded by Qorqbot itself. The
   build downloads the pinned agent-browser tool, checks its checksum and ships it
   in `runtime/tools`. The installed app's agents' browser runs on the installed
   Google Chrome; it downloads no Chrome for a new installation.
6. Run `python3 qorqut-code/tools/distribution/check_native.py --archive BUILD/ARCHIVE.tar.gz --output NEW_ACCEPTANCE_DIRECTORY`.
   The exact archive runs as a nonroot user with networking disabled. Check fresh
   setup, missing-tool messages, restart, supported repeated updates and retained
   task/document/owner/DB identity. Keep the report and failure logs.
   For a release that advertises in-app update, also pass `--previous-archive PREVIOUS.tar.gz`, an
   earlier release built with data carry and of another version. The run then ends with the carry
   cases in a second installation folder, and they are required for such a release:
   `carry-install-previous` (the previous release installs), `carry-previous-records` (it writes
   synthetic records), `carry-update` (updating to the candidate keeps those records, the candidate
   runs and verifies), `carry-interrupted-before-data` (an update killed as soon as its journal says
   `carrying`, before the carry has changed saved data, is refused at start and put back by
   `./qorqbot update --recover`; the previous release reads its records again),
   `carry-interrupted-after-data` (the same, killed after the saved instance data differs from the
   update's own backup record; after recovery every saved path equals that record again) and
   `carry-refused-checksum` (a wrong checksum changes nothing). A previous archive
   without `runtime/update_carry.py` (1.7.0 and older) fails with a message saying so, and a pair
   of the same version fails before the carry cases run. Without the argument the report says
   `"carry_cases": "not run (no previous archive)"`. `check_posix.py` takes the same argument for the Mac archive.
7. Publish the WhatsApp
   `*-source.tar.gz` from step 4 beside the download of the same platform, with the
   Linux offline rebuild evidence. No extension of today is built as a separate
   bundle, so nothing is qualified beside the archive. Actual provider sign-in, native
   clients/browser and stock-host checks
   are separate from synthetic offline qualification.
8. Preserve the verified archives and checksums, source commit, dependency/license
   notices, source artifacts, test evidence and platform limitations. Complete the
   publication-date ledger and release notes. Publishing is a separate maintainer
   action; build commands do not deploy, publish or change repository visibility.

Prepare a release in a pull request into `dev`. Then merge `dev` into `main`
through a pull request titled "Release X.Y.Z", using a merge commit. Build the
release from that `main` commit and tag it there.

Only the owner changes repository visibility. Existing installations require
explicit database/instruction compatibility checks and migration evidence; a
fresh-install or same-archive update test does not establish those properties.
The carry cases of step 6 (`--previous-archive`) are that evidence for an update from
that previous release only; another earlier release needs its own run.

## Additional platforms

Windows uses the qualified Linux archive in user-installed WSL2 Ubuntu 24.04.
Run `tools/distribution/windows_bundle.py --linux-archive ARCHIVE --sha256 SHA256
--output NEW_WINDOWS.zip` to wrap that exact archive with instructions and its
checksum. Test installation inside the WSL Linux filesystem and dashboard access
from a Windows browser before claiming Windows host acceptance. See WINDOWS.md.

Mac targets native Apple silicon, macOS 14+. The Mac archive is self-contained:
it ships Python 3.12, Git and agent-browser. On the Mac, build those once
with `tools/distribution/macos_tools.py --output TOOLS --work WORK`. Follow
export, projection and preparation steps above, then add `--target macos14-arm64
--bundled-tools TOOLS` to native_build.py; this must run on a Mac. Without `--bundled-tools` the
archive uses the computer's own Python 3.12 and Git. A Linux assembly can
fetch Mac wheels but cannot qualify them. On an actual Mac run
`tools/distribution/check_posix.py --archive MAC_ARCHIVE --output
/tmp/qb-mac-check`; the output must be a new short path.
`.github/workflows/macos-checks.yml` ("Native Mac preparation checks") prepares
this self-contained build/check on manual dispatch, on a GitHub-hosted `macos-15`
Apple-silicon runner. The package target remains `macos14-arm64`; native macOS
14 acceptance is a separate check. Supply its optional `version` input (for
example, `1.3.0-preview.2`) to also build a DMG from the checked archive. The job
mounts that DMG, checks its signature and identical embedded archive, and
exercises the packaged launcher with a fresh home folder: install, verify,
dashboard, stop and restart. It saves the DMG, checksum, archive and reports as
a GitHub Actions artifact. A second job then opens that DMG on clean `macos-15`
and `macos-26` runners with no Homebrew, Python or developer tools and
requires the sign-in screen. The optional `notarize` input (with a version)
signs with the Developer ID certificate from repository secrets, notarizes and
staples the DMG, and checks it with `stapler validate` and `spctl`. Without a
version input it only runs preparation checks.

Use a version newer than the existing download: `1.3.0-local.*` sorts below
`1.3.0-preview.1` and will not be offered as an update. Check the actual embedded
version; changing only the filename or release tag is insufficient. Update the
license ledger for the first public distribution date before building a release.
CI artifacts do not prove the downloaded app's Gatekeeper/Open Anyway flow,
a separate macOS user account, or interactive agent sign-in. Record those
checks separately before promoting the candidate to the website.

Record fresh setup, restart, stopped updates, process permissions, agent session
and browser results separately. Mac process inspection can be denied or return
an empty environment for another process; update/connector installation must
then refuse rather than infer that the installation's tools are stopped. Native
CLI startup/status/stop inspect their saved PID identities, not all processes.
See MACOS.md for the remaining advanced Linux-only facilities.

The built-in WhatsApp helper is built on an Apple silicon Mac with
`extensions/whatsapp/tools/build.py --target macos-arm64 --work NEW_DIRECTORY --sign-identity IDENTITY`
(Go and Xcode's C compiler first); it runs the race tests and signs the helper.
Publish the resulting matching GPL corresponding-source archive. Do not relabel a
Linux helper as a Mac binary.
