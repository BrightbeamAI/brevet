#!/bin/bash
# =====================================================================
# Brevet + Claude (Desktop / Cowork): one-time local setup
#
#   1. finds Python 3.10+ and creates an isolated env at ~/.brevet/venv
#   2. installs Brevet (from this clone if run inside the repo, otherwise
#      from PyPI)
#   3. creates your governed workspace (default: ~/brevet-cowork)
#   4. sets YOUR identity and mission group in the manifest, and turns on
#      automatic capture for this workspace (your consent, recorded there)
#   5. registers the Brevet MCP server with the Claude desktop app
#
# Usage:
#   bash setup.sh [--workspace DIR] [--owner you@org.com]
#                 [--mission-group name] [--claude-config PATH]
#                 [--chap-workspace wsp_id]
#
# Defaults: workspace ~/brevet-cowork; owner from `git config user.email`;
# mission group "review_board"; Claude config at the macOS location.
# Safe to re-run. Nothing leaves your machine.
# =====================================================================
set -euo pipefail

WORKSPACE="$HOME/brevet-cowork"
OWNER_EMAIL="$(git config user.email 2>/dev/null || true)"
MISSION="review_board"
CLAUDE_CFG="$HOME/Library/Application Support/Claude/claude_desktop_config.json"
CHAP_WS=""   # set with --chap-workspace to enable the CHAP relay

while [ $# -gt 0 ]; do
  case "$1" in
    --workspace|--owner|--mission-group|--claude-config|--chap-workspace)
      [ $# -ge 2 ] || { echo "$1 needs a value"; exit 1; };;
    *) echo "unknown option: $1"; exit 1;;
  esac
  case "$1" in
    --workspace)      WORKSPACE="$2";;
    --owner)          OWNER_EMAIL="$2";;
    --mission-group)  MISSION="$2";;
    --claude-config)  CLAUDE_CFG="$2";;
    --chap-workspace) CHAP_WS="$2";;
  esac
  shift 2
done
if [ -z "$OWNER_EMAIL" ]; then
  printf "Your email (used as the accountable identity human:<email>): "
  read -r OWNER_EMAIL
fi
OWNER_EMAIL="${OWNER_EMAIL#human:}"
MISSION="${MISSION#mission_group:}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_DIR="$HOME/.brevet/venv"
BREVET="$VENV_DIR/bin/brevet"

echo "==> [1/5] Checking Python (need 3.10+)"
PY=""
for CAND in python3.14 python3.13 python3.12 python3.11 python3.10 python3 \
            /opt/homebrew/bin/python3.14 /opt/homebrew/bin/python3.13 \
            /opt/homebrew/bin/python3.12 /usr/local/bin/python3.13 \
            /usr/local/bin/python3.12; do
  if command -v "$CAND" >/dev/null 2>&1 && \
     "$CAND" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
    PY="$(command -v "$CAND")"; break
  fi
done
[ -n "$PY" ] || { echo "No Python 3.10+ found. brew install python@3.13"; exit 1; }
echo "    using $PY ($("$PY" -V))"

# Checked before anything is installed: a config that cannot be read is yours
# to repair, and is never replaced.
if [ -f "$CLAUDE_CFG" ] && ! "$PY" -c 'import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
sys.exit(0 if isinstance(cfg, dict) else 1)' "$CLAUDE_CFG" 2>/dev/null; then
  echo "    $CLAUDE_CFG is not valid JSON, so the Brevet server cannot be added to it."
  echo "    Repair the file, then run this script again. Nothing was changed."
  exit 1
fi

echo "==> [2/5] Installing Brevet into $VENV_DIR"
mkdir -p "$HOME/.brevet"
"$PY" -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install --quiet --upgrade pip
if [ -f "$SCRIPT_DIR/../../pyproject.toml" ]; then
  "$VENV_DIR/bin/pip" install --quiet -e "$(cd "$SCRIPT_DIR/../.." && pwd)"
else
  "$VENV_DIR/bin/pip" install --quiet --upgrade "brevet>=0.5.0"
fi
"$VENV_DIR/bin/python" -c "import brevet, mcp" || {
  echo "    ERROR: brevet or mcp failed to import"; exit 1; }
echo "    installed: $("$BREVET" version) + mcp OK"

mkdir -p "$WORKSPACE"
WORKSPACE="$(cd "$WORKSPACE" && pwd)"   # Claude starts the server from another folder
echo "==> [3/5] Creating your governed workspace: $WORKSPACE"
cp -R "$SCRIPT_DIR/tools" "$WORKSPACE/" 2>/dev/null || true
mkdir -p "$WORKSPACE/governed"
[ -f "$WORKSPACE/governed/families.yaml" ] || \
  cp "$SCRIPT_DIR/governed/families.yaml" "$WORKSPACE/governed/families.yaml"
