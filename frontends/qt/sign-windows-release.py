#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from windows_release import app_version, build_installer, require_revision, require_toolchain, sign


def package(signer, bundle):
    require_revision(bundle)
    require_toolchain()
    destination = Path.cwd() / f"BitBox-{app_version()}-win64-installer.exe"
    # Build beside the destination so publishing the verified installer is atomic.
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".bitbox-windows-") as temporary:
        work = Path(temporary)
        # Fixed names keep host paths out of NSIS's shell command. The callback
        # resolves the signer's real path so it can find its own configuration.
        (work / "sign-windows-release.py").symlink_to(Path(__file__).resolve())
        (work / "sign-file").symlink_to(signer)
        hook = 'python3 sign-windows-release.py ./sign-file --uninstaller "%1"'
        installer = build_installer(bundle, work, lambda path, name: sign(path, signer), hook)
        sign(installer, signer)
        installer.replace(destination)
    print(f"Created {destination}")


def main():
    parser = argparse.ArgumentParser(description="Sign and package an extracted BitBox Windows build.")
    parser.add_argument("signer", type=Path, help="executable that signs one file in place")
    parser.add_argument("build", nargs="?", type=Path, help="extracted Windows build archive")
    parser.add_argument("--uninstaller", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    signer = args.signer.resolve(strict=True)
    if not signer.is_file() or not os.access(signer, os.X_OK):
        raise ValueError(f"Signer is not executable: {signer}")
    if args.uninstaller is None:
        if args.build is None:
            parser.error("build is required")
        package(signer, args.build)
    else:
        # NSIS passes an extensionless temporary PE. smctl expects an EXE filename.
        named = Path.cwd() / "uninstall.exe"
        shutil.copyfile(args.uninstaller, named)
        sign(named, signer)
        shutil.copyfile(named, args.uninstaller)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
