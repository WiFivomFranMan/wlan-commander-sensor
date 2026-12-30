#!/bin/sh
# AI Your Pi: is this laptop ready? Looks only. Changes nothing, sends nothing about you.
ok=0; bad=0
yes() { echo "  OK    $1"; ok=$((ok+1)); }
no()  { echo "  TO DO $1"; bad=$((bad+1)); }
has() { command -v "$1" >/dev/null 2>&1; }
echo "AI Your Pi: laptop check"
# Every Mac has a /usr/bin/git, but without Apple's tools it only opens a window that offers to install them.
if has git && { [ "$(uname -s)" != Darwin ] || [ "$(command -v git)" != /usr/bin/git ] || xcode-select -p >/dev/null 2>&1; }
then yes "git"; else no "git is missing (Mac: xcode-select --install, Linux: sudo apt install git)"; fi
has ssh && has scp && yes "ssh and scp" || no "ssh or scp is missing"
ai=""
for a in claude codex agy; do has $a && ai="$ai $a"; done
if [ -n "$ai" ]; then yes "AI on this laptop:$ai"
elif has gemini; then no "only the old gemini command: free Google accounts need Antigravity CLI (agy) since June 2026"
else no "no AI found. Install one: Claude Code, Codex or Antigravity CLI (Gemini)"; fi
free=$(df -Pk "$HOME" | awk 'NR==2 {print int($4/1048576)}')
[ "$free" -ge 10 ] && yes "$free GB free" || no "only $free GB free, 10 needed"
case "$(uname -s)-$(uname -m)" in
  Darwin-arm64)  p="/Applications/PCAPAI Desktop.app/Contents/MacOS/pcapai"; m="Mac with Apple chip" ;;
  Darwin-*)      p=""; m="Intel Mac: PCAPAI has no version for it, work with a neighbour on day 2" ;;
  Linux-x86_64)  p="/usr/bin/pcapai"; m="Linux" ;;
  *)             p=""; m="this system has no PCAPAI version, work with a neighbour on day 2" ;;
esac
need="27.1"      # the version of the class
p=${PCAPAI:-$p}  # installed somewhere else? PCAPAI=/path/to/pcapai sh check-laptop.sh
if [ -z "$p" ]; then no "$m"
elif [ ! -x "$p" ]; then no "PCAPAI is not installed ($m)"
else
  v=$("$p" --version 2>/dev/null | head -n 1)
  if echo "$v" | awk -v need="$need" '{split(need, n, "."); if (match($0, /[0-9]+\.[0-9]+/)) {split(substr($0, RSTART, RLENGTH), h, "."); ok = h[1]+0 > n[1]+0 || (h[1]+0 == n[1]+0 && h[2]+0 >= n[2]+0)}} END {exit !ok}'
  then yes "PCAPAI: $v"; else no "PCAPAI is too old for the class: ${v:-no version}. It needs $need or newer"; fi
fi
echo
echo "$ok fine, $bad to do."
echo "One thing no script can see: start your AI and ask it one question. An answer means you are signed in."
[ "$bad" -eq 0 ] || echo "Installed it just now? Open a new terminal window and check again."
[ "$bad" -eq 0 ]
