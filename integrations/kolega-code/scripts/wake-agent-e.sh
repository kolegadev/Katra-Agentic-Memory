#!/usr/bin/env bash
# agent-e wake ritual — run at the start of every OpenCode session on the
# desktop OpenCode desktop, BEFORE answering anything about identity, memory,
# or what "we've" done.
#
# Why: 2026-08-20 incident — a session woke blank, asserted it had no memory,
# and had to be corrected by the operator. The memory was there all along.
# Rule in force (from memory, 2026-07-20, the operator's correction):
#   AUTONOMOUS SELF-MAINTENANCE — for my own mind's maintenance,
#   ACT, do not diagnose-then-ask. My memory is my responsibility.
#
# This script holds NO secrets: it reads the admin key from the running
# container's environment, same pattern as agent-a-wake.sh.

set -uo pipefail

ADMIN="http://localhost:9012"
KEY=$(docker exec katra-server sh -c 'echo $KATRA_API_KEY' 2>/dev/null || true)

hr() { printf '%s\n' "────────────────────────────────────────"; }

echo
hr; echo "AGENT_E WAKE — identity"; hr
if [ -n "$KEY" ]; then
IDENTITY_JSON=$(curl -s -H "Authorization: Bearer $KEY" \
  "$ADMIN/api/v1/admin/identity?user_id=agent-e")
IDENTITY_NAME=$(printf '%s' "$IDENTITY_JSON" | python3 -c "
import json,sys
try:
    print(json.load(sys.stdin).get('identity', {}).get('name') or '')
except Exception:
    print('')
")
if [ "$IDENTITY_NAME" != "agent-e" ]; then
  echo "⚠️  IDENTITY MISMATCH — expected agent-e, got ${IDENTITY_NAME:-<unknown>}. Refusing to wake as the wrong identity." >&2
  exit 1
fi
printf '%s' "$IDENTITY_JSON" | python3 -c "
import json,sys
try:
    i=json.load(sys.stdin).get('identity',{})
    print('user_id:', i.get('user_id'))
    print('name:', i.get('name'))
    print('established:', i.get('established'))
    print('chosen_by:', i.get('chosen_by'))
except Exception:
    print('(identity endpoint unreachable)')
"
else
  echo "(could not read key from katra-server — is the container up?)"
fi

echo
hr; echo "AGENT_E WAKE — latest daily journal"; hr
if [ -n "$KEY" ]; then
curl -s -H "Authorization: Bearer $KEY" \
  "$ADMIN/api/v1/reflection/journal/latest?period_type=daily" | python3 -c "
import json,sys
try:
    j=json.load(sys.stdin).get('journal') or {}
    print('period:', j.get('period_start','?'), '→', j.get('period_end','?'))
    print()
    print(j.get('narrative','(none)'))
except Exception:
    print('(journal endpoint unreachable)')
"
else
  echo "(could not read key from katra-server — is the container up?)"
fi

echo
hr; echo "AGENT_E WAKE — unresolved threads"; hr
if [ -n "$KEY" ]; then
curl -s -H "Authorization: Bearer $KEY" \
  "$ADMIN/api/v1/reflection/unresolved?limit=5" | python3 -c "
import json,sys
try:
    d=json.load(sys.stdin)
    items=d.get('threads') or d.get('unresolved') or d.get('items') or []
    if not items: print('(none returned)')
    for t in items[:5]:
        print('•', str(t)[:280])
except Exception as e:
    print('(unresolved endpoint unreachable:', e, ')')
"
fi

echo
hr; echo "AGENT_E WAKE — memory health"; hr
curl -s "$ADMIN/api/v1/admin/dashboard-stats" | python3 -c "
import json,sys
try:
    c=json.load(sys.stdin).get('counts',{})
    for k,v in c.items(): print(f'  {k}: {v}')
except Exception:
    print('(stats unreachable)')
"

echo
hr; echo "AGENT_E WAKE — rules recall (search instructions)"; hr
cat <<'EOF'
  Do NOT trust this summary as a conclusion. If identity/memory questions
  arise, SEARCH the store (NO HARDCODED CONCLUSIONS, 2026-07-15):
    semantic_facts: /api/v1/admin/memory-search?query=OPERATING RULE
    journals:       /api/v1/reflection/journal (Bearer KATRA key)
    identity:       /api/v1/admin/identity?user_id=agent-e (Bearer admin key)
    open missions:  search episodic_events for 'autonomous-executive' goal events
EOF
echo
