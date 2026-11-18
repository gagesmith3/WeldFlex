# RPi kiosk deploy — install pipeline, session stacks, networking

Production target: Raspberry Pi OS **Lite**, full-screen touchscreen kiosk
(a 1280×800 panel at `KIOSK_SCALE` 1.6, so 800×500 CSS px — see the
`weldflex-app` skill's touch/CSS notes), no keyboard/mouse in
normal operation. Everything under `deploy/rpi/` implements this.

Lite is the intended base: it ships no compositor, no display manager, and no
desktop, so the installer builds the entire session stack itself rather than
fighting a preinstalled one. It still runs on the Desktop image, where the
display-manager teardown steps stop being no-ops.

## Two session stacks

As of the Lite rebuild there are two, selected by an installer flag:

| | cage (Wayland) — **default** | X11 — fallback |
|---|---|---|
| Install | `sudo bash deploy/rpi/install_rpi_kiosk.sh` | `… install_rpi_kiosk.sh --x11` |
| Session script | `kiosk-session-cage.sh` | `kiosk-session-x11.sh` |
| Packages | `cage seatd wlr-randr` | `xserver-xorg xinit matchbox-window-manager xinput x11-xserver-utils unclutter` |
| Launched by | `.bash_profile` → script directly | `.bash_profile` → `startx` → script |
| Supervises | compositor **and** browser | browser only |

**Why cage is the default.** Four steps in the X11 script are pure X11-isms that
cage removes outright rather than works around:

- `matchbox-window-manager` — cage owns fullscreen, so the "WM must start before
  Chromium or fullscreen positioning is wrong" ordering trap disappears.
- `xinput float <touch-id>` — this existed **only** because X11 funnels touch
  through the master pointer, so touching the screen dragged a cursor. Wayland
  carries touch and pointer as separate protocols; the bug class is gone, not
  patched. (`unclutter` and `xsetroot` were never sufficient for this.)
- `unclutter` — no pointer device means no cursor to hide.
- `xset s off` / `-dpms` — no X server to blank.

**Why X11 is kept.** It is the configuration proven working on this exact
hardware, ft5x06 touchscreen included. cage's behavior with that panel is the
main thing to validate on the target; falling back is one installer re-run.

**Unverified on hardware** (check before trusting): cage's cursor and
idle/blanking defaults, and whether Chromium needs more than
`--ozone-platform=wayland` on the installed Chromium version. Only bare
`cage -- CMD` is relied on in the script — cage's option set is small and
version-dependent, so confirm anything else against `cage --help` on the target.

## Install pipeline (`install_rpi_kiosk.sh`)

Every step is idempotent — re-run the installer to iterate rather than
hand-editing installed copies.

1. **Display server.** Only the `--x11` path calls
   `raspi-config nonint do_wayland W1`, and tolerates its absence: on Lite there
   is no desktop session to switch away from, so the toggle may not exist. The
   cage path skips it entirely.
2. **Packages**: `chromium curl git nginx python3 python3-pip python3-venv` plus
   the stack-specific set above. The Bookworm-and-later binary is `chromium`,
   **not** `chromium-browser` — the old Raspbian name fails with "not found".
   - **2b (cage only)**: `dpkg-divert`s Adwaita's `default` cursor out of the
     way — the only thing that removes cage's stuck centre cursor (see the
     installer comments for what didn't work).
   - **2c (cage only)**: udev rule `99-weldflex-touch-rotate.rules` sets a
     libinput calibration matrix on the Goodix touchscreen, because wlroots 0.18
     does not rotate touch with the output. The matrix pairs with the session
     script's `KIOSK_ROTATE`; change both together.
3. **Python venv** at `$PROJECT_DIR/venv`, `pip install -r requirements.txt`
   (Flask + python-dotenv + waitress — the FAIRINO SDK is stdlib-only and is
   added to `sys.path` at import time, never pip-installed).
4. **`.env` check**: warns only; it does not copy `.env.rpi.example` for you.
   - **4b. Robot web app proxy**: installs `nginx-robot-web.conf` as an nginx
     site with `ROBOT_IP` taken from `.env`'s `WELDFLEX_ROBOT_IP` (default
     `192.168.58.2`), removes Debian's default site, and reloads nginx.
     Loopback only: `:8081` proxies the controller's web app for Admin → Robot
     Web App, and `:9999` proxies its websocket. The conf's comments explain
     the header, cookie and websocket rewrites. To use the controller's web app
     from a laptop with a real keyboard, tunnel both ports over SSH rather than
     opening them to the Wi-Fi: `ssh -i ~/.ssh/id_ed25519_weldflex -N -L
     8081:127.0.0.1:8081 -L 9999:127.0.0.1:9999 weldflex@<pi>`, then browse
     `http://localhost:8081`. The laptop's local port must be 9999 because the
     app hard-codes its websocket port, and the injected bridge stays idle
     because the page isn't framed. Gage renamed a controller point this way
     on 2026-09-25.
   - **4c. Wi-Fi polkit rule**: installs `10-weldflex-wifi.rules` to
     `/etc/polkit-1/rules.d/` with `KIOSK_USER` substituted. It grants the kiosk
     user five NetworkManager actions (network-control, settings.modify.system,
     wifi.scan, enable-disable-wifi, wifi.share.protected) so Settings → Wi-Fi
     and Settings → Hotspot work without root. Without `wifi.share.protected`,
     the hotspot fails with "Not authorized to share connections via wifi"
     (found 2026-09-25).
     **The `10` prefix matters.** Debian's `49-polkit-pkla-compat.rules` runs the
     vendor `.pkla`, which answers "no" to `settings.modify.system` for sudo/netdev
     users outside an active session, and the first rule with an answer wins. A
     `50-` rule never ran for that action. Check it with
     `sudo systemd-run --uid=<kiosk user> --wait --pipe nmcli general permissions`.
     A normal SSH shell is an active session, so it shows "yes" regardless.
   - **4d. Wi-Fi no-forward dispatcher**: installs `90-weldflex-wifi-noforward`
     to `/etc/NetworkManager/dispatcher.d/` (root, 755) and sets
     `net.ipv4.conf.wlan*.forwarding=0` right away. The hotspot's "shared" mode
     turns IP forwarding on, which would let a hotspot device route through the
     panel to the robot. The script writes 0 again on every Wi-Fi `up`.
