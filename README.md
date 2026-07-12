# FLX1s: fixing mobile data and signal reporting on T-Mobile

Background and findings from debugging why the FuriPhone FLX1s had degraded/dead
mobile data on T-Mobile (US Mobile), while an Android phone on the same account
worked fine — plus a related signal-strength reporting bug on 5G NR found
while poking around the same modem stack.

## Summary

- Mobile data being "slow" on 4G and totally dead on 5G both traced back to the
  same root cause: `ofono2mm` (the ModemManager-over-oFono shim FuriOS uses)
  never correctly reported IPv4/IPv6 bearer config to ModemManager/NetworkManager.
- On this carrier, 5G NR is a genuinely **IPv6-only PDN** (no native IPv4 at
  all). The phone still needs the *IPv6* side of the connection to be reported
  correctly, which `ofono2mm` also got wrong.
- `ofono2mm` patch (below) fixes all of that. After the patch, native IPv6
  works correctly over both 4G and 5G, exactly like it does on Android.
- Real usable IPv4 on the 5G NR PDN requires 464XLAT/NAT64 (CLAT). This
  carrier does not appear to hand out a working, authorized NAT64 path to
  this device (see "What CLAT could not fix" below) — so `clatd` is set up
  and ready, but currently has nothing functional to talk to on 5G. It's
  included here in case that changes, and because it's needed on any
  IPv6-only PDN in general.
- Separately: signal quality on 5G NR was permanently stuck at 1%, even with
  good real signal. That one's a plain variable-name typo in
  `ofono-binder-plugin` (the RIL/binder glue, a different, lower-level
  component than `ofono2mm`) — also patched, see below.

## The `ofono2mm` bug

File: `ofono2mm/mm_bearer.py`, method `ofono_context_changed`.

Three separate bugs, all in how oFono's `ConnectionContext` property changes
(`Settings` / `IPv6.Settings`) get translated into ModemManager's
`Bearer.Ip4Config` / `Ip6Config`:

1. **Missing prefix mapping.** oFono reports an IPv4 `Netmask` (e.g.
   `255.255.255.0`) and an IPv6 `PrefixLength` (e.g. `64`), but the old code
   never read either field into MM's `prefix` property. MM always saw
   `prefix: 0`. NetworkManager then falls back to a legacy *classful* guess
   for IPv4 (e.g. `/8` for a `48.x.x.x` address) instead of the real `/24` —
   which sometimes "works" by accident and sometimes doesn't, depending on
   the specific address. For IPv6, there's no such fallback, so the whole
   `Ip6Config` block was silently treated as unusable.

2. **Missing IPv6 method inference.** oFono never sends a `Method` field in
   `IPv6.Settings` (only `Settings`/IPv4 gets one), so `Ip6Config.method`
   stayed at `unknown` even when a real address was present. NetworkManager
   won't configure an interface from a bearer reporting an unknown IP method.

3. **Stale config never cleared.** The old code only ever *added* keys into
   `Ip4Config`/`Ip6Config` — it never removed one that disappeared from a
   later oFono update. If oFono reports an address once (even transiently,
   e.g. during an initial dual-stack request that the network only partially
   honors) and later updates to report no address at all (the network
   settling on an IPv6-only PDN), the old code kept serving the first, stale
   address forever. This is almost certainly the origin of the "gateway ==
   address == stale IP, prefix 0" symptom that made this look unfixable
   the first time it was investigated.

The patch fixes all three: it maps `Netmask`/`PrefixLength` into `prefix`
correctly, defaults IPv6 to `static` when a real address is present without
an explicit method, and rebuilds `Ip4Config`/`Ip6Config` from scratch on every
`Settings`/`IPv6.Settings` update instead of merging into old state.

### Applying the patch

The patch is against the exact FuriLabs `ofono2mm` source
(`FuriLabs/ofono2mm` @ `3b02630`, matching package version
`1.8.0+git20260520152015.3b02630.forky.production`). If the installed
version differs, check it still applies cleanly (`patch -p1 --dry-run`)
before using it — the surrounding code may have moved.

