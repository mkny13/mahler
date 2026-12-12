#!/bin/sh
# Install or refresh the Mahler daemon. Safe to re-run. Does not start it:
# it prints the launchctl command for that.
set -eu
M="$HOME/.mahler"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$M/bin" "$M/logs" "$HOME/.local/bin" "$HOME/Library/LaunchAgents"

remote=$(git -C "$SRC" remote get-url origin)
[ -d "$M/app/.git" ] || git clone -q "$remote" "$M/app"
git -C "$M/app" fetch -q origin
git -C "$M/app" checkout -q --detach origin/main

cp "$SRC/launcher/mahler-launcher" "$M/bin/mahler-launcher"
chmod +x "$M/bin/mahler-launcher"
# Named wrapper so Full Disk Access can be granted to it instead of /bin/sh.
# Rebuilding changes the signature and voids the grant, so only rebuild when
# the source changes.
if [ "$(uname -s)" = "Darwin" ]; then
  want=$(shasum -a 256 "$SRC/launcher/mahler-launch.c" | cut -d' ' -f1)
  have=$(cat "$M/bin/mahler-launch.sha256" 2>/dev/null || true)
  if [ ! -x "$M/bin/mahler-launch" ] || [ "$want" != "$have" ]; then
    tmpbin=$(mktemp "$M/bin/mahler-launch.XXXXXX")
    trap 'rm -f "$tmpbin"' EXIT
    clang -O2 -Wall -Werror -o "$tmpbin" "$SRC/launcher/mahler-launch.c"
    codesign --force --sign - --identifier local.mahler.launch "$tmpbin"
    chmod 755 "$tmpbin"
    mv -f "$tmpbin" "$M/bin/mahler-launch"
    printf '%s\n' "$want" > "$M/bin/mahler-launch.sha256"
    echo "grant Full Disk Access to ~/.mahler/bin/mahler-launch"
  fi
fi
sed "s#__HOME__#$HOME#g" "$SRC/launcher/local.mahler.plist" \
  > "$HOME/Library/LaunchAgents/local.mahler.plist"
sed "s#__HOME__#$HOME#g" "$SRC/launcher/local.mahler.trello-poll.plist" \
  > "$HOME/Library/LaunchAgents/local.mahler.trello-poll.plist"
[ -f "$M/config.toml" ] || cp "$SRC/config.example.toml" "$M/config.toml"
ln -sf "$M/app/bin/mahler" "$HOME/.local/bin/mahler"

echo "installed. app at $(git -C "$M/app" rev-parse --short HEAD); config at $M/config.toml"
echo "start:  launchctl bootstrap gui/$(id -u) $HOME/Library/LaunchAgents/local.mahler.plist"
echo "stop:   launchctl bootout gui/$(id -u)/local.mahler"
echo "poll:   launchctl bootstrap gui/$(id -u) $HOME/Library/LaunchAgents/local.mahler.trello-poll.plist"
