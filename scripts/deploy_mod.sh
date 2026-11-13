#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CSPROJ="${ROOT_DIR}/mod/STS2_MCP/STS2_MCP.csproj"
DEFAULT_MAC_LOCAL_DIR="${HOME}/Library/Application Support/Steam/steamapps/common/Slay the Spire 2"
DEFAULT_MAC_EXTD_DIR="/Volumes/Extd/SteamLibrary/steamapps/common/Slay the Spire 2"

if [[ -n "${STS2_GAME_DIR:-}" ]]; then
  GAME_DIR="${STS2_GAME_DIR}"
elif [[ -d "${DEFAULT_MAC_LOCAL_DIR}" ]]; then
  GAME_DIR="${DEFAULT_MAC_LOCAL_DIR}"
elif [[ -d "${DEFAULT_MAC_EXTD_DIR}" ]]; then
  GAME_DIR="${DEFAULT_MAC_EXTD_DIR}"
else
  GAME_DIR="${DEFAULT_MAC_LOCAL_DIR}"
fi

if [[ "$(uname -s)" == "Darwin" ]]; then
  MODS_DIR="${STS2_MODS_DIR:-${GAME_DIR}/SlayTheSpire2.app/Contents/MacOS/mods}"
else
  MODS_DIR="${STS2_MODS_DIR:-${GAME_DIR}/mods}"
fi

echo "[deploy_mod] Building STS2_MCP (${CSPROJ})..."
dotnet build "${CSPROJ}" -c Release -p:STS2GameDir="${GAME_DIR}"

DLL_PATH="${ROOT_DIR}/mod/STS2_MCP/bin/Release/net9.0/STS2_MCP.dll"
MANIFEST_PATH="${ROOT_DIR}/mod/STS2_MCP/mod_manifest.json"

if [[ ! -f "${DLL_PATH}" ]]; then
  echo "[deploy_mod] ERROR: Built DLL not found at ${DLL_PATH}" >&2
  exit 1
fi

if [[ ! -d "${MODS_DIR}" ]]; then
  echo "[deploy_mod] ERROR: Target mods directory not found at ${MODS_DIR}" >&2
  exit 1
fi

if [[ -f "${MODS_DIR}/STS2_MCP.dll" && ! -f "${MODS_DIR}/STS2_MCP.dll.bak" ]]; then
  cp "${MODS_DIR}/STS2_MCP.dll" "${MODS_DIR}/STS2_MCP.dll.bak"
  echo "[deploy_mod] Backed up original STS2_MCP.dll to STS2_MCP.dll.bak"
fi

cp "${DLL_PATH}" "${MODS_DIR}/STS2_MCP.dll"
cp "${MANIFEST_PATH}" "${MODS_DIR}/STS2_MCP.json"
echo "[deploy_mod] Deployed STS2_MCP.dll and STS2_MCP.json -> ${MODS_DIR}"
echo "[deploy_mod] Restart Slay the Spire 2 to load the updated mod."