```sh
# On the device:
sudo cp /usr/lib/ofono2mm/ofono2mm/mm_bearer.py /usr/lib/ofono2mm/ofono2mm/mm_bearer.py.orig-bak

cd /tmp
git clone --depth 1 https://github.com/FuriLabs/ofono2mm.git   # or just fetch mm_bearer.py directly
cd ofono2mm
patch -p1 < /path/to/patches/0001-ofono2mm-fix-ipv4-ipv6-bearer-config.patch

sudo cp ofono2mm/mm_bearer.py /usr/lib/ofono2mm/ofono2mm/mm_bearer.py
sudo systemctl restart ModemManager
```

Or, simpler — since this is a single pure-Python file, just edit the
installed copy directly (back it up first) using the diff as a guide, then
`systemctl restart ModemManager`.

### Verifying it worked

```sh
mmcli -m 0        # find the modem index, usually 0
mmcli -b 0        # after a fresh data connection, should show correct prefix
                   # (e.g. /24 for IPv4, /64 for IPv6) instead of /0, and a
                   # populated "IPv6 configuration" section
```

If NetworkManager doesn't pick up a fresh bearer after a RAT change (LTE <->
NR) or after re-toggling 5G bands, force it:

```sh
sudo nmcli device disconnect <cellular-device>   # e.g. /ril_0
sudo nmcli connection up <connection-name>        # e.g. "US Mobile"
```

If that hangs/times out, `sudo systemctl restart NetworkManager` and retry —
NetworkManager occasionally gets stuck in `connecting (prepare)` after a RAT
change and needs a kick. This is a separate NetworkManager-side issue, not
something the `ofono2mm` patch addresses.

## Two `ofono2mm` bugs found while trying to use the carrier's single-APN model

Background: this carrier (US Mobile, an MVNO riding T-Mobile's network) provisions
phones with one APN, `wholesale`, that's meant to carry default internet + SUPL +
MMS all together (confirmed by carrier support, and this is exactly how a stock
Android phone on the same line is configured). `wholesale` is an MVNO-specific
gateway APN, not a T-Mobile-postpaid one — it only applies if you're on US Mobile
or a similar T-Mobile MVNO that provisions this way; direct T-Mobile customers
and other MVNOs will have a different single-APN name (or none at all). The FLX1s already uses
`wholesale` successfully as its **MMS** APN (a separate oFono context, see
`context2` in typical output), but switching **data** to `wholesale` reliably
failed. Investigating that turned up two real bugs in `ofono2mm`, fixed
below — but switching data to `wholesale` still doesn't fully work after
both fixes (see "What's still unresolved" below), so this is a partial
result, not a complete fix. Data currently stays on the carrier's native
`fast.t-mobile.com` APN, which works fine.

### Bug 1: `Disconnect()` crashes on a dict mutated during iteration

File: `ofono2mm/mm_modem_simple.py`, method `Disconnect`.

```python
if path == '/':
    for b in self.mm_modem.bearers:
        try:
            await self.mm_modem.bearers[b].doDisconnect()
        ...
```

`doDisconnect()` awaits, and while it's suspended another coroutine (e.g. a
fresh `Connect()` call from an APN switch, which creates a new bearer) can
add or remove an entry in `self.mm_modem.bearers` — a plain `dict` being
iterated directly. Python raises `RuntimeError: dictionary changed size
during iteration`, which aborts the whole `Disconnect()` call partway
through. The old bearer for the previous APN is left registered and
half-torn-down, and NetworkManager sees this as data connectivity flapping.

Confirmed via `ModemManager.service` logs during a live APN switch:
```
Service interface raised an exception
Traceback (most recent call last):
  File ".../mm_modem_simple.py", line 189, in Disconnect
    for b in self.mm_modem.bearers:
RuntimeError: dictionary changed size during iteration
```

