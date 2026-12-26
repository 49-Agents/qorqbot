"""A SemVer version for an unreleased build that always sorts after earlier builds of the same base.

    python build_version.py BASE CHANNEL [--commit SHA] [--time UNIX_SECONDS]
    -> BASE-CHANNEL.tYYYYMMDDHHMMSS.gSHA12   e.g. 1.3.3-local.t20261104193012.gfad178051f1a

A commit hash alone does not sort by time, so the Mac app (which updates only to a greater SemVer) could treat a newer
check build as older. The UTC timestamp identifier orders builds; the hash still names the commit. Released versions are
given explicitly and never use this.

Both identifiers start with a letter on purpose. SemVer ranks a numeric identifier below any alphanumeric one, and ranks
alphanumeric identifiers by their text. Earlier builds were ``BASE-CHANNEL.SHA12``: a hexadecimal identifier starts with
``0-9a-f``, which sorts below ``t``, so every new build is greater than every earlier one (a plain numeric timestamp would
have ranked below an earlier hash that has a letter in it). The timestamp is fixed-width, so later builds sort later. The
``g`` keeps a hash made only of digits from being a numeric identifier, which SemVer forbids to begin with ``0``.
"""
import argparse
import re
import subprocess
import sys
import time


def build_version(base: str, channel: str, commit: str, seconds: float) -> str:
    for value, pattern, problem in (
            (base, r"(0|[1-9]\d*)(\.(0|[1-9]\d*)){2}", "BASE must be MAJOR.MINOR.PATCH"),
            (channel, r"[a-z][a-z0-9-]{0,30}", "CHANNEL must be lowercase letters, digits and dashes"),
            (commit, r"[0-9a-f]{12,40}", "The commit must be a hexadecimal Git hash")):
        if not re.fullmatch(pattern, value):
            raise ValueError(problem)
    return f"{base}-{channel}.t{time.strftime('%Y%m%d%H%M%S', time.gmtime(seconds))}.g{commit[:12]}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n\n")[0])
    for flag, kind in (("base", None), ("channel", None), ("--commit", None), ("--time", float)):
        parser.add_argument(flag, type=kind)
    options = parser.parse_args(argv)
    commit = options.commit or subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True,
                                              text=True).stdout.strip()
    seconds = time.time() if options.time is None else options.time
    print(build_version(options.base, options.channel, commit, seconds))
    return 0


if __name__ == "__main__":
    sys.exit(main())