# pre-approve the brevet tools that read or add evidence, for sessions in this
# folder; Claude still asks before a decision, a release, a rollback or a recall
mkdir -p "$WORKSPACE/.claude"
[ -f "$WORKSPACE/.claude/settings.json" ] || \
  cp "$SCRIPT_DIR/settings/claude-settings.json" "$WORKSPACE/.claude/settings.json"
if [ -n "$CHAP_WS" ]; then
  mkdir -p "$WORKSPACE/chap-sink"
  [ -f "$WORKSPACE/chap-sink/README.md" ] || \
    cp "$SCRIPT_DIR/chap-sink-README.md" "$WORKSPACE/chap-sink/README.md"
fi
if [ ! -f "$WORKSPACE/agent.yaml" ]; then
  "$BREVET" init --agent cowork_assistant --directory "$WORKSPACE" --owner "human:$OWNER_EMAIL"
else
  echo "    workspace already initialised, leaving the chain untouched"
fi

echo "==> [4/5] Setting your identity in the manifest"
"$VENV_DIR/bin/python" - "$WORKSPACE/agent.yaml" "$OWNER_EMAIL" "$MISSION" "$BREVET" "$WORKSPACE" <<'PYEOF'
import sys, yaml
from brevet.workdir import write_atomic
p, email, mission, brevet, ws = sys.argv[1:6]
m = yaml.safe_load(open(p, encoding="utf-8"))
before = yaml.safe_dump(m, sort_keys=False)
if m.get("agent") in (None, "my_agent"):
    m["agent"] = "cowork_assistant"   # readable name in status and lockfiles
ident = m.setdefault("identity_policy", {})
if ident.get("agent_id") in (None, "my_agent"):
    ident["agent_id"] = "cowork_assistant"
ident["owner"] = f"human:{email}"
ident["mission_group"] = f"mission_group:{mission}"
# Running this setup is the owner's consent to automatic capture: the MCP
# server then tells sessions to record corrections without being asked.
m.setdefault("runtime_safety", {}).setdefault("evidence", {})["auto_capture"] = True
if not m.get("signature"):   # Brevet cannot run Claude, so eval cases would only fill the queue
    m["runtime_safety"].setdefault("dream", {}).setdefault("eval_cases", False)
after = yaml.safe_dump(m, sort_keys=False)
if after != before:  # leave a released manifest untouched when nothing changes
    write_atomic(p, after)
print(f"    agent: {m['agent']}   owner: human:{email}   mission group: mission_group:{mission}")
print("    automatic capture: on (runtime_safety.evidence.auto_capture in agent.yaml)")
if after != before and m.get("signature"):
    print("    agent.yaml changed after its last release. Release it so sessions keep")
    print("    receiving governed rules (brevet_active serves none until then):")
    print(f"      '{brevet}' release --workdir '{ws}/.brevet' \\")
    print(f"        --to-version <next version> --approver human:{email}")
PYEOF

echo "==> [5/5] Registering the Brevet MCP server with Claude"
"$VENV_DIR/bin/python" - "$CLAUDE_CFG" "$BREVET" "$WORKSPACE" <<'PYEOF'
import json, os, shutil, sys, time
from brevet.workdir import write_atomic
cfg_path, brevet_bin, ws = sys.argv[1], sys.argv[2], sys.argv[3]
cfg = {}
if os.path.exists(cfg_path):
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    shutil.copy2(cfg_path, cfg_path + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
cfg.setdefault("mcpServers", {})["brevet"] = {
    "command": brevet_bin,
    "args": ["mcp", "--workdir", os.path.join(ws, ".brevet"),
             "--manifest-path", os.path.join(ws, "agent.yaml")]}
write_atomic(cfg_path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
print(f"    wrote {cfg_path}" + (" (backup saved beside it)" if len(cfg) > 1 or
                                 len(cfg["mcpServers"]) > 1 else ""))
PYEOF

echo ""
echo "======================================================================"
echo " Done. Final steps:"
echo "  1. Quit Claude completely and reopen it."
echo "  2. Save the capture skill: open skill/SKILL.md from this example in"
echo "     a Claude chat and say 'save this as a skill named brevet-capture'."
echo "  3. In a new conversation, try: 'call brevet_status'."
echo "  4. Schedule the weekly dawn digest: paste digest/dawn-digest.md"
echo "     into Claude and ask for a Friday 9am scheduled task, then"
echo "     click Run now once to pre-approve its tools."
if [ -n "$CHAP_WS" ]; then
echo " CHAP relay enabled for workspace $CHAP_WS: the digest reads the"
echo "   audit into $WORKSPACE/chap-sink and ingests it as evidence."
fi
echo " Your workspace: $WORKSPACE   (ledger, keys and archive under .brevet/)"
echo " Tool permissions: $WORKSPACE/.claude/settings.json pre-approves the"
echo "   brevet tools that read or add evidence, for sessions in that folder."
echo "   Claude asks you before it decides, releases, rolls back or recalls."
echo "======================================================================"
