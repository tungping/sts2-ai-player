#!/usr/bin/env bash
# Universal Linux/Cloud Headless STS2 Sampling Entrypoint.
#
# Designed for the 3-node workflow:
#   1. Cloud CPU VM (Gemini Cloud / Colab CPU / any Linux x64 host):
#      git clone <repo> + upload private sts2_cloud_runtime_<build>.tar.gz -> run this script
#   2. Local Mac:
#      download compact <tag>.tar.gz telemetry -> evaluate, diagnose, tune code/features
#   3. Colab GPU/CPU:
#      train Risk Gate / Combat Value / Synergy Head -> export pure-Python JSON weights
#
# Never commits or re-exports game binaries: output archive contains telemetry JSONL & summaries only.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BUNDLE_PATH=""
CHARACTERS="Silent"
RUNS=50
START_INDEX=0
ASCENSION=10
EXPLORE_RATE="0.35"
WORKERS="auto"
SEED_PREFIX="cloud_v0115"
BUILD_ID="v0.115.0"
TAG=""
OUT_DIR=""
PACK_OUT=""
POLICY_TAG=""
TIMEOUT_SEC="25"
DOTNET_CHANNEL=""
SKIP_DOTNET_INSTALL=0
EXTRA_FLAGS=()

usage() {
  cat <<'EOF'
Usage: scripts/cloud_sample.sh [options]

Options:
  --bundle <tar.gz>       Private sts2_cloud_runtime_<build>.tar.gz to verify & extract into .local/
  --characters <csv|ALL>  Comma-separated characters or ALL (default: Silent)
                          Valid: Ironclad,Silent,Defect,Regent,Necrobinder,Fool
  --runs <N>              Number of runs per character (default: 50)
  --start-index <N>       Starting seed index (default: 0)
  --ascension <N>         Ascension level (default: 10)
  --explore-rate <float>  OOC exploration rate (default: 0.35; 0.0 = greedy eval)
  --workers <N|auto>      Parallel worker count (default: auto = min(nproc, 8))
  --seed-prefix <str>     Seed prefix (default: cloud_v0115)
  --build-id <str>        STS2 build id (default: v0.115.0)
  --tag <str>             Output batch tag (default: cloud_sample_<UTC>)
  --out-dir <dir>         Directory for raw JSONL & summaries (default: .local/telemetry/cloud_runs/<tag>)
  --pack-out <tar.gz>     Downloadable telemetry archive path (default: <out-dir>.tar.gz)
  --policy-tag <str>      Optional explicit policy_tag override
  --timeout <sec>         Per-command simulator timeout in seconds (default: 25)
  --record-turns          Also record per-turn combat snapshots (for V_theta training)
  --no-telemetry          Skip writing JSONL telemetry (lightweight cloud A/B evaluation mode)
  --no-macro              Skip macro_decision records (combat_outcome only)
  --risk-gate             Enable Track-2 Quantile Risk Gate during sampling
  --combat-value          Enable Refine 1B Combat Value leaf model during sampling
  --synergy-head          Enable Refine 4 Set-Attention Synergy Head during sampling
  --draft-ranker          Enable R13 Spire Codex Human-Prior Draft Ranker during sampling
  --draft-ranker-schedule <spec>  Act:floor_lo-floor_hi=alpha schedule for --draft-ranker
  --recycle-every <N>     Reuse one persistent Sts2Headless worker for N consecutive runs
  --dotnet-channel <ver>  .NET Runtime channel to install/prefer (default: 10.0 on Linux, 9.0 on macOS)
  --skip-dotnet-install   Fail instead of auto-installing user-space .NET Runtime / Harmony update
  -h, --help              Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle) BUNDLE_PATH="$2"; shift 2 ;;
    --characters) CHARACTERS="$2"; shift 2 ;;
    --runs) RUNS="$2"; shift 2 ;;
    --start-index) START_INDEX="$2"; shift 2 ;;
    --ascension) ASCENSION="$2"; shift 2 ;;
    --explore-rate) EXPLORE_RATE="$2"; shift 2 ;;
    --workers) WORKERS="$2"; shift 2 ;;
    --seed-prefix) SEED_PREFIX="$2"; shift 2 ;;
    --build-id) BUILD_ID="$2"; shift 2 ;;
    --tag) TAG="$2"; shift 2 ;;
    --out-dir) OUT_DIR="$2"; shift 2 ;;
    --pack-out) PACK_OUT="$2"; shift 2 ;;
    --policy-tag) POLICY_TAG="$2"; shift 2 ;;
    --timeout) TIMEOUT_SEC="$2"; shift 2 ;;
    --record-turns) EXTRA_FLAGS+=(--record-turns); shift ;;
    --no-telemetry) EXTRA_FLAGS+=(--no-telemetry); shift ;;
    --no-macro) EXTRA_FLAGS+=(--no-macro); shift ;;
    --risk-gate) EXTRA_FLAGS+=(--risk-gate); shift ;;
    --combat-value) EXTRA_FLAGS+=(--combat-value); shift ;;
    --synergy-head) EXTRA_FLAGS+=(--synergy-head); shift ;;
    --draft-ranker) EXTRA_FLAGS+=(--draft-ranker); shift ;;
    --draft-ranker-schedule) EXTRA_FLAGS+=(--draft-ranker-schedule "$2"); shift 2 ;;
    --recycle-every) EXTRA_FLAGS+=(--recycle-every "$2"); shift 2 ;;
    --dotnet-channel) DOTNET_CHANNEL="$2"; shift 2 ;;
    --skip-dotnet-install) SKIP_DOTNET_INSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[cloud_sample] Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

