#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

import argparse
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

from windows_release_verify import download_installer, verify_release, verify_uninstaller


def main():
    parser = argparse.ArgumentParser(description="Verify a Windows installer against a reproduced build.")
    parser.add_argument("build", nargs="?", type=Path, help="independently reproduced build tarball")
    parser.add_argument("installer", nargs="?", help="released installer file or HTTPS URL")
    parser.add_argument("--uninstaller", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.uninstaller is not None:
        verify_uninstaller(args.uninstaller)
        return
    if args.build is None or args.installer is None:
        parser.error("build and installer are required")
    with tempfile.TemporaryDirectory(prefix="bitbox-verify-") as temporary:
        work = Path(temporary)
        # Keep the installer stable throughout extraction and comparison.
        installer = download_installer(args.installer, work / "installer.exe")
        verify_release(args.build, installer, work)
    print("Installer matches the reproduced build (Authenticode content).")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
