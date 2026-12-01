# SPDX-License-Identifier: Apache-2.0

import io
from pathlib import Path
import shutil
import struct
import subprocess
import tarfile
import urllib.parse
import urllib.request

import lief

from windows_release import (
    NSIS_DIR, NSIS_PLUGINS, build_installer, has_embedded_signature,
    require_revision, require_toolchain, sha256, verify_signature,
)


def safe_name(name):
    name = name.replace("\\", "/")
    if (not name or name.startswith("/") or ":" in name
            or any(ord(char) < 32 for char in name)
            or any(part in ("", ".", "..") for part in name.split("/"))):
        raise ValueError(f"Unsafe archive path {name!r}")
    return name


def files(directory):
    result = {}
    folded = set()
    for path in directory.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"Not a regular file or directory: {path}")
        name = safe_name(path.relative_to(directory).as_posix())
        if name.casefold() in folded:
            raise ValueError(f"Duplicate Windows path {name}")
        folded.add(name.casefold())
        if path.is_file():
            result[name] = path
    return result


def extract_build(archive, destination):
    with tarfile.open(archive) as source:
        seen = set()
        for member in source:
            name = member.name.removeprefix("./").rstrip("/")
            if member.isdir() and name in ("", "."):
                continue
            name = safe_name(name)
            if not (member.isfile() or member.isdir()) or name.casefold() in seen:
                raise ValueError(f"Invalid or duplicate build archive entry {name}")
            seen.add(name.casefold())
            member.name = name
            source.extract(member, destination, filter="data")
    files(destination)