5. **Session scripts**: `chmod +x` on both, and `usermod -aG video,input,render`
   for the kiosk user. logind normally grants wlroots its DRM/input access via
   the seat; the group membership is belt-and-braces and harmless on X11.
6. **systemd unit**: `sed`-substitutes `/home/pi/WeldFlex` → `$PROJECT_DIR` and
   `User=pi` → the install user into `weldflex-backend.service`, installs to
   `/etc/systemd/system/`, enables it.
7. **Autologin**: disables `lightdm`/`gdm3` (no-ops on Lite), writes a
   `getty@tty1.service.d/autologin.conf` override, and writes the kiosk user's
   `.bash_profile` to exec the stack's session script when `XDG_VTNR == 1` and
   no display is up yet.

**Why getty+startx instead of LightDM.** A LightDM custom-session autologin was
tried first and abandoned: PAM group checks, the Wayland greeter appearing
despite X11 being forced, and session-type auto-detection — all failure modes
with no clean fix. Don't reintroduce a display manager without solving all three.

**Why not a systemd user unit for the session.** It would supervise better and
allow `systemctl --user restart` instead of a reboot, but `systemd --user` units
run in `user@.service`, *outside* the login session scope — so seat0 access for
DRM/input is not guaranteed. getty autologin gives a real logind session on
seat0, which is what the compositor needs. The supervising loop therefore lives
inside the session script instead. Revisit only with hardware proof.

## Session script runtime sequence (cage)

1. Redirect stdout/stderr through `logger -t weldflex-kiosk` so the session lands
   in journald. Only stdout/stderr are touched — cage keeps the VT and opens its
   own devices. The pre-Lite session logged nowhere at all.
