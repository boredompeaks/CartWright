#!/usr/bin/env bash
# Scans git history with the repository policy (.gitleaks.toml). Fails closed.
#   secret-scan.sh range BASE HEAD   commits in BASE..HEAD (all of HEAD if BASE is unknown)
#   secret-scan.sh all               every ref
set -euo pipefail

case "${1:-}" in
  range)
    base="${2:?BASE}" head="${3:?HEAD}"
    git rev-parse --verify --quiet "${head}^{commit}" >/dev/null || {
      echo "secret-scan: unknown head commit ${head}" >&2
      exit 1
    }
    # A new branch or a force push has no usable base: scan more, never less.
    if git rev-parse --verify --quiet "${base}^{commit}" >/dev/null; then
      revs="${base}..${head}"
    else
      revs="${head}"
    fi
    ;;
  all) revs="--all" ;;
  *)
    echo "usage: secret-scan.sh range BASE HEAD | all" >&2
    exit 64
    ;;
esac

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# gitleaks also exits 0 when its git dies without a message, and its commit
# count skips deletions and binaries. So require proof that `git log` finished.
cat >"${work}/git" <<'SHIM'
#!/bin/sh
"$SCAN_GIT" "$@" || exit
case " $* " in *" log "*) : >"$SCAN_GIT_LOG_OK" ;; esac
SHIM
chmod +x "${work}/git"

# remerge: shows what a merge resolution added. text/no-textconv: a
# .gitattributes entry must not hide a file from the scan.
status=0
SCAN_GIT="$(command -v git)" SCAN_GIT_LOG_OK="${work}/git-log-ok" PATH="${work}:${PATH}" \
  "${GITLEAKS_BIN:-gitleaks}" git . \
  --log-opts="--full-history --diff-merges=remerge --text --no-textconv ${revs}" \
  --redact --no-banner --no-color --ignore-gitleaks-allow --exit-code=2 \
  --report-format=json --report-path="${work}/report.json" 2>&1 |
  tee "${work}/log" || status=$?

if grep -q ' ERR ' "${work}/log" || [ ! -e "${work}/git-log-ok" ]; then
  echo "secret-scan: the scanner or git failed; treating the scan as failed. Re-run it." >&2
  exit 1
fi

if [ "$status" -eq 2 ]; then
  # Locations only: these logs are public.
  python3 -c 'import json, sys
for f in json.load(open(sys.argv[1])):
    print("finding:", json.dumps(f["Fingerprint"]))' "${work}/report.json"
  echo "secret-scan: rotate the credential first. See 'Secret scanning' in CONTRIBUTING.md."
fi
exit "$status"