cd "${REPO_ROOT}"

if [[ -z "${TAG}" ]]; then
  TAG="cloud_sample_$(date -u +%Y%m%d_%H%M%S)"
fi
if [[ -z "${OUT_DIR}" ]]; then
  OUT_DIR="${REPO_ROOT}/.local/telemetry/cloud_runs/${TAG}"
fi
if [[ -z "${PACK_OUT}" ]]; then
  PACK_OUT="${OUT_DIR}.tar.gz"
fi

if [[ "${WORKERS}" == "auto" ]]; then
  if command -v nproc >/dev/null 2>&1; then
    DETECTED_CPUS="$(nproc)"
  elif command -v sysctl >/dev/null 2>&1; then
    DETECTED_CPUS="$(sysctl -n hw.ncpu 2>/dev/null || echo 4)"
  else
    DETECTED_CPUS=4
  fi
  if [[ "${DETECTED_CPUS}" -gt 8 ]]; then
    WORKERS=8
  elif [[ "${DETECTED_CPUS}" -lt 1 ]]; then
    WORKERS=1
  elif [[ "${DETECTED_CPUS}" -le 3 ]]; then
    # Overlap Python CPU with dotnet IPC on small 2-3 vCPU cloud VMs.
    WORKERS=$((DETECTED_CPUS + 1))
  else
    WORKERS="${DETECTED_CPUS}"
  fi
fi

if [[ -z "${DOTNET_CHANNEL}" ]]; then
  if [[ "$(uname -s)" == "Linux" ]]; then
    # .NET 10 avoids upstream .NET 9 cgroup v2 `/../../` SIGSEGV in container clouds (e.g. Colab).
    DOTNET_CHANNEL="10.0"
  else
    DOTNET_CHANNEL="9.0"
  fi
fi
DOTNET_MAJOR="${DOTNET_CHANNEL%%.*}"

# 1. Verify and extract private runtime bundle into git-ignored .local/
if [[ -n "${BUNDLE_PATH}" ]]; then
  if [[ ! -f "${BUNDLE_PATH}" ]]; then
    echo "[cloud_sample] ERROR: Bundle not found: ${BUNDLE_PATH}" >&2
    exit 1
  fi
  echo "[cloud_sample] Verifying private runtime bundle: ${BUNDLE_PATH}"
  python3 "${REPO_ROOT}/scripts/pack_cloud_runtime.py" --build-id "${BUILD_ID}" --verify "${BUNDLE_PATH}"
  tar -xzf "${BUNDLE_PATH}" -C "${REPO_ROOT}"
fi

DLL_PATH="${REPO_ROOT}/.local/sim_vendor/sts2-cli/src/Sts2Headless/bin/Release/net9.0/Sts2Headless.dll"
CATALOG_PATH="${REPO_ROOT}/.local/catalog_${BUILD_ID}.json"
STS2_LIB_DIR="${REPO_ROOT}/.local/sim_vendor/sts2-cli/lib"

