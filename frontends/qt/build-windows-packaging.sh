#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
qt=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# Keep the build context small and independent of application build artifacts.
cp "$qt/windows-packaging.Dockerfile" "$work/Dockerfile"
cp "$qt/windows-packaging-requirements.txt" "$work/"
docker build --platform linux/amd64 --iidfile "$work/image-id" "$work" >&2
# Run the resulting immutable image ID, never a mutable local tag.
cat "$work/image-id"
