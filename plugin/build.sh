#!/bin/sh
# Builds the SourceBox server plugin (32-bit Windows DLL) with mingw-w64.
#   macOS:  brew install mingw-w64
#   Debian: apt install g++-mingw-w64-i686
set -e
cd "$(dirname "$0")"
OUT=../bridge_scripts/server_plugin/sourcebox_plugin.dll
mkdir -p "$(dirname "$OUT")"
i686-w64-mingw32-g++ -std=c++17 -O2 -Wall -shared -static -s \
    -o "$OUT" sourcebox_plugin.cpp -lws2_32
echo "built $OUT"
