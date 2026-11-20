#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CSPROJ="${ROOT_DIR}/mod/STS2_MCP/STS2_MCP.csproj"
DEFAULT_MAC_LOCAL_DIR="${HOME}/Library/Application Support/Steam/steamapps/common/Slay the Spire 2"
DEFAULT_MAC_EXTD_DIR="/Volumes/Extd/SteamLibrary/steamapps/common/Slay the Spire 2"
DEFAULT_LINUX_LOCAL_DIR="${HOME}/.local/share/Steam/steamapps/common/Slay the Spire 2"
DEFAULT_LINUX_STEAM_DIR="${HOME}/.steam/steam/steamapps/common/Slay the Spire 2"

has_sts2_dll() {
  local dir="$1"
  [[ -n "${dir}" ]] && (
    [[ -f "${dir}/SlayTheSpire2.app/Contents/Resources/data_sts2_macos_arm64/sts2.dll" ]] || \
    [[ -f "${dir}/data_sts2_linuxbsd_x86_64/sts2.dll" ]] || \
    [[ -f "${dir}/data_sts2_windows_x86_64/sts2.dll" ]] || \
    [[ -f "${dir}/sts2.dll" ]]
  )
}

GAME_DIR=""
CANDIDATE_DIRS=(
  "${STS2_GAME_DIR:-}"
  "${DEFAULT_MAC_LOCAL_DIR}"
  "${DEFAULT_MAC_EXTD_DIR}"
  "${DEFAULT_LINUX_LOCAL_DIR}"
  "${DEFAULT_LINUX_STEAM_DIR}"
)

for cand in "${CANDIDATE_DIRS[@]}"; do
  if has_sts2_dll "${cand}"; then
    GAME_DIR="${cand}"
    break
  fi
done

if [[ -z "${GAME_DIR}" ]]; then
  if [[ -n "${STS2_GAME_DIR:-}" ]]; then
    GAME_DIR="${STS2_GAME_DIR}"
  else
    GAME_DIR="${DEFAULT_MAC_LOCAL_DIR}"
  fi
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

TMP_DLL="${MODS_DIR}/.STS2_MCP.dll.tmp.$$"
cp "${DLL_PATH}" "${TMP_DLL}"
mv -f "${TMP_DLL}" "${MODS_DIR}/STS2_MCP.dll"

TMP_MANIFEST="${MODS_DIR}/.STS2_MCP.json.tmp.$$"
cp "${MANIFEST_PATH}" "${TMP_MANIFEST}"
mv -f "${TMP_MANIFEST}" "${MODS_DIR}/STS2_MCP.json"
echo "[deploy_mod] Deployed STS2_MCP.dll and STS2_MCP.json -> ${MODS_DIR}"
echo "[deploy_mod] Restart Slay the Spire 2 to load the updated mod."