Fixed by iterating a `list(...)` snapshot of the keys and re-checking each
bearer still exists (via `.get()`) before awaiting its disconnect, since a
previous iteration's await can remove a later key out from under us too.

Patch: [`patches/0003-ofono2mm-fix-disconnect-dict-mutation-crash.patch`](patches/0003-ofono2mm-fix-disconnect-dict-mutation-crash.patch)
(applies cleanly on its own, no dependency on patch 0001).

### Bug 2: a bearer's own reconnect logic fights its own connection attempt

File: `ofono2mm/mm_bearer.py`, methods `doConnect` and `ofono_context_changed`.

`doConnect()` re-activates a context by bouncing its `Active` property
(`False`, then set `Protocol`, then `True`). Separately,
`ofono_context_changed()` watches for the context's `Active` property
dropping to `False` *unexpectedly* (i.e. not as part of a deliberate
`doDisconnect()`, which sets `self.disconnecting = True` first) and, if so,
kicks off a competing reconnect via
`network_manager_set_apn(force=True)`.

`doConnect()` never set `self.disconnecting = True` around its own
`Active=False` step — so its own, entirely intentional bounce looked
identical to an unexpected drop, and every `doConnect()` call raced against
a `reconnect_task` it had unknowingly spawned against itself. Confirmed via
`ofono` binder-debug logs (`ofonod -d '*'`): a context would activate
successfully at the RIL level (`setupDataCall` returning a valid IP), then
immediately get torn back down by ofono2mm itself
(`deactivateDataCall`) — a self-inflicted activate/deactivate loop that
repeated forever, which is what made switching the data APN to `wholesale`
consistently fail with NetworkManager errors like *"base network connection
was interrupted"*.

Fixed by setting `self.disconnecting = True` before the bounce (mirroring
what `doDisconnect()` already does) and clearing it in a `finally` as a
safety net — `ofono_context_changed()` already auto-clears the flag once it
observes `Active` return to `True`, so this is enough to make `doConnect()`'s
own bounce transparent to the unexpected-drop check.