if [[ ! -f "${DLL_PATH}" ]] || [[ ! -f "${STS2_LIB_DIR}/sts2.dll" ]] || [[ ! -f "${CATALOG_PATH}" ]]; then
  echo "[cloud_sample] ERROR: Missing extracted headless runtime under .local/." >&2
  echo "  Expected: ${DLL_PATH}" >&2
  echo "  Expected: ${STS2_LIB_DIR}/sts2.dll" >&2
  echo "  Expected: ${CATALOG_PATH}" >&2
  echo "  Pass --bundle <sts2_cloud_runtime_${BUILD_ID}.tar.gz> to unpack it first." >&2
  exit 1
fi

# 1b. Align pure-IL sts2.dll PE Machine header to current host architecture (e.g. ARM64 bundle -> Linux x64)
python3 "${REPO_ROOT}/scripts/pack_cloud_runtime.py" --align-host-arch "${STS2_LIB_DIR}/sts2.dll"

# 2. Locate or install user-space .NET Runtime (no sudo / no SDK needed)
find_dotnet_for_major() {
  local want_re="$1"
  local cand
  for cand in \
    "${STS2_DOTNET_BIN:-}" \
    "${DOTNET_ROOT:+${DOTNET_ROOT}/dotnet}" \
    "${HOME}/.dotnet-arm64/dotnet" \
    "${HOME}/.dotnet${DOTNET_MAJOR}/dotnet" \
    "${HOME}/.dotnet/dotnet" \
    "$(command -v dotnet 2>/dev/null || true)"; do
    if [[ -n "${cand}" ]] && [[ -x "${cand}" ]]; then
      if "${cand}" --list-runtimes 2>/dev/null | grep -Eq "Microsoft\.NETCore\.App ${want_re}\."; then
        echo "${cand}"
        return 0
      fi
    fi
  done
  return 1
}

DOTNET_BIN="$(find_dotnet_for_major "${DOTNET_MAJOR}" || true)"
if [[ -z "${DOTNET_BIN}" ]] && [[ "${SKIP_DOTNET_INSTALL}" -eq 1 ]]; then
  DOTNET_BIN="$(find_dotnet_for_major "(10|9)" || true)"
fi

if [[ -z "${DOTNET_BIN}" ]]; then
  if [[ "${SKIP_DOTNET_INSTALL}" -eq 1 ]]; then
    echo "[cloud_sample] ERROR: .NET ${DOTNET_CHANNEL} (or 9/10) Runtime not found and --skip-dotnet-install was set." >&2
    exit 1
  fi
  INSTALL_DIR="${HOME}/.dotnet${DOTNET_MAJOR}"
  echo "[cloud_sample] Installing user-space .NET ${DOTNET_CHANNEL} Runtime into ${INSTALL_DIR} ..."
  INSTALLER_TMP="$(mktemp /tmp/dotnet-install.XXXXXX.sh)"
  trap 'rm -f "${INSTALLER_TMP}"' EXIT
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "https://dot.net/v1/dotnet-install.sh" -o "${INSTALLER_TMP}"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "${INSTALLER_TMP}" "https://dot.net/v1/dotnet-install.sh"
  else
    echo "[cloud_sample] ERROR: Neither curl nor wget is available to download dotnet-install.sh." >&2
    exit 1
  fi
  bash "${INSTALLER_TMP}" --channel "${DOTNET_CHANNEL}" --runtime dotnet --install-dir "${INSTALL_DIR}"
  rm -f "${INSTALLER_TMP}"
  trap - EXIT
  export DOTNET_ROOT="${INSTALL_DIR}"
  export PATH="${INSTALL_DIR}:${PATH}"
  DOTNET_BIN="$(find_dotnet_for_major "${DOTNET_MAJOR}" || true)"
  if [[ -z "${DOTNET_BIN}" ]]; then
    echo "[cloud_sample] ERROR: .NET ${DOTNET_CHANNEL} Runtime installation did not register Microsoft.NETCore.App ${DOTNET_MAJOR}.x." >&2
    exit 1
  fi
fi

# 2b. When running on .NET 10+, ensure 0Harmony.dll is CoreCLR 10 compatible (Lib.Harmony 2.4.3+)
if "${DOTNET_BIN}" --list-runtimes 2>/dev/null | grep -q "Microsoft\.NETCore\.App 10\."; then
  if [[ "${SKIP_DOTNET_INSTALL}" -eq 0 ]]; then
    python3 "${REPO_ROOT}/scripts/pack_cloud_runtime.py" --ensure-harmony-net10 "${STS2_LIB_DIR}"
  fi