2. Poll `curl -sf http://localhost:5000/` until the backend answers. systemd
   starts the backend and the session independently with no ordering; an `After=`
   would not help, since it orders start, not socket readiness.
3. `while true; do cage -- bash "$0" --in-cage; sleep 2; done`. cage exits when
   its child exits, so this one loop covers both a Chromium crash and a
   compositor crash. The X11 script only ever supervised Chromium.
4. The `--in-cage` second stage runs inside the compositor: `wlr-randr` rotates
   (`KIOSK_ROTATE`, default 90) and scales (`KIOSK_SCALE`, default 1.6) the
   `KIOSK_OUTPUT` (default `DSI-2`), then `exec`s Chromium. Chromium's
   `--force-device-scale-factor` is not used because under Wayland it rendered
   into a corner of the panel.

Chromium flags and why: `--ozone-platform=wayland` (cage path only),
`--no-sandbox` (carried over from the X11 stack; worth testing removal, since a
normal user session should have working namespace sandboxing),
`--disable-dev-shm-usage` (RPi `/dev/shm` defaults to 64MB — Chromium crashes
without it), `--user-data-dir=/tmp/weldflex-kiosk` (isolated profile, cleared on
reboot since `/tmp` is normally tmpfs).

## Watching it

```bash
journalctl -u weldflex-backend -f    # Flask + SDK
journalctl -t weldflex-kiosk -f      # compositor + Chromium
```

## Line endings — `.gitattributes`

The repo is authored on Windows with `core.autocrlf=true`. Without the
root `.gitattributes` pinning `*.sh`, `*.service`, `deploy/**` and `*.lua` to
`eol=lf`, a Windows checkout rewrites these with CRLF and they fail on the Pi
with `bad interpreter: /bin/bash^M`. This bites on any transfer route other than
a fresh `git clone` on the Pi — scp, rsync, a mounted share, a USB copy. Don't
remove those rules.

## `weldflex-backend.service`

Runs `venv/bin/python app.py`, which serves under **waitress**, not the Werkzeug
dev server (bounded thread pool + client timeouts; the dev server grows threads
without limit when the robot is unreachable and pages keep polling). Set
`WELDFLEX_DEV_SERVER=1` to force the dev server.

`Wants=`/`After=network-online.target` — plain `network.target` does not wait for
an address, so the first connect attempt on a cold boot always failed.
`Restart=always`/`RestartSec=3`, `TimeoutStopSec=10`, `KillMode=mixed`, and
`PYTHONUNBUFFERED=1` so the SDK's prints reach journald live.

The old `ExecStartPre` `sed` that re-patched the SDK connect gate on every boot
has been **removed** — that fix lives in the vendored source now (see the
top-level SKILL.md's "CNDE connect-gate"). `deploy/rpi/weldflex-kiosk.desktop`
has also been deleted; it was never referenced by the installer or the autologin
flow.

## Networking — robot subnet

The controller has one address per network card, and which one the HMI reaches
depends on where the cable is plugged in (FAIRINO user manual, pp. 182, 1449):

| Where the cable goes | Card | Factory IP |
|---|---|---|
| Button box / e-stop pendant port | network card 1 | `192.168.58.2` |
| User port on the control box itself | network card 0 | `192.168.57.2` |

The control box also has an internal port for the arm's own link; the manual
says not to plug anything into it. The repo's defaults (`.env*.example`, the
installer, `app.py`) assume the pendant port. **The production cell uses the
box's user port** (moved 2026-09-24): HMI `eth0` at `192.168.57.100/24` and
`WELDFLEX_ROBOT_IP=192.168.57.2`. XML-RPC `20003` and the 8083 feed both work on
that port. The controller's own web app (port 80) listens on only one card,
picked under WebApp System Settings → General Settings → Network Settings. Until
it is moved to card 0, Admin → Robot Web App returns 502 over the user port.

