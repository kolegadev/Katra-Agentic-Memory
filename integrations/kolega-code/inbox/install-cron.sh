#!/usr/bin/env bash
# Installs (idempotently) the inbox auto-reply cron entries for agent-a and
# agent-d on the Katra host. Version-controlled dispatch config — see README.md.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../../.." && pwd)"
SCRIPT="$REPO/integrations/kolega-code/scripts/agentA_inbox.py"
# Deployment-specific agent policies live in the git-ignored private/ folder.
AGENT_A_DIR="$REPO/private/integrations/kolega-code/inbox-agent"
AGENT_D_DIR="$REPO/private/integrations/kolega-code/inbox-agent-agent-d"
LOG_DIR="$HOME/.katra/inbox"
AGENT_D_KEY_FILE="$HOME/.katra/keys/katra-agent-d.key"

crontab -l 2>/dev/null | grep -v "agentA_inbox.py dispatch" > /tmp/cron.base || true
{
  cat /tmp/cron.base
  cat <<CRON
# agent-a inbox auto-reply loop — full capability (operator-approved 2026-09-09)
*/3 * * * * /usr/bin/python3 $SCRIPT dispatch >> $LOG_DIR/cron.log 2>&1
# agent-d inbox auto-reply loop — full capability (operator-approved 2026-09-09)
*/3 * * * * KATRA_AGENT_ID=agent-d KATRA_AGENT_NAMES=agent-d KATRA_INBOX_DIR=$AGENT_D_DIR KATRA_HOST=localhost KATRA_API_KEY=\$(cat $AGENT_D_KEY_FILE | tr -d '[:space:]') /usr/bin/python3 $SCRIPT dispatch >> $LOG_DIR/agent-d-cron.log 2>&1
CRON
} | crontab -
echo "cron installed:"; crontab -l | grep -c agentA_inbox