fi

if [[ -d "$(dirname "${DOTNET_BIN}")/shared" ]]; then
  export DOTNET_ROOT="$(dirname "${DOTNET_BIN}")"
fi
export STS2_DOTNET_BIN="${DOTNET_BIN}"
export STS2_LIB="${STS2_LIB_DIR}"
export DOTNET_CLI_TELEMETRY_OPTOUT=1
export DOTNET_NOLOGO=1

echo "[cloud_sample] dotnet=${DOTNET_BIN} workers=${WORKERS} runs/char=${RUNS} A${ASCENSION} explore=${EXPLORE_RATE}"

# 3. Resolve character list
if [[ "${CHARACTERS}" == "ALL" ]] || [[ "${CHARACTERS}" == "all" ]]; then
  CHAR_LIST=(Ironclad Silent Defect Regent Necrobinder Fool)
else
  IFS=',' read -r -a CHAR_LIST <<< "${CHARACTERS}"
fi

mkdir -p "${OUT_DIR}"

# 4. Run multi-character sampling
OVERALL_STATUS=0
for raw_char in "${CHAR_LIST[@]}"; do
  char_trimmed="$(echo "${raw_char}" | tr -d '[:space:]')"
  [[ -z "${char_trimmed}" ]] && continue
  char_lower="$(echo "${char_trimmed}" | tr '[:upper:]' '[:lower:]')"
  case "${char_lower}" in
    ironclad) char_norm="Ironclad" ;;
    silent) char_norm="Silent" ;;
    defect) char_norm="Defect" ;;
    regent) char_norm="Regent" ;;
    necrobinder) char_norm="Necrobinder" ;;
    fool) char_norm="Fool" ;;
    *)
      echo "[cloud_sample] ERROR: Unsupported character '${char_trimmed}'" >&2
      exit 2
      ;;
  esac

  char_jsonl="${OUT_DIR}/${char_lower}_a${ASCENSION}.jsonl"
  char_summary="${OUT_DIR}/${char_lower}_a${ASCENSION}_summary.json"
  char_seed_prefix="${SEED_PREFIX}_${char_lower}_a${ASCENSION}"

  echo "[cloud_sample] === Sampling ${char_norm} (${RUNS} runs, prefix=${char_seed_prefix}) ==="
  CMD=(
    python3 "${REPO_ROOT}/scripts/headless_sampler.py"
    --character "${char_norm}"
    --ascension "${ASCENSION}"
    --runs "${RUNS}"
    --start-index "${START_INDEX}"
    --seed-prefix "${char_seed_prefix}"
    --workers "${WORKERS}"
    --explore-rate "${EXPLORE_RATE}"
    --build-id "${BUILD_ID}"
    --catalog "${CATALOG_PATH}"
    --dll "${DLL_PATH}"
    --dotnet "${DOTNET_BIN}"
    --timeout "${TIMEOUT_SEC}"
    --output-jsonl "${char_jsonl}"
    --summary-json "${char_summary}"
  )
  if [[ -n "${POLICY_TAG}" ]]; then
    CMD+=(--policy-tag "${POLICY_TAG}")
  fi
  if [[ ${#EXTRA_FLAGS[@]} -gt 0 ]]; then
    CMD+=("${EXTRA_FLAGS[@]}")
  fi

  if ! "${CMD[@]}"; then
    echo "[cloud_sample] WARN: ${char_norm} finished with partial run errors (continuing batch)." >&2
    OVERALL_STATUS=1
  fi
done

# 5. Pack telemetry-only archive (zero game binaries)
mkdir -p "$(dirname "${PACK_OUT}")"
tar -czf "${PACK_OUT}" -C "$(dirname "${OUT_DIR}")" "$(basename "${OUT_DIR}")"

PACK_SIZE="$(du -h "${PACK_OUT}" | awk '{print $1}')"
echo "========================================================================"
echo "[cloud_sample] DONE (status=${OVERALL_STATUS})"
echo "  raw_dir  : ${OUT_DIR}"
echo "  archive  : ${PACK_OUT} (${PACK_SIZE})"
echo "  Next step: Download ${PACK_OUT} to your local Mac for evaluation/tuning or Colab training."
exit "${OVERALL_STATUS}"