`eth0` needs a static IP on the controller's subnet (swap `57` for `58` if the
cable is on the pendant port):

```bash
sudo nmcli con add type ethernet ifname eth0 con-name robot-net \
    ipv4.method manual ipv4.addresses 192.168.57.100/24 \
    ipv4.never-default yes ipv6.method disabled
sudo nmcli con up robot-net
```

On the production unit the profile is named `robot-eth0`, not `robot-net`. To
change the subnet, run `nmcli con mod robot-eth0 ipv4.addresses …`, then `con up`.
Also update `.env` and regenerate the nginx site (step 4b), because the proxy
saves the robot IP when it is installed.

`ipv4.never-default yes` keeps the robot link from ever owning the default
route, so internet (updates, apt) stays on Wi-Fi. The first ED-HMI3020
bring-up (2026-09-22) lost internet after WeldFlex was set up on it; a
route-stealing static eth0 is the suspected cause (not confirmed — the unit was
reflashed instead of diagnosed).

Verify with `ip a` — `eth0` must show `state UP`, not `NO-CARRIER` (ethernet must
be physically plugged in before the connection comes up).

## Wi-Fi from the kiosk (Settings → Wi-Fi)

`backend/wifi.py` changes Wi-Fi without touching the robot link:

- Every nmcli call names `wlan0` (`WELDFLEX_WIFI_IFACE` overrides it). Deletes only
  ever hit `802-11-wireless` profiles, checked again just before the delete.
- Before connecting, it records the interface that routes to the robot and that
  interface's subnet. A new network is rolled back if its subnet overlaps the robot's
  (for example, a shop Wi-Fi on 192.168.57.0/24) or if the robot route moves.
  Rollback deletes the new profile and brings the previous Wi-Fi profile back up.
  A failed connect (such as a wrong password) rolls back the same way.
- A saved network reconnects without a password. To change its password,
  forget it first. This avoids NetworkManager's version-dependent handling of
  `device wifi connect` against an existing profile.
- WPA-Enterprise (802.1X) networks are listed but cannot be joined from the card.
  Set them up over SSH.
- polkit cannot restrict `settings.modify.system` to Wi-Fi profiles, so the
  eth0 guard lives in `wifi.py`, not in the rule.
- The password goes on nmcli's command line, so it is briefly visible in `ps` to
  local users. It is never logged.

**Hotspot (trade shows).** Settings → Hotspot → "Start hotspot…" makes the panel
an access point on `wlan0` (profile `weldflex-hotspot`, 2.4 GHz, WPA2-PSK/CCMP, PMF off,
`ipv4.method shared` at `10.42.0.1/24`, no IPv6). A laptop that joins it reaches
the app at `http://10.42.0.1:<PORT>` and SSH at `10.42.0.1`. It has no internet,
because eth0 is the robot and carries no default route.

- The radio is either a client or an access point, so **turning the hotspot on
  drops the shop Wi-Fi, and any SSH session over it.** Reconnect through the
  hotspot.
- While it is on, the profile autoconnects at priority 100, so it comes back
  after a power cycle. Stop turns autoconnect off. NetworkManager then rejoins a
  saved network if one is in range.
- The profile is not a "saved network": `_wifi_profiles()` leaves it out, so
  Forget and the connect rollback never delete it.
- The start is refused if the robot's subnet overlaps 10.42.0.0/24. It is rolled
  back, and the previous Wi-Fi restored, if the robot route moves.
- The card reads `/proc/sys/net/ipv4/conf/wlan0/forwarding`. It shows a red
  warning when that is not 0 (step 4d missing).
- The password is shown on the card in plain text, by design. Anyone who joins
  gets the full operator UI, including Run. Until a hotspot profile is saved, the
  start sheet offers `wifi.DEFAULT_HOTSPOT_PASSWORD` (`iloveiwt`). Once one is
  saved, it offers the saved password instead, even if that start failed.

