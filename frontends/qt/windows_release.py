#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

import hashlib
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile


APP_BINARIES = ("BitBox.exe", "libserver.dll", "breez_sdk_spark_bindings.dll")
NSIS_PLUGINS = ("nsDialogs.dll", "StartMenu.dll", "System.dll")
NSIS_DIR = Path("/usr/share/nsis")
# Source-file times and the signer's clock must not affect NSIS's File commands.
PACKAGING_EPOCH = 946684800


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def require_revision(bundle):
    revision_file = bundle / "REVISION"
    if revision_file.is_symlink() or not revision_file.is_file():
        raise ValueError(f"Not a regular file: {revision_file}")
    revision = revision_file.read_text(encoding="ascii").strip()
    expected = subprocess.check_output(
        ["git", "-C", Path(__file__).resolve().parent, "rev-parse", "HEAD"], text=True).strip()
    if revision != expected:
        raise ValueError(f"Build revision {revision!r} does not match checkout {expected}")


def require_toolchain():
    recipe = Path("/opt/bitbox-packaging")
    source = Path(__file__).resolve().parent
    for installed, name in (("Dockerfile", "windows-packaging.Dockerfile"),
                            ("windows-packaging-requirements.txt", "windows-packaging-requirements.txt")):
        if not (recipe / installed).is_file() or sha256(recipe / installed) != sha256(source / name):
            raise ValueError("Use the image built by frontends/qt/build-windows-packaging.sh for this commit")
    for tool in ("osslsigncode", "makensis", "7z"):
        if shutil.which(tool) is None:
            raise ValueError(f"Missing required tool {tool}")


def app_version():
    version = (Path(__file__).resolve().parents[2] / "APP_VERSION").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or any(
            int(part) > 65535 for part in version.split(".")):
        raise ValueError(f"Invalid Windows app version {version!r}")
    return version


def verify_signature(path):
    result = subprocess.run(["osslsigncode", "verify", "-in", path],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        raise ValueError(f"Signature verification failed for {path}\n{result.stdout.rstrip()}")


def windows_binaries(directory):
    return sorted(
        path for path in directory.rglob("*")
        if path.is_file() and path.suffix.lower() in {".exe", ".dll"}
    )


def has_embedded_signature(path):
    # Distinguish an unsigned PE from a malformed certificate table before
    # deciding which binaries to submit to the release signer.
    with path.open("rb") as image:
        try:
            if image.read(2) != b"MZ":
                raise ValueError
            image.seek(0x3C)
            pe_offset, = struct.unpack("<I", image.read(4))
            image.seek(pe_offset)
            signature, optional_size = struct.unpack("<4s16xH2x", image.read(24))
            header = image.read(optional_size)
            if signature != b"PE\0\0" or len(header) != optional_size:
                raise ValueError
            # PE32 and PE32+ have different data-directory offsets. Entry 4
            # contains the certificate table's file offset and size.
            magic, = struct.unpack_from("<H", header)
            directory_offset = {0x10B: 96, 0x20B: 112}[magic]
            count, = struct.unpack_from("<I", header, directory_offset - 4)
            if directory_offset + count * 8 > len(header):
                raise ValueError
            if count <= 4 or struct.unpack_from("<II", header, directory_offset + 4 * 8) == (0, 0):
                return False
        except (KeyError, ValueError, struct.error):
            raise ValueError(f"Invalid PE header in {path}") from None

    # Decode the embedded signature without checking upstream certificate chains.
    with tempfile.TemporaryDirectory() as temporary:
        result = subprocess.run([
            "osslsigncode", "extract-signature", "-pem", "-in", path,
            "-out", Path(temporary) / "signature.pem",
        ], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        raise ValueError(f"Unreadable embedded signature in {path}\n{result.stdout.rstrip()}")
    return True


def sign(path, signer):
    print(f"Signing {path.name}", flush=True)
    subprocess.run([signer, path], check=True)
    verify_signature(path)


def unsigned_payload(payload):
    approved = {payload / name for name in APP_BINARIES}
    for path in sorted(approved):
        if not path.is_file():
            raise ValueError(f"Missing required binary {path}")
    unsigned = []
    for path in windows_binaries(payload):
        if has_embedded_signature(path):
            continue
        if path not in approved:
            raise ValueError(f"Unexpected unsigned binary {path.relative_to(payload)}")
        unsigned.append(path)
    return unsigned


def check_embedded_plugins(installer, uninstaller, signed_plugins):
    found = set()
    # The uninstaller has its own plug-in payload inside the outer NSIS archive.
    for executable in (installer, uninstaller):
        extracted = executable.with_suffix(".contents")
        subprocess.run(["7z", "x", "-y", f"-o{extracted}", executable, "$PLUGINSDIR/*"], check=True)
        embedded = extracted / "$PLUGINSDIR"
        for path in windows_binaries(embedded):
            name = path.relative_to(embedded).as_posix()
            if name in NSIS_PLUGINS:
                if path.read_bytes() != (signed_plugins / name).read_bytes():
                    raise ValueError(f"{executable.name} contains a different copy of {name}")
                found.add(name)
            elif not has_embedded_signature(path):
                raise ValueError(f"Unexpected unsigned NSIS plug-in {name} in {executable.name}")
    for name in NSIS_PLUGINS:
        if name not in found:
            raise ValueError(f"Missing embedded NSIS plug-in {name}")


def build_installer(bundle, work, process_file, hook):
    version = app_version()
    qt = Path(__file__).resolve().parent
    shutil.copyfile(qt / "setup.nsi", work / "setup.nsi")
    shutil.copyfile(qt / "resources/win/icon.ico", work / "icon.ico")
    source_payload = bundle / "windows"
    for path in (source_payload, *source_payload.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"Not a regular file or directory: {path}")
    payload = work / "windows"
    shutil.copytree(source_payload, payload)
    unsigned = unsigned_payload(payload)
    signed_plugins = work / "signed-plugins"
    signed_plugins.mkdir()
    for name in NSIS_PLUGINS:
        shutil.copyfile(NSIS_DIR / "Plugins/x86-unicode" / name, signed_plugins / name)
    for path in unsigned:
        process_file(path, "windows/" + path.relative_to(payload).as_posix())
    for name in NSIS_PLUGINS:
        process_file(signed_plugins / name, "plugins/" + name)
    for directory in (payload, signed_plugins):
        for path in directory.rglob("*"):
            os.utime(path, (PACKAGING_EPOCH, PACKAGING_EPOCH))
    # Ignore machine-local NSIS settings and use the same locale and data files
    # for release signing and independent reconstruction.
    env = {**os.environ, "NSISDIR": str(NSIS_DIR), "TZ": "UTC", "LC_ALL": "C.UTF-8",
           "SOURCE_DATE_EPOCH": str(PACKAGING_EPOCH)}
    subprocess.run([
        "makensis", "-NOCONFIG", f"-DVERSION={version}.0", "-DBINDIR=windows", "-DICONFILE=icon.ico",
        '-X!addplugindir /x86-unicode "signed-plugins"',
        f"-X!uninstfinalize '{hook}' = 0", "setup.nsi",
    ], cwd=work, env=env, check=True)
    installer = work / "BitBox-installer.exe"
    check_embedded_plugins(installer, work / "uninstall.exe", signed_plugins)
    return installer