def extract_nsis(installer, destination):
    # Validate paths before extraction; an installer is untrusted input even
    # when its signature verifies. Never run its installation instructions.
    listing = subprocess.check_output(
        ["7z", "l", "-tNsis", "-slt", "-ba", "-sccUTF-8", "--", installer], text=True)
    seen = set()
    for block in listing.strip().split("\n\n"):
        fields = {}
        for line in block.splitlines():
            key, separator, value = line.partition(" = ")
            if not separator or key in fields:
                raise ValueError("Invalid NSIS archive listing")
            fields[key] = value
        name = safe_name(fields.get("Path", ""))
        if name.casefold() in seen or fields.get("Symbolic Link") or fields.get("Hard Link"):
            raise ValueError(f"Invalid or duplicate installer entry {name}")
        seen.add(name.casefold())
    subprocess.run(["7z", "x", "-tNsis", "-y", f"-o{destination}", "--", installer],
                   check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return files(destination)


def pe_data(path):
    data = path.read_bytes()
    try:
        if data[:2] != b"MZ":
            raise ValueError
        pe, = struct.unpack_from("<I", data, 0x3C)
        if data[pe:pe + 4] != b"PE\0\0":
            raise ValueError
        sections, = struct.unpack_from("<H", data, pe + 6)
        optional_size, = struct.unpack_from("<H", data, pe + 20)
        optional = pe + 24
        magic, = struct.unpack_from("<H", data, optional)
        directories = {0x10B: 96, 0x20B: 112}[magic]
        count, = struct.unpack_from("<I", data, optional + directories - 4)
        if count < 5 or directories + count * 8 > optional_size:
            raise ValueError
        cert, cert_size = struct.unpack_from("<II", data, optional + directories + 32)
        headers_size, = struct.unpack_from("<I", data, optional + 60)
        table = optional + optional_size
        if not sections or table + sections * 40 > headers_size or headers_size > len(data):
            raise ValueError
        end = cert if cert else len(data)
        if cert_size:
            if cert % 8 or cert < headers_size or cert + cert_size != len(data):
                raise ValueError
            offset = cert
            while offset < len(data):
                size, revision, kind = struct.unpack_from("<IHH", data, offset)
                if size < 8 or revision != 0x200 or kind != 2 or offset + size > len(data):
                    raise ValueError
                offset += (size + 7) & ~7
            if offset != len(data):
                raise ValueError
        elif cert:
            raise ValueError
        ranges = []
        for index in range(sections):
            size, start = struct.unpack_from("<II", data, table + index * 40 + 16)
            if size:
                if start < headers_size or start + size > end:
                    raise ValueError
                ranges.append((start, start + size))
        ranges.sort()
        if any(a[1] > b[0] for a, b in zip(ranges, ranges[1:])):
            raise ValueError
    except (ValueError, KeyError, struct.error):
        raise ValueError(f"Malformed PE or certificate table: {path}") from None
    return data, cert


def authentihash(path):
    data, cert = pe_data(path)
    if not cert:
        # Signers align the certificate table to eight bytes. LIEF hashes the
        # bytes present in the input, so include this padding for unsigned PEs.
        data += b"\0" * (-len(data) % 8)
    binary = lief.PE.parse(io.BytesIO(data))
    if binary is None:
        raise ValueError(f"Cannot parse PE: {path}")
    digest = binary.authentihash_sha256
    if len(digest) != 32:
        raise ValueError(f"Cannot compute Authenticode hash: {path}")
    return digest


def compare_signed(original, released):
    data, cert = pe_data(original)
    _, released_cert = pe_data(released)
    if cert or released_cert != ((len(data) + 7) & ~7):
        raise ValueError(f"Unexpected signing layout: {released}")
    if authentihash(original) != authentihash(released):
        raise ValueError(f"Authenticode content differs: {original.name}")
    verify_signature(released)


def download_installer(value, destination):
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("https", "http"):
        shutil.copyfile(Path(value).resolve(strict=True), destination)
        return destination
    if parsed.scheme != "https":
        raise ValueError("Installer downloads require HTTPS")
    with urllib.request.urlopen(value, timeout=60) as response:
        if urllib.parse.urlsplit(response.url).scheme != "https":
            raise ValueError("Installer download redirected away from HTTPS")
        with destination.open("wb") as output:
            shutil.copyfileobj(response, output)
    return destination


def verify_uninstaller(original):
    released = Path.cwd() / "released-uninstall.exe"
    compare_signed(original, released)
    # Compare the freshly generated uninstaller before substituting the signed
    # copy. Otherwise a matching application payload could hide modified logic.
    shutil.copyfile(released, Path.cwd() / "uninstall.exe")
    shutil.copyfile(released, original)


def verify_release(archive, released, work):
    require_toolchain()
    bundle = work / "build"
    extract_build(archive, bundle)
    require_revision(bundle)
    extracted = work / "released"
    contents = extract_nsis(released, extracted)
    expected = files(bundle / "windows")
    actual = {name: path for name, path in contents.items()
              if name != "uninstall.exe" and not name.startswith("$PLUGINSDIR/")}
    if actual.keys() != expected.keys():
        raise ValueError(f"Installer inventory differs: missing={sorted(expected.keys() - actual.keys())}, "
                         f"extra={sorted(actual.keys() - expected.keys())}")
    for name, original in expected.items():
        if original.suffix.lower() not in (".exe", ".dll") or has_embedded_signature(original):
            if sha256(original) != sha256(actual[name]):
                raise ValueError(f"File content differs: {name}")
        else:
            compare_signed(original, actual[name])

    uninstaller = contents.get("uninstall.exe")
    if uninstaller is None:
        raise ValueError("Missing signed uninstall.exe")
    uninstaller_contents = extract_nsis(uninstaller, work / "released-uninstaller")
    plugins = {}
    for entries in (contents, uninstaller_contents):
        for name, path in entries.items():
            if not name.startswith("$PLUGINSDIR/"):
                continue
            plugin = name.removeprefix("$PLUGINSDIR/")
            # Graphics and additional pre-signed plug-ins come from the trusted
            # packaging inputs. Their exact bytes are covered by the final
            # installer/uninstaller comparison; never reuse them from the release.
            if path.suffix.lower() not in (".exe", ".dll") or plugin not in NSIS_PLUGINS:
                continue
            compare_signed(NSIS_DIR / "Plugins/x86-unicode" / plugin, path)
            if plugin in plugins and sha256(plugins[plugin]) != sha256(path):
                raise ValueError(f"Different signed copies of NSIS plug-in {plugin}")
            plugins[plugin] = path
    if plugins.keys() != set(NSIS_PLUGINS):
        raise ValueError("Missing NSIS plug-ins")

    staging = work / "repackaged"
    staging.mkdir()
    (staging / "released-uninstall.exe").symlink_to(uninstaller)
    script = Path(__file__).resolve().with_name("verify-windows-release.py")
    (staging / script.name).symlink_to(script)
    hook = 'python3 verify-windows-release.py --uninstaller "%1"'

    def reuse_signed(path, name):
        if name.startswith("windows/"):
            candidate = actual[name.removeprefix("windows/")]
        else:
            candidate = plugins[name.removeprefix("plugins/")]
        shutil.copyfile(candidate, path)

    rebuilt = build_installer(bundle, staging, reuse_signed, hook)
    compare_signed(rebuilt, released)
