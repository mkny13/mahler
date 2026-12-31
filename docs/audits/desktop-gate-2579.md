# Desktop gate: the shield returned during admitted smoke runs (mahler#2579)

Mac mini observations. Log times are EST (UTC-5); probe times are UTC. No setting,
permission or credential was changed, and the screen was never locked deliberately.

## Cause (confirmed from the OS log of the incident)

Source: `/usr/bin/log show` for `loginwindow` and `powerd`, 2026-12-30, during run 21829.

| Time (EST) | Event |
|---|---|
| 16:21:06.010 | `caffeinate` creates `UserIsActive` (the gate's `-u -t 2` wake) |
| 16:21:06.515 | `userActivityChanged`: active, `shieldWindowShowing:1`; unlock starts (previous lock `kLWLockFromDisplayDim`) |
| 16:21:06.812 | `setScreenIsLocked` 0: the shield lifts, so the gate's 3 s check passes |
| 16:21:08.072 | the wake assertion times out |
| 16:21:08.934 | display dims |
| 16:21:18.426 | Couch Tour Beta is still starting |
| 16:21:19.083 | display sleeps; `startScreenLock` `kLWLockFromDisplayDim` |
| 16:21:19.406 | `setScreenIsLocked` 1 |

`pmset -g log` shows the same display on/off pair 2 to 13 s apart at each incident
launch (16:21, 16:34, 17:05 to 17:20). `sysadminctl -screenLock status` said
`screenLock is off`. So a password-free wake lifts the shield only until the display
sleeps again, about 11 s after the two-second assertion ends.

This is a historical record of the real launches, not a controlled re-run.

## Pre-fix: session during a wrapped command

The installed (pre-fix) gate was running a Couch Tour smoke command. A read-only
sampler ran beside it from 13:09:53 to 13:24:54 (172 samples). The display had not
slept that morning, so this window started open and does not show the returning shield.

```
13:09:53.793216Z child-start owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=8598 UserIsActive=1 PreventUserIdleDisplaySleep=0
13:09:55.067368Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=8599 UserIsActive=1 PreventUserIdleDisplaySleep=0
13:09:56.246257Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=8600 UserIsActive=1 PreventUserIdleDisplaySleep=0
13:09:57.396270Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=8601 UserIsActive=1 PreventUserIdleDisplaySleep=0
...
13:24:44.418537Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9488 UserIsActive=1 PreventUserIdleDisplaySleep=0
13:24:49.740249Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9493 UserIsActive=1 PreventUserIdleDisplaySleep=0
13:24:54.181245Z child-end owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9498 UserIsActive=1 PreventUserIdleDisplaySleep=0
```

No sample was locked, and `PreventUserIdleDisplaySleep` was 0 throughout: the gate held
nothing.

## Post-fix: session during a wrapped command

`python3 bin/mahler desktop run -- python3 diag.py 200` from the fix branch:

```
13:26:57.857636Z child-start owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9622 UserIsActive=1 PreventUserIdleDisplaySleep=1
13:26:58.958488Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9623 UserIsActive=1 PreventUserIdleDisplaySleep=1
13:27:00.108629Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9624 UserIsActive=1 PreventUserIdleDisplaySleep=1
13:27:01.271020Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9625 UserIsActive=1 PreventUserIdleDisplaySleep=1
...
13:30:08.990646Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9813 UserIsActive=1 PreventUserIdleDisplaySleep=1
13:30:14.258446Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9818 UserIsActive=1 PreventUserIdleDisplaySleep=1
13:30:18.528637Z child-end owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=9822 UserIsActive=1 PreventUserIdleDisplaySleep=1
```

All 47 samples were open with `PreventUserIdleDisplaySleep=1`. No `caffeinate -d`
helper remained after the command.

## Post-fix: across the idle display-sleep deadline

`python3 bin/mahler desktop run -- python3 diag.py 240`, started 13:44:36 while the display was on and the
mini had been idle for 178 minutes (`displaysleep` is 180):

```
13:44:36.622998Z child-start owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=10680 UserIsActive=1 PreventUserIdleDisplaySleep=1
13:44:37.754710Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=10681 UserIsActive=1 PreventUserIdleDisplaySleep=1
...
13:46:29.901506Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=10794 UserIsActive=1 PreventUserIdleDisplaySleep=1
13:46:35.400944Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=10799 UserIsActive=1 PreventUserIdleDisplaySleep=1
13:46:40.830318Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=10805 UserIsActive=0 PreventUserIdleDisplaySleep=1
13:46:46.259427Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=10810 UserIsActive=0 PreventUserIdleDisplaySleep=1
...
13:48:34.478637Z during owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=10918 UserIsActive=0 PreventUserIdleDisplaySleep=1
13:48:36.778694Z child-end owns=True login=True IOConsoleLocked=False ScreenIsLocked=None screenLockOff=True idle_s=10921 UserIsActive=0 PreventUserIdleDisplaySleep=1
```

The idle deadline passed at about 13:46:36 and `UserIsActive` dropped to 0, but the
display stayed on: every sample was unlocked with the assertion held, and `pmset -g log`
recorded no display-off (its last display event was still 05:46:26 EST, on).

## Not observed live

A post-fix wake starting from an already sleeping display was not sampled: the display
was on during this work and putting it to sleep would have been a deliberate lock. The
readiness re-check after wake, a returning shield and a mid-command lock are covered by
mocked replays in `tests/test_desktop.py` (`MonitorTests`), which touch no display.
