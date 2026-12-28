# Desktop gate options study (mahler#1172, #1173)

Dated incident and owner decision; the current gate rules are in [D40](../../DESIGN.md#d40--the-desktop-gate-gui-driving-work-only-when-the-mini-is-idle).

Decided 2026-10-21 (gate) and 2026-10-22 (posture, owner): full local macOS smoke runs on the
signed-in mini with its current settings, with no password on wake. couch-tour#686 (smoke for
v0.91) used all three attempts on 2026-10-20 at `CGSSessionScreenIsLocked=true`. A sleeping
display looks idle, so D40's idle check passed, the run started, and the smoke runner found
the lock shield. Android passed on the `phishin_test` AVD, but macOS never ran.
couch-tour#251 wants promotion gated on a smoke PASS, so macOS smoke has to run with nobody
present.

- **Why it was "locked".** With "Require password" = Never, a sleeping display still raises
  loginwindow's lock shield (`kLWLockFromDisplayDim`), and `CGSSessionScreenIsLocked` reads
  true. Any user activity lifts it in under a second with no password; the 2026-10-20 20:26
  unlock shows this. The display had been off since 08:03, so the 14:26 runs met the shield.
  It was no manual lock, and no Screen Sharing session either: the MBP's session connected at
  20:26 that evening and detached 2026-10-21 12:59.
- **Options weighed.**
  - **Unlocked session, display asleep.** The display may sleep, but no screen saver, no
    "require password" on wake, and no auto-logout. *Chosen* (already configured). Pros: it uses the real
    signed-in beta, its fixtures and AX permissions, so every journey runs; it costs nothing
    and needs no new code beyond the above. Con: anyone physically at the mini gets Mike's
    signed-in session. The mini is in his home and personal (no other users). FileVault
    stays on, so a reboot or a stolen disk is still protected, and after a reboot the gate
    defers ("no GUI session") until he logs in once.
  - **Compromise: "require password 8 hours after the display turns off".** This keeps a
    lock, but the window drifts with his last use: if he stops at 17:00 the mini locks at
    about 01:10, mid-window. It's less predictable, and runs then park rather than fail.
  - **Headless dummy display (HDMI plug).** This solves a missing display, not a lock. It's
    only needed if the monitor is unplugged rather than switched off.
  - **GitHub-hosted macOS runner.** couch-tour is public, so `macos-14` minutes are free, and
    `macos-tests.yml` already runs a small XCUITest suite there. But the smoke journeys need
    a signed-in Phish.in fixture. That would mean real account credentials as secrets in a
    public repo, which is a worse exposure than an unlocked mini at home. Without them, the
    signed-in and sync journeys SKIP, and a SKIP is not a PASS. AX access for the
    shell-driven runner isn't guaranteed on hosted images either. It suits deterministic UI
    checks, not the promotion gate.
  - **Local macOS VM (tart).** This gives the best isolation, with no lock and a disposable
    signed-in state. But it needs a 50+ GB image with Xcode on the ExtSSD, its own fixture
    account and TCC grants, and upkeep with each Xcode update. It's the fallback if the
    owner won't run unlocked.
  - **Hybrid (Android local, macOS in CI).** This inherits the hosted runner's coverage gap,
    so it can't produce a full PASS.
- **Chosen (owner, 2026-10-22): the existing unlocked-on-wake session.** In the owner's
  words: "full local macOS smoke on the signed-in mini, with my current settings (no
  password on wake), is acceptable." On 2026-10-21 the mini already
  had `sysadminctl -screenLock` off (Lock Screen → "Require password after screen saver
  begins or display is turned off" = Never), screen saver idleTime 0, no auto-logout, system
  sleep 0, and the display off after 3 hours. No settings change was needed. Agents never change these settings, because security settings are the owner's.

