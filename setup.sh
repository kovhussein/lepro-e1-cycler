#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

REPO="${1:-kovhussein/lepro-e1-cycler}"

echo "=== Lepro E1 GitHub Actions Setup ==="
echo "Repo: $REPO"
echo ""
echo "Tip: Use a 2nd Lepro account (with your E1 shared to it) so your phone app stays signed in."
echo ""

read -r -p "Lepro email: " LEPRO_EMAIL
read -r -s -p "Lepro password (hidden): " LEPRO_PASSWORD
echo ""
echo ""

if [ -z "$LEPRO_EMAIL" ] || [ -z "$LEPRO_PASSWORD" ]; then
  echo "Error: Email and password cannot be empty." >&2
  exit 1
fi

if [ ! -d .venv ]; then
  echo "Creating Python virtual environment..."
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi

echo "1/4 Testing Lepro Cloud login and listing devices/themes..."
LIST_OUTPUT="$(LEPRO_EMAIL="$LEPRO_EMAIL" LEPRO_PASSWORD="$LEPRO_PASSWORD" .venv/bin/python lepro_cycler.py --list 2>&1)" || {
  echo "$LIST_OUTPUT"
  echo ""
  echo "Login or discovery failed. Please double-check your Lepro email/password." >&2
  exit 1
}
echo "$LIST_OUTPUT"
echo ""

if echo "$LIST_OUTPUT" | grep -q "code -904"; then
  echo "Your shared account cannot list saved scenes directly (Lepro code -904)."
  read -r -p "Export themes once from your primary Lepro account into themes.json? [y/N]: " EXPORT_CHOICE
  if [[ "$EXPORT_CHOICE" =~ ^[Yy]$ ]]; then
    read -r -p "Primary Lepro email: " PRIMARY_EMAIL
    read -r -s -p "Primary Lepro password (hidden): " PRIMARY_PASSWORD
    echo ""
    LEPRO_EMAIL="$PRIMARY_EMAIL" LEPRO_PASSWORD="$PRIMARY_PASSWORD" .venv/bin/python lepro_cycler.py --export-themes themes.json
    git add themes.json
    git commit -m "Add exported Lepro E1 themes"
    git push
    echo "Committed and pushed themes.json to your private repo."
    echo ""
  fi
fi

echo "2/4 Testing a live theme change right now (--force)..."
LEPRO_EMAIL="$LEPRO_EMAIL" LEPRO_PASSWORD="$LEPRO_PASSWORD" .venv/bin/python lepro_cycler.py --force
echo ""

echo "3/4 Saving LEPRO_EMAIL and LEPRO_PASSWORD as GitHub Actions secrets..."
printf '%s' "$LEPRO_EMAIL" | gh secret set LEPRO_EMAIL --repo "$REPO"
printf '%s' "$LEPRO_PASSWORD" | gh secret set LEPRO_PASSWORD --repo "$REPO"
echo "Secrets saved!"
echo ""

echo "4/4 Enabling and triggering a test run of the GitHub Actions workflow..."
gh workflow enable cycle-themes.yml --repo "$REPO"
gh workflow run cycle-themes.yml --repo "$REPO" -f action=cycle -f force=true
echo ""
echo "Done! Your Lepro E1 will now cycle themes automatically every 15 minutes while ON."
echo "View runs anytime: https://github.com/$REPO/actions"