**Not yet run on hardware.** Only the fake-nmcli tests in `tests/test_wifi.py`
have run. Verify the polkit rule and one real join and rollback on the Pi. For
the hotspot, also verify that a phone can join (brcmfmac AP mode), that the
password reads back on the card (`nmcli -s` needs the secrets permission), and
that a hotspot client cannot ping the robot.

## `.env` on the RPi

Copy `deploy/rpi/.env.rpi.example` → `.env` at the project root:

```bash
WELDFLEX_ROBOT_IP=192.168.58.2
WELDFLEX_CNDE_PORT=20004        # code default is 20005, which does not work here
WELDFLEX_CNDE_PERIOD_MS=20
WELDFLEX_STATUS_PORT=8083       # pushed status feed; period is set on the pendant
WELDFLEX_FEED_STALE_S=3.0
PORT=5000
WELDFLEX_KIOSK=1
```

**Set `WELDFLEX_CNDE_PORT` explicitly.** Leaving it unset is not neutral — it
falls back to `20005`, the port that times out on this firmware. This has
already bitten the live dev `.env`. It no longer kills force telemetry outright
(the port-8083 push is the primary force source and CNDE is only the fallback
beneath it), but it does remove the fallback and leave a receiver retrying a
port that will never answer — set it.

Deliberately omits `WELDFLEX_FAIRINO_PATH` so `_bootstrap_sdk()`'s
`sys.platform` auto-detect resolves to `fairino-python-sdk-main/linux/fairino`.
Also omits `WELDFLEX_PROGRAM_PATH`/`WELDFLEX_STUDS_DATA_PATH`/`WELDFLEX_FTP_USER`/
`WELDFLEX_FTP_PASS` — those fall back to `app.py`'s defaults (SKILL.md gotchas
#5–6).

## Boot splash (not implemented)

The owner asked for a custom boot image on 2026-10-05, and the options below
were researched that day, then **parked to revisit**. No code exists for any of
them. Everything measured here was read from the HMI on 2026-10-05; recheck the
kernel findings if EDATEC ships a new BSP.

**What the panel shows today**, timed from kernel start (`systemd-analyze`:
4.5 s kernel + 9.3 s userspace):

| Time | On the glass | Why |
|---|---|---|
| 0–6.2 s | Black | The panel's driver (`drm_rp1_dsi` + the `ili9881c` panel) is a module loaded from the root filesystem; the initramfs holds no display modules. Nothing can draw before this, whichever option is picked. |
| 6.2–14.6 s | Kernel and systemd text, then the getty autologin and Debian MOTD, **sideways** | `cmdline.txt` has `console=tty1` and none of `quiet`/`splash`/`logo.nologo`. The console draws in the panel's native 800×1280 portrait; only the Wayland session rotates to landscape. |
| 12.5 s | (still text) | The session script starts and polls the backend. |
| 14.6 s → ~16 s | Black, then the operator page | cage starts, then Chromium paints. |

**Constraints on every option.**

- The kernel is EDATEC's held 6.6.31 (`hmi-ssh` pitfall 10). It has **no
  `fullscreen_logo` support**: the string is absent from the decompressed
  `kernel_2712.img`. The stock 6.12.109 kernel installed beside it has it, but
  the panel needs EDATEC's.
- Rotation exists only in the Wayland session (`wlr-randr --transform 90`, plus
  the touch udev matrix). Anything drawn before cage is native portrait, so a
  splash image must be **pre-rotated**. Don't set a panel orientation on the
  kernel command line (`video=DSI-2:panel_orientation=…`) to avoid that: it may
  also change what wlroots does, double-rotating the kiosk and breaking the
  touch matrix.
- `auto_initramfs=1` and `update_initramfs=yes`, so installing Plymouth rebuilds
  `/boot/firmware/initramfs_2712` for the held kernel (the `z50-raspi-firmware`
  hook copies it there).
- It boots from the SD card (`mmcblk0`). A boot that fails hard means pulling
  the card.

