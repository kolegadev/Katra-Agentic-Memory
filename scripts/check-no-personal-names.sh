#!/usr/bin/env bash
# Tracked files must not carry private data: deployment addresses, absolute
# home paths, a tracked .env, or a tracked private/ tree — and, when the
# private denylist is supplied, no personal or agent name.
#
# THIS SCRIPT CONTAINS NO NAMES ON PURPOSE. A public denylist that spells out
# the identities it forbids re-publishes them — the first revision of this
# check listed every agent and the operator's surname in the clear, which is
# the same leak in a new place. The name list is supplied at run time through
# PRIVACY_DENYLIST (a CI repository secret, or private/identity-denylist.txt
# locally). The structural checks below need no list and always run.
#
# A FAILURE REPORTS THE ENTRY'S INDEX, NOT ITS TEXT. Actions logs on a public
# repository are public; a gate that prints the identity it caught would leak
# it into the build log. Look the index up in the private list instead.
#
# Why the check exists: the rule was written in AGENTS.md and then violated
# 500+ times. A rule CI does not measure is an aspiration, and aspirations rot.
#
# SCOPE IS THE WHOLE TREE. An earlier revision scanned only a hand-listed set
# of paths for addresses and omitted `docs/`, which is why the public history
# carried hundreds of host references for months. A denylist that does not
# cover every path cannot fail closed.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

fail=0

# ---- 1. deployment addresses -------------------------------------------
# Placeholder ranges are allowed by construction:
#   100.64.0.x   tailnet placeholders + the vault SSRF-guard CIDR
#   192.0.2.x    TEST-NET-1
#   203.0.113.x  TEST-NET-3
ADDRS='100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3}|[0-9a-z-]+\.ts\.net'

addr_hits="$( { git grep -nIiE "$ADDRS" -- . \
  ':!private' \
  ':!scripts/check-no-personal-names.sh' \
  ':!*.lock' || true; } | grep -vE '100\.64\.0\.[0-9]' || true )"

if [ -n "$addr_hits" ]; then
  printf '%s\n' "$addr_hits" | head -40
  echo "::error::deployment address(es) in tracked files — placeholders are 100.64.0.x, 192.0.2.x, 203.0.113.x"
  fail=1
fi

# ---- 2. absolute home paths --------------------------------------------
# The generic /home/you/ and /Users/you/ examples in docs are allowed.
path_hits="$(git grep -nE '/home/[A-Za-z0-9_.-]+/|/Users/[A-Za-z0-9_.-]+/' -- . ':!private' \
  | grep -vE '/(home|Users)/you/' || true)"

if [ -n "$path_hits" ]; then
  printf '%s\n' "$path_hits" | head -40
  echo "::error::absolute home paths in tracked files — use ~ or \$HOME"
  fail=1
fi

# ---- 3. tracked .env and private/ --------------------------------------
env_files="$(git ls-files | grep -E '(^|/)\.env$' || true)"
if [ -n "$env_files" ]; then
  echo "::error::tracked .env file(s):"
  echo "$env_files"
  fail=1
fi

tracked_private="$(git ls-files private/ || true)"
if [ -n "$tracked_private" ]; then
  echo "::error::Files under private/ are tracked — copy with plain cp/mv; an explicit git add bypasses .gitignore."
  echo "$tracked_private"
  fail=1
fi

# ---- 4. optional name denylist -----------------------------------------
# One entry per line. Supplied by CI secret or a local private/ file, never
# committed. Silence when unset is deliberate: forks and local clones that
# lack the secret still get checks 1-3.
deny=""
if [ -n "${PRIVACY_DENYLIST:-}" ]; then
  deny="$PRIVACY_DENYLIST"
elif [ -f private/identity-denylist.txt ]; then
  deny="$(cat private/identity-denylist.txt)"
fi

if [ -n "$deny" ]; then
  i=0
  while IFS= read -r entry; do
    i=$((i + 1))
    case "$entry" in ''|'#'*) continue ;; esac
    name_hits="$(git grep -nIiE "(${entry})" -- . \
      ':!private' \
      ':!scripts/check-no-personal-names.sh' \
      ':!scripts/check-commit-identities.sh' \
      ':!*.lock' || true)"
    if [ -n "$name_hits" ]; then
      # file:line only — never the matched text, see the header.
      printf '%s\n' "$name_hits" | cut -d: -f1,2 | head -20
      echo "::error::personal or agent name #${i} in tracked files — use a role word (the operator, agent-a, host-a)"
      fail=1
    fi
  done <<< "$deny"
else
  echo "privacy lint: name denylist not supplied (PRIVACY_DENYLIST unset) — structural checks only"
fi

[ "$fail" -eq 0 ] || exit 1
echo "privacy lint: no deployment addresses, no home paths, no tracked .env or private/"
