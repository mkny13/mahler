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
  # One named launcher per long-lived service (mahler#2317), from one source.
  # Same rule: a rebuild voids the grants, so rebuild only on change.
  for name in run serve poll gateway; do
    bin="$M/bin/mahler-$name"
    want=$( (printf '%s\n' "$name"; cat "$SRC/launcher/mahler-spawn.c") | shasum -a 256 | cut -d' ' -f1)
    have=$(cat "$bin.sha256" 2>/dev/null || true)
    [ -x "$bin" ] && [ "$want" = "$have" ] && continue
    tmpbin=$(mktemp "$bin.XXXXXX")
    trap 'rm -f "$tmpbin"' EXIT
    clang -O2 -Wall -Werror "-DSERVICE_ID=\"$name\"" -o "$tmpbin" "$SRC/launcher/mahler-spawn.c"
    codesign --force --sign - --identifier "local.mahler.$name" "$tmpbin"
    chmod 755 "$tmpbin"
    mv -f "$tmpbin" "$bin"
    printf '%s\n' "$want" > "$bin.sha256"
    echo "grant Full Disk Access to ~/.mahler/bin/mahler-$name"
    if [ "$name" = run ]; then
      echo "grant Accessibility to ~/.mahler/bin/mahler-run (replaces the python3.15 grant; then remove that one)"
    fi
  done
fi
sed "s#__HOME__#$HOME#g" "$SRC/launcher/local.mahler.plist" \
  > "$HOME/Library/LaunchAgents/local.mahler.plist"
sed "s#__HOME__#$HOME#g" "$SRC/launcher/local.mahler.trello-poll.plist" \
  > "$HOME/Library/LaunchAgents/local.mahler.trello-poll.plist"
sed "s#__HOME__#$HOME#g" "$SRC/launcher/local.mahler.serve.plist" \
  > "$HOME/Library/LaunchAgents/local.mahler.serve.plist"
[ -f "$M/config.toml" ] || cp "$SRC/config.example.toml" "$M/config.toml"
ln -sf "$M/app/bin/mahler" "$HOME/.local/bin/mahler"

echo "installed. app at $(git -C "$M/app" rev-parse --short HEAD); config at $M/config.toml"
echo "start:  launchctl bootstrap gui/$(id -u) $HOME/Library/LaunchAgents/local.mahler.plist"
echo "stop:   launchctl bootout gui/$(id -u)/local.mahler"
echo "poll:   launchctl bootstrap gui/$(id -u) $HOME/Library/LaunchAgents/local.mahler.trello-poll.plist"
echo "serve:  launchctl bootstrap gui/$(id -u) $HOME/Library/LaunchAgents/local.mahler.serve.plist"