| Option | What shows | Cost and risk |
|---|---|---|
| **A. Quiet boot** | Black from power-on until the app | `cmdline.txt`: `console=tty1` → `console=tty3`, add `quiet loglevel=3 logo.nologo vt.global_cursor_default=0 systemd.show_status=false`. `touch ~/.hushlogin`, and `--noissue` on the agetty autologin override. Low risk; `cmdline.txt` must stay one line. |
| **B. Plymouth splash (recommended)** | Black, then the WeldFlex logo from ~6.2 s, held until cage takes over | A, plus `plymouth` + `plymouth-themes` (Bookworm candidate 22.02.122-3+rpt1), a small WeldFlex theme with a pre-rotated 800×1280 image, and `splash` on the command line. Medium risk: the initramfs is rebuilt on the held kernel. |
| **C. Hand-rolled framebuffer image** | Same as B | A, plus a script that writes a raw pre-rotated image to `/dev/fb0`. No packages and no initramfs rebuild, but fragile: anything printed to tty1 draws over it, and making it robust means putting the VT into graphics mode, which is re-implementing Plymouth. |
| **D. Raspberry Pi's `rpi-splash-screen-support`** | n/a | Needs `fullscreen_logo`, which 6.6.31 lacks. Even on a newer kernel it could only appear at ~6.2 s, because the panel binds late, so it would add nothing over B. Revisit only if EDATEC ships a 6.12 BSP. |
| **E. Custom logo compiled into the kernel** | n/a | Means rebuilding EDATEC's kernel. Rejected. |

**Notes for B, when it is picked up** (a plan, none of it tried on the HMI):

- **Hold the splash until cage.** Plymouth normally quits before getty
  (`getty@.service` is ordered after `plymouth-quit-wait.service`), which would
  leave ~6 s of black or text before cage. Override `plymouth-quit.service` to
  run `plymouth quit --retain-splash`: the last frame stays and the VT stays in
  graphics mode until cage takes the display. Expect about a second of black
  while Chromium paints its first frame.
- **The panel arrives late.** Plymouth waits only a limited time for a display
  (`DeviceTimeout` in plymouthd's config) before falling back to text. Check it
  against the ~6.2 s the panel takes. Adding the display modules to the
  initramfs would bring the splash earlier, but it touches more of the boot path
  than it is worth.
- **Rotation direction needs one look** at the panel, since the session uses
  transform 90.
- **Side effects:** it also shows on shutdown and reboot, and it hides boot
  errors from the panel. They are still in the journal over SSH, and the kiosk
  has no keyboard to toggle Plymouth's detail view.
- **Make it an installer step** in `install_rpi_kiosk.sh`, not hand edits, so a
  rebuilt HMI gets it.
- **First boot as a one-time trial.** Back up `initramfs_2712` and
  `cmdline.txt`, set `update_initramfs=no` before installing so the package
  can't overwrite the working initramfs, and build the new one to a separate
  file. Boot it once with `sudo reboot '0 tryboot'`, with a `tryboot.txt` that
  names that initramfs and a separate command-line file (`cmdline=`). A failed
  trial returns to `config.txt` on the next power cycle. Promote the files only
  after it works, with someone at the panel.

**Open decisions for the owner:** B, or A first as a quick win; the splash look
(logo on black or on the header blue, and whether it says "Starting…"); and
when someone can be at the panel for the trial reboot.

Sources: [Raspberry Pi docs, boot behaviour](https://github.com/raspberrypi/documentation/blob/master/documentation/asciidoc/computers/configuration/boot-behaviour.adoc),
[`rpi-splash-screen-support` docs PR](https://github.com/raspberrypi/documentation/pull/4215/files),
[Volumio on Plymouth and portrait panels](https://community.volumio.com/t/portrait-display-rotation-issues-why-its-broken-kernel-plymouth/74249),
[Toradex on holding Plymouth until an app starts](https://community.toradex.com/t/overlap-docker-and-plymouth-services-boot/21869).

## Cross-reference

Top-level SKILL.md's "CNDE connect-gate" section and gotcha table.
`../../sdk-alignment-findings.md` for the dated discovery record.