Patch: [`patches/0004-ofono2mm-fix-reconnect-storm-on-context-active-bounce.patch`](patches/0004-ofono2mm-fix-reconnect-storm-on-context-active-bounce.patch)
(depends on patch 0001 — apply 0001 first, then 0004, since 0004's context
lines assume 0001's `Ip4Config`/`Ip6Config` rewrite is already in place).

### Applying patches 0003 and 0004

Same procedure as patch 0001 above — `ofono2mm/mm_modem_simple.py` and
`ofono2mm/mm_bearer.py` are both pure Python, so the simplest approach is to
back up the installed copies and edit them directly using the diffs as a
guide, or clone upstream, apply in order (`0001`, then `0003` and `0004`,
order between 0003/0004 doesn't matter since they touch different files),
copy both files over, and `sudo systemctl restart ModemManager`.

### What's still unresolved

With both patches applied, the activate/deactivate **loop** is gone — a
`wholesale` data activation attempt now fails once instead of oscillating
forever. But it still fails: NetworkManager reports *"base network
connection was interrupted"* on a fresh, clean attempt (tested repeatedly
after a full reboot, with both fixes confirmed present and no other
activation in flight). So there's at least one more cause blocking
`wholesale` as the data APN beyond these two bugs. Separately — and this may
or may not be related — NetworkManager itself was observed getting stuck in
`connecting (prepare)` indefinitely on several occasions during this
investigation, confirmed via `ofono2mm -v` logs showing NetworkManager never
even calling `Connect()` on the ModemManager Simple interface (only
repeated `Disconnect()` calls); recovered with `nmcli device disconnect
/ril_0` or a full reboot. Left as an open investigation; data on
`fast.t-mobile.com` and MMS on `wholesale` both work fine in the meantime.

## The `ofono-binder-plugin` signal-strength bug (5G NR stuck at 1%)

File: `src/binder_netreg.c`, functions `binder_netreg_get_signal_strength_dbm`
and `binder_netreg_get_signal_strength_dbm_aidl` (the HIDL and AIDL variants
of the same logic — both have the identical bug).

Both functions compute `rssi`/`rscp`/`rsrp` from whichever radio-technology
signal struct is populated (GSM/LTE/WCDMA/TD-SCDMA/NR), then pick whichever
one is actually valid and convert it to dBm:

```c
if (rssi >= RSCP_MIN) {
    return binder_netreg_dbm_from_rssi(rssi);
} else if (rscp >= RSCP_MIN) {
    return binder_netreg_dbm_from_rscp(rssi);   // bug: passes rssi, not rscp
} else if (rsrp >= RSRP_MIN) {
    return binder_netreg_dbm_from_rsrp(rssi);   // bug: passes rssi, not rsrp
} else {
    return -140;
}
```

The last two branches pass the wrong local variable — `rssi` instead of
`rscp`/`rsrp`. This is invisible on LTE/GSM/WCDMA, since those set `rssi`
directly and the first branch fires before the buggy ones are ever reached.
On 5G NR, only `nr->ssRsrp` gets populated (there's no NR-specific `rssi`),
so the code falls into the third branch — and then calls
`binder_netreg_dbm_from_rsrp(rssi)` with `rssi` still unset (`-1`), which
fails that function's own range check and returns the "no signal" sentinel
(`-140` dBm) every single time, regardless of actual signal quality. That
gets floored to 1% by the dBm-to-percentage conversion. Fixed by passing
`rscp`/`rsrp` instead of `rssi` in those two branches (both HIDL and AIDL
copies) — a 4-line diff.

### Applying the patch

Against the same commit as the (reverted) diagnostic PCO patch mentioned
below: `FuriLabs/ofono-binder-plugin` @ `122c4370` (branch `forky`), matching
installed package `ofono-binder-plugin` `1.1.22-6+git20260213021407.122c437.forky.production`.
This one loads into `oFono` core itself (not just `ModemManager`), so a bad
build risks calls/SMS/data all together, not just data — back up the
installed `.so` first and be ready to roll back.

```sh
sudo apt-get install build-essential pkg-config git \
  libgbinder-dev libgbinder-radio-dev libglibutil-dev libmce-glib-dev \
  libupower-glib-dev libglib2.0-dev ofono-dev libdbus-1-dev \
  libofonobinderpluginext-dev

git clone --branch forky https://github.com/FuriLabs/ofono-binder-plugin.git
cd ofono-binder-plugin
patch -p1 < /path/to/patches/0002-ofono-binder-plugin-fix-nr-signal-strength.patch
make -j$(nproc)

sudo cp /usr/lib/aarch64-linux-gnu/ofono/plugins/binderplugin.so \
        /usr/lib/aarch64-linux-gnu/ofono/plugins/binderplugin.so.orig-bak
sudo cp build/release/binderplugin.so \
        /usr/lib/aarch64-linux-gnu/ofono/plugins/binderplugin.so
sudo systemctl restart ofono.service
```

All the native `-dev` packages needed to build this are in FuriOS's own repo
at versions matching the installed runtime libs exactly, so a native
on-device build (as above) is simpler and safer than cross-compiling —
no ABI-matching guesswork.

### Verifying it worked

```sh
mmcli -m 0 | grep -i 'signal quality'   # should show a real, fluctuating value
                                          # (not stuck at 1%, and not a
                                          # suspicious constant 100% either)
```

Check on both LTE and 5G NR — LTE should be unaffected (it already worked
before the patch), and NR should now report real values instead of a
permanent 1%.

## The oFono core bug: MMS context never gets an IPv6 address on an IPv6-only PDN

File: `src/gprs.c` (oFono core, package `ofono`, **not** `ofono-binder-plugin`
or `ofono2mm`), function `pri_update_mms_context_settings()`.

This is the real root cause behind the long-known "MMS works on LTE, blocked
on 5G" behavior (tracked separately in the `mmsd`/`Chatty` setup notes) —
one level deeper than previously understood. MMS-type contexts are
invisible to NetworkManager/ModemManager (`ofono2mm`
only ever builds an MM Bearer for `internet`-type contexts —
`set_props()` in `mm_bearer.py` filters on `Type == "internet"`), so nothing
in the usual connection-manager path ever configures the MMS interface.
oFono core carries its own tiny special-case address-application code just
for this, using raw `ioctl(SIOCSIFADDR)` calls — but it only ever wires up
IPv4:

```c
if (ctx->type == OFONO_GPRS_CONTEXT_TYPE_MMS)
    pri_set_ipv4_addr(gc->interface, settings->ipv4->ip);
```

There's no IPv6 equivalent anywhere in the function. On LTE, this carrier's
`wholesale` MMS APN hands out a real IPv4 address, so this path works and
MMS succeeds. On 5G NR, the same APN hands out an **IPv6-only** PDN —
`settings->ipv4->ip` is `NULL`, the IPv4 call is a no-op, and the interface
is left with nothing but its kernel-autoconfigured link-local IPv6 address.
`mmsd`'s own `routectld` only ever *reads* whatever address is already on
the interface to set up destination routes for the MMSC — it never assigns
one itself, so nothing else in the stack was ever going to save this.

Confirmed via `ofono -d '*'` debug logging that the network **does** grant
a real global IPv6 address (visible in `binder_data_call_new_1_4()`'s raw
RIL response and in oFono's own `IPv6.Settings` D-Bus property) — it just
never reaches the kernel interface. Reproduced repeatedly by toggling
`context2`'s `Active` property directly over D-Bus: `ip addr show` on the
MMS interface (name isn't fixed — rotates between activations, e.g.
`ccmni1`/`ccmni3`) always came back with only a link-local address, never
the global one oFono reported.

Fix: add a `pri_set_ipv6_addr()` mirroring the existing IPv4 function (using
an IPv6 `ifreq`/`SIOCSIFADDR` call on an `AF_INET6` socket, which *adds* an
address rather than replacing the interface's existing one, so the
kernel's link-local address is left alone), and call it from
`pri_update_mms_context_settings()` whenever `settings->ipv6->ip` is set.
Also guards the pre-existing (latent, previously unreachable) NULL-deref of
`settings->ipv4` when a context is configured `Protocol=ip6`-only, since
that combination is now a real code path.

### Applying the patch

Source is `FuriLabs/ofono` (branch `forky`) — **not** the generic upstream
`ofono.git` submodule referenced in `.gitmodules`; the Debian packaging
(`debian/rules`, `--sourcedirectory=ofono`) builds from the `ofono/`
subdirectory checked directly into the repo, which carries FuriOS's own
integration on top of upstream. Matching installed package:
`ofono` `1.29+git8-11+git20260315165210.1e25a69.forky.production` — tag
`furios/forky/1.29+git8-11` in that repo, commit `1e25a69`.

This is oFono **core**, the daemon that owns calls/SMS/data all at once —
a bad build risks all telephony, not just MMS. Back up `/usr/sbin/ofonod`
first and be ready to roll back both `ofono.service` and
`ModemManager.service` (the latter runs as `ofono2mm`, and won't come back
on its own if you only restart `ofono.service`).

```sh
sudo apt-get install autoconf automake libtool build-essential pkg-config git \
  libell-dev libglib2.0-dev libdbus-1-dev libudev-dev libbluetooth-dev \
  libdbus-glib-1-dev libglibutil-dev libwspcodec-dev mobile-broadband-provider-info

git clone --branch forky https://github.com/FuriLabs/ofono.git
cd ofono/ofono   # note: the buildable tree is the nested "ofono" subdir
patch -p1 < /path/to/patches/0005-ofono-fix-mms-context-ipv6-only-address.patch

./bootstrap
./configure --prefix=/usr --sysconfdir=/etc --localstatedir=/var \
  --libdir=/usr/lib/aarch64-linux-gnu \
  --disable-static --enable-sailfish-bt --enable-sailfish-provision \
  --enable-sailfish-pushforwarder --disable-add-remove-context \
  --disable-isimodem --disable-qmimodem --disable-upower
make -j$(nproc)
```

The `--prefix`/`--libdir` flags matter more than usual here: get them wrong
(e.g. omit `--prefix=/usr`) and `ofonod` silently looks for its plugins
under `/usr/local/lib/...` instead of the real
`/usr/lib/aarch64-linux-gnu/ofono/plugins`, starts, but never loads the RIL
binder plugin — no crash, no error, just a modem that never registers to
any network. Verify with `strings src/ofonod | grep '^/usr'` before
deploying; it should show only `/usr/lib/aarch64-linux-gnu/ofono/plugins`,
never anything under `/usr/local`.

```sh
sudo systemctl stop ModemManager.service
sudo systemctl stop ofono.service
sudo cp /usr/sbin/ofonod /usr/sbin/ofonod.orig-bak.$(date +%Y%m%d-%H%M%S)
sudo cp src/ofonod /usr/sbin/ofonod
sudo systemctl start ofono.service
sudo systemctl start ModemManager.service
```

### Verifying it worked

```sh
# Should show "registered" and confirm which RAT (nr/lte):
dbus-send --system --print-reply --dest=org.ofono /ril_0 \
  org.ofono.NetworkRegistration.GetProperties

# Find the MMS context's current interface name (rotates between activations):
dbus-send --system --print-reply --dest=org.ofono /ril_0/context2 \
  org.ofono.ConnectionContext.GetProperties | grep -A1 Interface

# Should now show a "scope global" inet6 address, not just link-local:
ip addr show <that interface>
```

Verified 2026-07-12 on 5G NR: toggling `context2`'s `Active` property
(deactivate, wait, reactivate) reliably produced a real `scope global`
IPv6 address on the MMS interface across multiple repeated toggles, where
before the patch it only ever had the link-local one. Confirmed no
regression to the primary `internet` context (still gets its address
normally) or to any other oFono D-Bus interface (SIM/voice/SMS/etc. all
present and unaffected). Not yet confirmed with a live end-to-end picture
message on 5G — that's the next real-world check.

## Setting up `clatd` (464XLAT)

`clatd` (Tore Anderson's implementation) and `tayga` are both packaged in
FuriOS's own repo, so this is just an apt install:

```sh
sudo apt-get install clatd
```

This installs both a global auto-detecting `clatd.service` and a templated
`clatd@<interface>.service`. The global one auto-detects the PLAT-facing
device and exits immediately if the system already has any IPv4 default
route (e.g. from Wi-Fi) — which means it will never activate for cellular
specifically while Wi-Fi is also connected, even though cellular still needs
its own translated IPv4 path independent of Wi-Fi. So we use the
interface-specific template instead.

The cellular bearer's kernel interface name (`ccmni0`, `ccmni1`, `ccmni2`,
...) is **not fixed** — we've seen it be `ccmni0`, `ccmni1`, and `ccmni2`
across different reconnects/RAT changes on this modem, with no obvious
pattern. A setup that hardcodes one specific `clatd@ccmniN.service` will
silently stop working the next time the modem picks a different name. So
instead of hardcoding, [`clatd/50-clatd-percif`](clatd/50-clatd-percif) is a
NetworkManager dispatcher script that asks ModemManager which interface
currently backs the *connected* bearer, each time any interface goes up or
down, and makes sure only the matching `clatd@<iface>.service` is running —
stopping any other `clatd@ccmniN.service` left over from a previous name.

```sh
sudo systemctl disable --now clatd.service
sudo mkdir -p /etc/clatd
echo 'v4-conncheck-enable=0' | sudo tee /etc/clatd/ccmni0.conf
echo 'v4-conncheck-enable=0' | sudo tee /etc/clatd/ccmni1.conf
echo 'v4-conncheck-enable=0' | sudo tee /etc/clatd/ccmni2.conf
```

(Copy `v4-conncheck-enable=0` into a `/etc/clatd/<iface>.conf` for whichever
interface names you've actually observed on your device — the dispatcher
script only picks which unit to run, each per-interface unit still reads
its own conf file. `v4-conncheck-enable=0` is the only override needed for
real-world use: it tells clatd not to bail out just because Wi-Fi already
has a working IPv4 default route.)

**Disable the package's own NetworkManager dispatcher script and install
this one instead** (do not run both):

```sh
sudo chmod -x /usr/lib/NetworkManager/dispatcher.d/50-clatd
sudo cp clatd/50-clatd-percif /etc/NetworkManager/dispatcher.d/50-clatd-percif
sudo chmod +x /etc/NetworkManager/dispatcher.d/50-clatd-percif
```

The package's own script unconditionally runs `systemctl restart
clatd.service` (the *global* unit) on every interface up/down event,
completely unaware that we've switched to the per-interface template. Since
`clatd@.service` has `Conflicts=clatd.service` in its own unit file, every
one of those restarts kills whichever `clatd@<iface>.service` is running,
within milliseconds, repeatedly, forever (confirmed via `journalctl`: our
unit kept getting `code=killed, signal=TERM` seconds after each start,
right as `clatd.service` logged `Started`). Just disabling the global unit
isn't enough — the dispatcher script calls `systemctl restart` directly,
bypassing the "disabled" state entirely. Without fixing this, the whole
setup looks broken/flapping, when the real issue is this one script
fighting the systemd unit's own `Conflicts=` relationship.

There's no need to `systemctl enable` any specific `clatd@ccmniN.service` —
the dispatcher script starts whichever one is currently correct, reactively,
every time NetworkManager reports an interface change (including at boot,
when the cellular connection first comes up). Enabling one specific
interface's unit would only cause a mismatch the next time the modem picks
a different `ccmniN`.

To confirm the dispatcher's logic works without waiting for a real network
event, run it manually the way NetworkManager would:

```sh
sudo env DEVICE_IFACE=<cellular-nm-device> /etc/NetworkManager/dispatcher.d/50-clatd-percif <cellular-nm-device> up
systemctl status 'clatd@*.service'   # should show the correct interface's unit ran
```

### What CLAT could not fix (informational)

With the `ofono2mm` patch in place, `clatd` starts cleanly and finds a PLAT
prefix via DNS64 — but real IPv4 traffic through it never got a TCP or UDP
response, on *any* NAT64 destination tried:

- Both DNS64-discovered prefixes (the carrier's own, and the RFC 6052
  well-known `64:ff9b::/96`)
- An independent, reputable third-party public NAT64 provider
  (`nat64.net`/kasperd.dk)

All four showed the identical pattern: SYN packets confirmed leaving the
device (via `tcpdump`), zero replies ever received. ICMP occasionally got a
reply on some of them; TCP/UDP never did. Meanwhile plain native IPv6 TCP to
a normal destination worked perfectly on the same connection. This points to
the carrier's network filtering/blocking NAT64-shaped traffic in general
(unless it's their own PCO-authorized session, which this device never
receives — `RADIO_DATA_IND_PCO_DATA`/`RADIO_IND_PCO_DATA` never fires,
confirmed by a small diagnostic patch to `ofono-binder-plugin`, not included
here since it led nowhere and was reverted).

This looks like a carrier network-side issue rather than anything fixable
from the device. `clatd` is left configured and ready in case that changes.

## The `mmsd` `routectld` bug: silently-failed routes, no path via CLAT

Files: `routectld/routectld.py` and `mmsd/route_controller.py` (package
`mmsd4ofono`).

Found while trying to verify the [oFono MMS IPv6 fix](#the-ofono-core-bug-mms-context-never-gets-an-ipv6-address-on-an-ipv6-only-pdn)
end-to-end: with that fix in place, a real inbound MMS notification now
arrives and `mmsd` starts fetching the content — but the download still
timed out, because the MMSC content server the carrier hands back
(`http://10.190.81.71/mmsc?...`) is an IPv4-only address, and the MMS
bearer's interface is IPv6-only on 5G NR.

`routectld` is a small root-owned daemon that exists specifically to add
destination routes for the MMSC's IP(s) via the MMS bearer's interface,
since MMS traffic needs to go over that dedicated PDN rather than the
box's normal default route. Its `setup_routes()` had two bugs:

1. It picked `addrs[0]` — whatever address the kernel happened to list
   first for the interface — as the route's source, with no regard for
   address family or scope. On an IPv6-only bearer, that's sometimes the
   auto-configured link-local address (wrong scope to route from) and,
   for an IPv4 destination, always the wrong family entirely. `pyroute2`
   either raises on the family mismatch or (depending on version) installs
   a route that can never actually carry traffic.
2. Client (`mmsd`) and server (`routectld`) talk over a Unix socket, but
   the client never read a response — it declared success as soon as its
   *write* to the socket succeeded, regardless of whether `routectld`
   actually managed to add a usable route. So route failures were
   invisible to `mmsd`, which went ahead and tried the HTTP fetch anyway,
   wasting a ~30s connection timeout instead of failing fast with a clear
   reason.

Combined effect: when case 1 failed, `mmsd` never found out, tried to
fetch over a route that didn't really point anywhere useful, and the
request fell through to the box's ordinary default route (Wi-Fi, if
connected) — which has no path to a carrier-internal address and just
times out silently.

Fixed both:

- `setup_routes()` now matches source address family (and skips
  link-scope IPv6) per destination. When the bearer has no IPv4 address
  at all for an IPv4 destination — the actual 5G NR MMS case — it routes
  that destination via the system's `clat` NAT64 interface instead of the
  raw cellular interface, if `clat` happens to be up. If it isn't
  (`clat` interface not found), it skips that destination and reports
  failure rather than installing a broken route.
- The Unix socket protocol between `route_controller.py` and
  `routectld.py` is now request/response (newline-delimited JSON) instead
  of fire-and-forget, so `mmsd` correctly learns whether route setup
  actually succeeded and can bail out immediately instead of waiting out
  a doomed HTTP timeout.

### Applying the patch

```sh
sudo cp /usr/lib/mmsd/routectld/routectld.py /usr/lib/mmsd/routectld/routectld.py.orig-bak
sudo cp /usr/lib/mmsd/mmsd/route_controller.py /usr/lib/mmsd/mmsd/route_controller.py.orig-bak
sudo patch -p1 -d /usr/lib/mmsd < /path/to/patches/0006-mmsd-fix-routectld-family-mismatch-and-silent-failure.patch
sudo systemctl restart routectld.service
# mmsd runs as user furios, session bus:
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
systemctl --user restart mmsd.service
```

### Verifying it worked

```sh
# Direct protocol test - talks to routectld exactly like mmsd does:
python3 -c "
import socket, json
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect('/run/mmsroutectl.sock')
s.sendall((json.dumps({'action':'setup','ips':['10.190.81.71']}) + '\n').encode())
print(s.makefile().readline())
"
```

Verified 2026-07-12: this now correctly returns `{"ok": false}` when the
MMS bearer is IPv6-only and CLAT is down (both true at the time of
testing — see "What CLAT could not fix" above), instead of the previous
silent, unconditional success. **Not yet verified with CLAT actually up**,
since it went down (unrelated, pre-existing carrier DNS64 flakiness)
partway through this session — that end-to-end path (real MMS content
successfully fetched via the `clat` route) still needs a live test next
time the carrier's NAT64 happens to be working.
