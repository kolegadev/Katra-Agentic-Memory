#!/usr/bin/env bash
# Commit metadata must not carry a machine hostname or a denylisted identity.
#
# The largest identity leak in this repository's history was not in any file:
# it was the author/committer identity on 744 commits — a real name, personal
# addresses, machine hostnames and agent names. No content scan can see that,
# so it needs its own gate.
#
# THIS SCRIPT CONTAINS NO NAMES ON PURPOSE. See check-no-personal-names.sh:
# a public denylist re-publishes what it forbids. The name list arrives at run
# time through PRIVACY_DENYLIST (CI secret) or private/identity-denylist.txt.
#
# A FAILURE REPORTS THE ENTRY'S INDEX, NOT ITS TEXT. Actions logs on a public
# repository are public; a gate that prints the identity it caught would leak
# it into the build log. Look the index up in the private list instead.
#
# Requires full history (`fetch-depth: 0` in actions/checkout), or the gate
# only sees the checkout's depth.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

fail=0

# WHAT IS SCANNED: branch, remote and tag history — the commits a human
# authors and publishes.
#
# NOT SCANNED: refs/pull/*/merge. GitHub synthesises that commit when a pull
# request opens, and it is authored with the PULL REQUEST AUTHOR'S ACCOUNT
# EMAIL, not with anything the contributor set on the commit. Scanning it
# turns every PR red for a value the PR cannot change, and the real fix is an
# account setting: enable "Keep my email addresses private" so web-flow
# commits are authored as `<id>+<login>@users.noreply.github.com`.
#
# Deliberately not `--all`, not `--remotes`, and not `HEAD`:
#   --all / --remotes   also match refs/remotes/pull/<n>/merge, which is
#                       exactly the synthetic commit above (actions/checkout
#                       stores it under refs/remotes).
#   HEAD                in CI *is* that merge commit.
# So: local branches, origin's remote-tracking branches, and tags.
REFS=(--branches --tags)
if git for-each-ref --format='%(refname)' refs/remotes/origin | head -1 | grep -q .; then
  REFS+=(--remotes=origin)
fi
if ! git log "${REFS[@]}" --format=%H -n 1 >/dev/null 2>&1; then
  REFS=(HEAD)
fi

# ---- 1. machine-local addresses ----------------------------------------
# `someone@<Host>.local` is never a valid public identity; it publishes the
# machine name in every commit it touches.
host_hits="$(git log "${REFS[@]}" --format='%H %an <%ae> | %cn <%ce>' \
  | grep -iE '@[A-Za-z0-9_-]+\.local>' || true)"

if [ -n "$host_hits" ]; then
  count="$(printf '%s\n' "$host_hits" | wc -l | tr -d ' ')"
  first="$(printf '%s\n' "$host_hits" | head -1 | cut -d' ' -f1)"
  echo "::error::${count} commit(s) authored or committed with a machine-local address (first: ${first}) — use a role identity"
  fail=1
fi

# ---- 2. optional identity denylist -------------------------------------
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
    hits="$(git log "${REFS[@]}" --format='%H %an <%ae> | %cn <%ce>' \
      | grep -iE "(${entry})" || true)"
    if [ -n "$hits" ]; then
      count="$(printf '%s\n' "$hits" | wc -l | tr -d ' ')"
      first="$(printf '%s\n' "$hits" | head -1 | cut -d' ' -f1)"
      echo "::error::${count} commit(s) carry denylisted identity #${i} (first: ${first}) — set user.name/user.email to a role identity"
      fail=1
    fi
  done <<< "$deny"
else
  echo "commit-identity lint: name denylist not supplied (PRIVACY_DENYLIST unset) — structural check only"
fi

[ "$fail" -eq 0 ] || exit 1
echo "commit-identity lint: clean"
