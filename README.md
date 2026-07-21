> **Notice:** The actual fixes developed here have moved upstream — the `clatd`
> per-bearer NAT64 work is being carried forward as a standalone fork, and the
> `ofono2mm`/`ofono`/`ofono-binder-plugin` patches are headed for their
> respective upstream projects. **Installing directly from this repo is not
> recommended** — it's kept here as a device-specific debugging log, not a
> maintained package, and its patches/scripts may conflict with the upstream
> versions once those land. Use the upstream repos instead.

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
  looked carrier-broken for a long time, but turned out to be mostly a
  **local** bug: this device is always Wi-Fi + cellular dual-connected, and
  its cellular default route is deliberately lower-priority, so anything
  only reachable via cellular (the carrier's own DNS64 resolvers, the NAT64
  translator's prefix) silently fell through to Wi-Fi's route and vanished.
  Fixed and made to persist across reconnects (see the `clatd` section
  below) — `clatd` now reliably discovers the real prefix and configures
  itself correctly. What's left is narrower and still unexplained: even
  with everything above confirmed correct, real TCP through the translator
  gets no response, while ICMP to it does.
- Separately: signal quality on 5G NR was permanently stuck at 1%, even with
  good real signal. That one's a plain variable-name typo in
  `ofono-binder-plugin` (the RIL/binder glue, a different, lower-level
  component than `ofono2mm`) — also patched, see below.
- MMS was blocked on 5G NR because oFono core's MMS-context address code
  (a different, C-level component from `ofono2mm`) only ever wired up IPv4
  for the MMS bearer, with no IPv6 equivalent — so on this carrier's
  IPv6-only MMS APN the interface never got a usable address at all. Fixed,
  see "The oFono core bug" below. A related bug in `mmsd`'s own route
  helper (picking a route source address with no regard for IP family) was
  found and fixed while verifying that end-to-end.
- Even with all of the above fixed, MMS *still* silently failed - `mmsd`
  reported every send as "sent" while it never actually left the device.
  Root cause: this whole setup only ever ran **one** `clatd` (NAT64
  translator) instance system-wide, discovered via ModemManager and scoped
  to the main data APN. The MMS APN is a second, independent IPv6-only
  bearer that ModemManager can't see at all (it's oFono-native), so it had
  no translator of its own - any IPv4 attempt on it, including reaching the
  carrier's own private MMSC address space, silently fell through to the
  main bearer's translator instead, which has no path to that
  carrier-private space. Fixed by extending the `clatd` dispatcher to
  manage a second, independent instance for the MMS bearer specifically -
  see "MMS routing: the missing per-bearer clatd instance" below. Final
  live confirmation is blocked on a separate, newly-found issue: oFono's
  own bookkeeping can drift from actual kernel interface state (context
  reported `Active` on an interface the kernel shows down, no address) -
  survives both an airplane-mode toggle and a full reboot, so it's a
  deeper RIL-layer problem, not a config issue. Everything on this
  project's side of that boundary is done and proven correct in isolation.

## First-time setup on a fresh FuriOS install

Tested against a genuinely fresh FuriOS install (SSH + usb-tethering + this
repo's patches via Branchy, nothing else) on 2026-07-16 — data and MMS both
looked broken ("5G showing, no data" / MMS silently failing) purely because
of one-time configuration that isn't part of any package. None of this is a
carrier or patch bug; it's just setup steps nobody had written down before.

1. **Main data connection defaults to IPv4-only.** oFono's `context1`
   (`Type: internet`) starts with `Protocol: "ip"` on a fresh install. Since
   5G NR on this carrier is genuinely IPv6-only, an IPv4-only request never
   gets any address at all — the interface's `ports` never gets a
   `net`-type entry from `ofono2mm`, and NetworkManager fails outright with
   `missing data port` / `device could not be readied for configuration`.
   Fix: in Settings, change the mobile data connection's IP configuration
   to IPv6 (or dual) — this is the one piece exposed in the UI, since
   `context1` is NM-managed.

2. **The MMS context defaults to IPv4-only too, with no UI to fix it.**
   `context2` (`Type: mms`) has the identical problem, but it's oFono-native
   and invisible to NM/Settings entirely — there's no UI toggle for it. Fix
   with a direct D-Bus call:
   ```sh
   sudo dbus-send --system --print-reply --dest=org.ofono /ril_0/context2 \
     org.ofono.ConnectionContext.SetProperty string:"Protocol" variant:string:"dual"
   ```

3. **`mmsd` needs a restart after that change.** A live `SetProperty` on an
   already-running oFono context isn't picked up by an already-running
   `mmsd` — its `PushNotification` agent registration and context-monitoring
   setup only happen at `mmsd` startup. Without a restart, inbound WAP push
   notifications have nowhere to be delivered even though the context
   itself is now healthy:
   ```sh
   systemctl --user restart mmsd
   ```

With all three done, a from-scratch install running only the patches from
Branchy sent and received real MMS end-to-end, confirmed via `mmsd`'s own
log (`Response status: 200`, `MessageAdded ... Status: received`) — same as
the device this whole investigation was originally done on.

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
sudo systemctl mask --now clatd.service
sudo cp clatd/50-clatd-percif /etc/NetworkManager/dispatcher.d/50-clatd-percif
sudo chmod +x /etc/NetworkManager/dispatcher.d/50-clatd-percif
sudo cp clatd/clatd-percif-handler /usr/libexec/clatd-percif-handler
sudo chmod +x /usr/libexec/clatd-percif-handler
```

`clatd@.service` hardcodes `-c /etc/clatd/%i.conf` and **refuses to start at
all** if that file doesn't exist yet (`Config file passed on cmdline doesn't
exist`) — and since the interface name isn't a small fixed set (we've now
observed `ccmni0`, `ccmni1`, `ccmni2`, *and* `ccmni3` across reconnects, with
no sign that's the full list), pre-creating a handful of `.conf` files by
hand doesn't scale; the first time the modem picks a name you haven't
created one for, `clatd` just fails outright. **As of 2026-07-12 the
dispatcher script itself creates `/etc/clatd/<iface>.conf` on demand**,
every time it runs, for whatever interface is currently in use — see
["Making the routing fixes persist"](#making-the-routing-fixes-persist-2026-07-12)
below for what it writes and why. No manual per-interface file management
needed any more.

**Masking `clatd.service` (rather than `chmod -x` on the package's own
`50-clatd` dispatcher script) is what neutralizes the conflict with our
per-interface units, and it's what we use as of 2026-07-12** — per
review feedback (Bardia), a raw file-permission override on a
package-owned file is awkward to ship in Debian packaging (needs a
diversion or file-state override to survive `dpkg` reinstalling the
original permissions). Masking is a normal, packageable systemd
operation instead (a maintainer script doing `systemctl mask` on
install, `systemctl unmask` on remove).

An earlier idea — leaving `50-clatd` itself alone (`+x`) but overriding
`clatd.service`'s `ExecStart=` to a no-op (`/usr/bin/true`) via a
`/usr/lib/systemd/system/clatd.service.d/` drop-in) — was tried and
**does not work**: `clatd@.service` declares `Conflicts=clatd.service`,
and `Conflicts=` is enforced bidirectionally at the unit-activation
level, independent of what the started unit's `ExecStart` actually
does. Verified on-device: with the stub in place, `systemctl restart
clatd.service` (what `50-clatd` calls) still killed the running
`clatd@<iface>.service` instance immediately, before the stubbed
`ExecStart` even mattered. Masking works instead because a masked
unit's start transaction is rejected outright (`Unit clatd.service is
masked`) — systemd never gets far enough to resolve the `Conflicts=`
relationship at all. Verified with the exact call `50-clatd` makes
(`systemctl --no-block restart clatd.service`, as root): fails
immediately with exit 1, zero effect on the running per-interface
instance. `50-clatd` itself needs no changes and can stay installed
and executable — masking `clatd.service` makes every one of its
`systemctl restart clatd.service` calls a harmless no-op regardless of
how often it fires.

`50-clatd-percif` itself is a thin dispatcher trampoline — it only does
cheap synchronous checks (which interface/event this is) and then launches
[`clatd/clatd-percif-handler`](clatd/clatd-percif-handler) detached (`&`)
under `/usr/libexec` for the actual work. That work involves several
`sleep`-based retry loops (waiting for ModemManager to report the bearer,
waiting for the interface's address, a 20s address-correction watcher), and
NetworkManager/nm-dispatcher processes dispatcher scripts for interface
events serially — a slow dispatcher script can delay it from even starting
the *next* event, which matters here specifically since this device's
cellular link is prone to rapid up/down flapping during reconnects (see the
reconnect-storm notes below). Both files need to be installed together;
`50-clatd-percif` exits immediately if the handler isn't present/executable
at `/usr/libexec/clatd-percif-handler`.

(Why this matters at all: the package's own script unconditionally runs
`systemctl restart clatd.service` — the *global* unit — on every interface
up/down event, completely unaware we've switched to the per-interface
template. Confirmed via `journalctl` before masking was in place: our unit
kept getting `code=killed, signal=TERM` seconds after each start, right as
`clatd.service` logged `Started` — repeatedly, forever, every single
reconnect. Without masking, the whole setup looks broken/flapping, when
the real issue is just this one systemd `Conflicts=` relationship.)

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

### 2026-07-12 REFRAME — most of "CLAT could not fix" above was a local bug, not the carrier

The `RADIO_DATA_IND_PCO_DATA` / NAT64-destinations-all-fail investigation
above was real, but it was run on a device that's *always* Wi-Fi + cellular
dual-connected, and that turned out to matter a lot. Re-investigated after
the user pointed out their Samsung S25 Ultra, same carrier line, gets
working modem-offloaded 464XLAT on 5G NR right now — which directly
contradicted "the carrier blocks NAT64-shaped traffic" as a blanket
statement.

**DNS64 prefix discovery is not carrier-broken, and not wholesale-only.** A
raw DNS query sent directly to this carrier's resolver (`fd00:976a::9`),
correctly routed via the cellular interface, reliably returns a real
synthesized AAAA (`2607:7700:0:2:0:2::/96` embedding the target IPv4) — on
the plain `fast.t-mobile.com` APN, not just `wholesale`. `clatd`'s repeated
"No PLAT prefix could be discovered" failures were a **local** problem: this
device's cellular default route is deliberately lower-priority than Wi-Fi's
(so Wi-Fi is preferred for general traffic), so *any* destination only
reachable via cellular — including the carrier's own internal DNS64
resolvers — silently fell through to Wi-Fi's default route and vanished,
since Wi-Fi obviously can't reach carrier-internal addresses. Confirmed via
`resolvectl status`: both `wlan0` and the cellular interface were
simultaneously marked `Default Route: yes` for DNS purposes, and
`systemd-resolved` was favoring Wi-Fi's fast public resolver over the
carrier's for a generic lookup like `ipv4only.arpa`.

**`clatd`'s own address selection (`clat-v6-addr=shared`) was hit by the
same bug, with worse consequences.** It does its own route lookup toward
the (just-discovered) PLAT prefix to decide what address to identify
itself as to the carrier's translator. With no specific route to that
prefix, this *also* resolved via Wi-Fi — so `clatd` would start up
"successfully" (prefix discovered, `tayga` running) while actually
configuring itself with Wi-Fi's IPv6 address. Every translated packet it
sent toward the carrier's translator then carried a source address that
network has never heard of and has no path back to. Confirmed via
`tcpdump`: SYNs leaving with the wrong (Wi-Fi) source address, predictably
zero replies.

**Fixed both** by adding explicit routes for the carrier's DNS64 resolvers
(and, once discovered, the NAT64 prefix itself) via the cellular interface
— see the next section for how this is made to survive reconnects. With
that in place, `clatd` reliably discovers the real prefix and — *usually* —
correctly self-identifies with the cellular interface's own address
(confirmed via the `ip -6 rule` it installs and via `tcpdump` showing
correctly-sourced SYNs reaching the carrier's translator).

**What's left, and does look like a real, narrower issue:** with the
address genuinely correct (verified both automatically and by hand), actual
TCP through the translator still gets zero replies — SYN retransmits
confirmed leaving with the right source/destination, `clatd`'s own nftables
return-path counter stays at 0. ICMP to the translator's own address
works fine, but that only proves the box is alive, not that its stateful
TCP relay functions for this APN. This narrower question — DNS64 discovery
works, the translator responds to ICMP, but TCP sessions through it don't
complete — is *not* explained by anything found so far and is the genuine
remaining mystery, closer in shape to (but much more specific than) the
original "carrier blocks it" theory above. Not re-tested yet on `wholesale`
specifically (where the S25's *modem-offloaded* CLAT works) — worth trying
if `wholesale` can ever be brought up as this device's data APN (see
"What's still unresolved" earlier in this doc).

### Making the routing fixes persist (2026-07-12)

The fixes above (routes to the carrier's DNS64 resolvers, and to the NAT64
prefix once known) were first applied by hand with `ip route add` to
confirm the diagnosis. Two things had to change to make them actually
survive reconnects:

**1. The cellular data interface (`ccmni2` here) is NetworkManager-managed,
and NM periodically reasserts its own idea of that connection's routing
table** — which silently deletes any route added out-of-band with plain
`ip route`, not just on reconnect but on other NM-internal events too
(observed a manually-added route vanish mid-session with no interface event
at all). Routes have to go through NM itself to stick:

```sh
sudo nmcli connection modify <uuid> +ipv6.routes "fd00:976a::9/128 ::"
sudo nmcli connection modify <uuid> +ipv6.routes "fd00:976a::10/128 ::"
```

(`<uuid>` is the cellular connection's NM UUID, e.g. from `nmcli connection
show`.) These stick across reconnects and correctly follow the connection
even when the interface name itself rotates (`ccmni2` → `ccmni3` etc.) —
NM re-applies them to whatever interface currently backs the connection.
The MMS bearer isn't NM-managed at all (see the `mmsd`/`routectld` section
below), so this specific problem doesn't apply there, but it has no
built-in routing at all, which is the separate problem that section covers.

**2. [`clatd/50-clatd-percif`](clatd/50-clatd-percif) was extended to set
up everything `clatd` itself needs before starting it**, rather than
relying on all of it already being in place:

- Creates `/etc/clatd/<iface>.conf` on demand for whatever interface name
  is currently in use (see above — this alone fixes `clatd` refusing to
  start at all on a never-before-seen `ccmniN`), including
  `dns64-servers=<carrier's resolvers>` so discovery goes straight to the
  carrier instead of through the system resolver's broken Wi-Fi-preferring
  behavior.
- Retries the ModemManager bearer lookup (up to 8s) before giving up — an
  interface's "up" event fires before ofono2mm/ModemManager necessarily
  agree the bearer is connected yet, especially right after a reconnect.
- Retries reading the interface's own global address (up to 5s) before
  adding the DNS64-resolver routes, for the same reason — proceeding with
  no source address defeats the point.
- Runs a background watcher for up to 20s after starting `clatd` that
  checks whether it picked its own address correctly (readable from the
  `ip -6 rule` it installs) and, if not, adds a corrected route for the
  actual discovered prefix and restarts it once.

**Known remaining gap (partially addressed 2026-07-12):** that last watcher
was reliable after a single, isolated reconnect, but under *rapid,
closely-spaced* reconnect churn it could lose the race and leave `clatd`
self-identified with Wi-Fi's address instead of cellular's.

Splitting the dispatcher into a trampoline + backgrounded
[`clatd-percif-handler`](clatd/clatd-percif-handler) (same date, per review
feedback that the old inline `sleep`-based retry loops could delay
nm-dispatcher's processing of the next interface event — see the install
section above) made this *more* likely, not less, at first: the old
synchronous loops incidentally throttled how fast overlapping invocations
could pile up, since nm-dispatcher processes scripts for an event serially.
With the dispatcher returning near-instantly instead, closely-spaced
up/down events could launch multiple `clatd-percif-handler` instances
genuinely concurrently. **Confirmed this actually happens and actually
matters**, live on the phone during a real reconnect-storm episode the same
day: found 4-5 concurrent handler instances piled up, each restarting
`clatd@<iface>.service` and racing to install the fwmark `ip -6 rule` —
left **5 stale duplicate rule entries** with different (stale) source
addresses after the storm settled, plus `clatd`'s nftables table missing
entirely despite `systemctl` reporting the unit "active". (Manual recovery
in that state: `systemctl stop clatd@<iface>.service`, delete every
leftover `ip -6 rule ... fwmark 0xc1a7 lookup 49575` by hand, confirm no
stray `clat` interface or `inet clatd` nftables table, then start fresh.)

Fixed the concurrency itself with a non-blocking `flock` single-instance
lock in `clatd-percif-handler` — confirmed the fix works (a second trigger
fired 0.3s after the first exits immediately instead of piling on, first
instance runs uninterrupted). That should make the underlying
address-selection race substantially less likely too, since handler runs
are now serialized instead of stepping on each other — but the original
narrow scenario (does the watcher itself still occasionally lose the race
even one-at-a-time under very tight churn) hasn't been specifically
re-tested in isolation since the lock went in, so treat that part as
improved-but-not-reverified rather than fully closed.

**Why this wasn't pushed further today:** even with the address manually
confirmed correct, real TCP through the translator still doesn't get a
response (see the paragraph above this subsection) — so perfecting the
address-selection race doesn't currently unlock working IPv4-over-cellular
on its own anyway. The DNS64-discovery fix (which *is* solidly persistent
now, verified across several real reconnects) was the main practical win
this session; the address-selection watcher is best-effort on top of that.

### Applying the persistence fixes

```sh
sudo nmcli connection modify <cellular-connection-uuid> +ipv6.routes "fd00:976a::9/128 ::"
sudo nmcli connection modify <cellular-connection-uuid> +ipv6.routes "fd00:976a::10/128 ::"
sudo nmcli connection down <cellular-connection-uuid>
sudo nmcli connection up <cellular-connection-uuid>

sudo cp clatd/50-clatd-percif /etc/NetworkManager/dispatcher.d/50-clatd-percif
sudo chmod +x /etc/NetworkManager/dispatcher.d/50-clatd-percif
sudo cp clatd/clatd-percif-handler /usr/libexec/clatd-percif-handler
sudo chmod +x /usr/libexec/clatd-percif-handler
```

(If you already have the older version of `50-clatd-percif` installed from
earlier in this doc, this replaces it — same install location. As of
2026-07-12 the actual logic moved out to `clatd-percif-handler` under
`/usr/libexec`, launched detached — see the install section above for why.
`clatd.service` should already be masked from that section too — masking
is a one-time step, not something to redo here.)

### Verifying it worked

```sh
# Trigger it manually the way NetworkManager would, without waiting for a
# real reconnect:
sudo env DEVICE_IFACE=<cellular-nm-device> /etc/NetworkManager/dispatcher.d/50-clatd-percif <cellular-nm-device> up

# Should show a real synthesized prefix, not a hang or "No PLAT prefix":
journalctl -u 'clatd@*' --no-pager -n 15

# Should show the CELLULAR interface's own address, not Wi-Fi's:
ip -6 rule show | grep fwmark
ip -6 addr show <cellular-iface> | grep global   # compare by eye
```

Verified 2026-07-12 across three separate real reconnects (oFono context
toggle, and a full `nmcli connection down`/`up` cycle): `clatd` came up and
discovered the real prefix every time, including once on a brand new
`ccmni3` interface name never seen in an earlier session (confirming the
on-demand conf file creation works, not just the routing fix).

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
MMS bearer is IPv6-only and CLAT is down, instead of the previous silent,
unconditional success. **Still not verified end-to-end with CLAT actually
up and passing real traffic** — at the time of testing CLAT was down for
what turned out to be a local routing bug (see the "2026-07-12 REFRAME" in
the `clatd` section above), since fixed and made to persist across
reconnects. But that same investigation found a further, still-unresolved
issue: even with `clatd` correctly configured, real TCP through the
translator gets no response. So this fix is protocol-correct (confirmed)
and CLAT itself is now reliably reachable (confirmed), but a real MMS
picture successfully fetched via the `clat` route is blocked on that
TCP-relay mystery, not on anything in this file any more.

## MMS routing: the missing per-bearer clatd instance

Resuming 2026-07-15. With everything above fixed, a real test MMS (text
and picture, both) still silently failed: `mmsd` reported `Status: sent`
for both, but neither ever arrived. Turned out `mmsd` sets that status the
moment a message is queued, before any network attempt at all - not a
delivery confirmation. The real picture, from `mmsd`'s own verbose log:

```
send_message: Sending message to: http://10.201.253.5/mms/wapenc using proxy: None
send_message: Error sending message: Connection timeout to host http://10.201.253.5/mms/wapenc. Retrying...
send_message: Sending message to: http://10.201.253.4/mms/wapenc using proxy: None
send_message: Error sending message: Connection timeout to host http://10.201.253.4/mms/wapenc. Retrying...
```

...cycling through 10+ different backend addresses over several minutes,
every single one timing out. All of them were `10.x` - the carrier's own
private MMSC infrastructure, not the public internet.

### First, ruled out: APN configuration

Compared the live oFono contexts against the phone's own vendor-shipped
carrier database (`/usr/share/mobile-broadband-provider-info/serviceproviders.xml`,
matched against this SIM's real network ID, MCC 310 / MNC 260) and they
matched exactly, value for value - data APN `fast.t-mobile.com`, MMS APN
`mobilenet` with MMSC `http://mms.msg.eng.t-mobile.com/mms/wapenc`, no
proxy. Not an APN misconfiguration.

### Root cause: one clatd instance, scoped to the wrong bearer

```sh
# General public internet, same clat path, works fine:
curl -o /dev/null http://example.com   # succeeds instantly

# The MMSC's own private address space does not:
curl -o /dev/null http://10.200.186.5/  # hangs until timeout - SYN sent, no reply at all
```

That split is the key clue: NAT64 itself works, so this isn't a repeat of
the TCP-relay mystery two sections up. `ip route show` explained it - there
is exactly **one** clatd instance system-wide:

```
default dev clat scope link metric 2048 mtu 1260 advmss 1220
```

...and `ps aux` showed it bound specifically to the main data bearer:
`/usr/sbin/clatd -c /etc/clatd.conf -c /etc/clatd/ccmni1.conf plat-dev=ccmni1`.
The MMS APN is a second, completely independent bearer (a different oFono
`ConnectionManager` context, `Type: mms`) that only ever has an IPv6
address - any IPv4 destination on it, including the MMSC, falls through to
whatever the system default route is, which is the main bearer's
translator. A translator scoped to the public-internet-facing bearer has
no reason to have any path to the *other* bearer's private carrier
infrastructure - and confirmed live, it doesn't.

`clatd-percif-handler`'s discovery is ModemManager-based
(`mmcli -m <idx>` → connected bearer → interface), and the MMS context
**never shows up there at all** - it's purely oFono-native, invisible to
ModemManager entirely. So there was never any mechanism that could have
started a second instance for it, automatic or otherwise.

### Getting two clatd instances to coexist

Manually starting a second instance (`clatd@ccmni2.service`, the MMS
bearer's interface at the time) surfaced every place clatd assumes it's
the only instance on the system, one collision at a time:

1. **TUN device name.** Both instances default to the same `clat` device.
   Second one to start: `Unable to attach tun device clat, aborting:
   Device or resource busy`. Needs its own `clat-dev=`.
2. **`clat-v6-addr=shared` auto-selection.** With two active cellular-ish
   interfaces present, clatd's own route-based address selection can't
   tell them apart and picked the *other* instance's address instead of
   its own - which then collided with a route that instance already owned.
   Needs an explicit `clat-v6-addr=` instead of relying on auto-detection.
3. **The IPv4 default route.** clatd's own default is to install itself as
   the system's `0.0.0.0/0` route (`v4-defaultroute-enable=1`) - fine for
   a single instance, but the second one competing for the same default
   route (same metric) is both wrong (general internet should stay on the
   main bearer) and fails outright (`RTNETLINK answers: File exists`).
   Set `v4-defaultroute-enable=0` on the second instance instead of trying
   to become *the* default - see the correction below on how its traffic
   actually gets routed instead.
4. **`route-table`.** Both instances default to the same table (`0xc1a7`),
   which collides at the `ip -6 rule add` step clatd does internally
   (hardcoded `prio 0`, not configurable - the route-table override is the
   only available way to keep the two rules from colliding). Needs a
   decimal value in the config file, not the `0x...` form the built-in
   default is documented in (`route-table=0xc1a8` → `- integer expected`;
   use `49576`).

With all four given unique values, the second instance starts cleanly and
stays up - confirmed live, repeatedly, including a full successful
bootstrap (`tayga` up, correct NAT64 prefix, correct proxy-ND address, no
collisions).

**Correction (per review feedback from Bardia):** this section originally
had `clatd-percif-handler` install a static route for a hardcoded
`10.0.0.0/8` (this carrier's own private range) pointing at `clat-mms`, so
that *something* would route traffic there once the instance started. That
baked in an assumption specific to this one carrier's address layout, which
wouldn't hold for others. It's also unnecessary: once `routectld` invokes
`clatd-percif-handler --mms-only` synchronously before every real send/receive
(see "Event-driven instead of polling" below) and adds its own host route
for the exact MMSC destination address at that point, nothing ever needed
the blanket route to already exist - by the time any traffic actually flows,
the precise on-demand route is already in place. Removed the static route
entirely rather than just parameterizing the range, since correctness
doesn't depend on knowing any carrier's address space in advance at all.

### Extending the dispatcher for a second interface

`clatd-percif-handler` (see "Making the routing fixes persist" above) now
manages both bearers:

- MMS-context discovery goes directly against oFono
  (`org.ofono.ConnectionManager.GetContexts`, looking for `Type: mms` with
  `Active: true`), independent of the ModemManager-based lookup used for
  the main bearer, since ModemManager never sees this context at all.
- The stale-instance cleanup loop now preserves *both* the cellular and
  MMS interfaces, instead of stopping anything that isn't the single
  tracked cellular one.
- The MMS block is placed *before* the existing cellular block in the
  script, deliberately - the cellular block's own address-correction
  watcher can `exit 0` the whole script early, which would otherwise skip
  the MMS section entirely whenever that fires first.
- An idempotency check (an `ActiveState` query before doing anything)
  skips re-running setup entirely when the MMS instance is already up and
  healthy - without it, a poll landing mid-send would restart a
  perfectly good instance every cycle, and MMS retry storms have been
  observed to run for minutes.

`clatd-percif-handler` itself was rewritten from shell to Python -
managing two bearers pushed it well past "a few `mmcli`/`systemctl` calls
glued together with sed/awk" into genuinely awkward territory. It talks to
oFono and systemd directly over D-Bus (`org.ofono.Manager`/
`ConnectionManager` for bearer discovery, `org.freedesktop.systemd1.Manager`
for unit start/stop/state) instead of shelling out and scraping CLI
output; only `ip` is still invoked as a subprocess, since hand-rolling
netlink calls for a handful of one-off route/address queries isn't worth
it.

A second problem: even with the handler able to manage the MMS bearer,
*nothing ever triggered it*. Confirmed live - sending a real MMS brought
the bearer up, but the NetworkManager dispatcher never fired at all, for
the same reason discovery needed a different path: NetworkManager doesn't
manage this bearer, so it never sees the interface change state. The
`--mms-only` flag exists for exactly this: a way to invoke the handler for
just the MMS bearer without touching the cellular block (which
unconditionally rewrites config and restarts clatd on every invocation -
fine for the dispatcher's real, comparatively rare up/down events, but
not something anything should call on a tight interval).

The first fix tried here was a systemd timer polling `--mms-only` every
5s. That worked, but polling on a fixed interval regardless of whether
anything is actually happening is the wrong shape for what's fundamentally
an event - see "Event-driven instead of polling" below for what replaced
it. `--mms-only` itself stayed, since something still needs a way to
invoke just the MMS half.

### Applying the patch

```sh
sudo install -m 755 clatd/50-clatd-percif /usr/lib/NetworkManager/dispatcher.d/50-clatd-percif
sudo install -m 755 clatd/clatd-percif-handler /usr/libexec/clatd-percif-handler
```

### Verifying it worked

```sh
# Manually trigger just the MMS half:
sudo /usr/libexec/clatd-percif-handler --mms-only

# Should show a second, independent instance (distinct clat-mms device,
# distinct table) once the MMS bearer is active:
systemctl status clatd@<mms-iface>.service
ip -6 rule show   # should show two rules, different "table" values

# Host route to the actual MMSC address, added by routectld on demand
# right before a real send/receive - only present during an in-flight
# attempt, not pre-installed (see the note below on why there's no
# static blanket route to a private range any more):
ip route show table main | grep clat-mms
```

Verified 2026-07-15: the second instance boots cleanly and correctly
multiple times, with proper isolated routing, whenever the underlying
bearer itself is in a healthy state.

**Not yet verified end-to-end with a real MMS actually arriving.** Every
attempt so far has landed in a window with a separate, newly-found
problem: oFono reported the MMS context `Active: true` on a named
interface (`ccmni1` at the time) while the kernel showed that same
interface down, no address at all -

```sh
ip -6 -o addr show dev ccmni1 scope global   # empty
ip -brief addr show ccmni1                   # DOWN
```

- meaning oFono's own bookkeeping had drifted from actual kernel reality.
`clatd-percif-handler` correctly refused to configure `clatd` with no real
source address to bind to (rather than silently misconfiguring it), so
this isn't a bug in this fix - the underlying bearer genuinely wasn't
usable no matter how it was routed.

### `Error 44 setting pref mode` - resolved 2026-07-15

The above coincided with `ofonod` continuously logging `Error 44 setting
pref mode` roughly every 2 seconds, for hours - present since before this
investigation started, and survived both an airplane-mode toggle and a
full reboot. Chased down with debug instrumentation added to
`ofono-binder-plugin`'s `binder_network.c` (temporary, not committed -
logged every input to `binder_network_actual_pref_modes()`, which ANDs
together several bitmasks to decide which RATs the modem is actually
allowed to use). Output pinpointed it immediately:

```
settings->techs=0xf settings->pref=0x7 supported=0xf net->allowed_modes=0xf
radio_state=10 really_allowed=0xf result=0x7
```

`0x7` = GSM|UMTS|LTE. `0x8` (NR/5G) is missing from `pref` specifically -
every other input has it. `44` itself is `RADIO_ERROR_INVALID_ARGUMENTS`
(from `/usr/include/gbinder-radio/radio_types.h`), not an OEM-opaque code -
the modem was rejecting the plugin's periodic attempt to (re-)request a
technology preference that excluded NR, presumably because the network had
already granted NR and the modem saw the request as invalid given its own
current state.

`settings->pref` traces back to oFono's own `RadioSettings.TechnologyPreference`
D-Bus property, which is **persisted to disk** - explaining why it survived
a reboot. Something had previously set it to `"lte"` rather than `"nr"` or
`"any"`, and it stayed stuck there indefinitely regardless of the modem's
real capability:

```sh
dbus-send --system --print-reply --dest=org.ofono /ril_0 \
  org.ofono.RadioSettings.SetProperty string:"TechnologyPreference" variant:string:"nr"
```

Verified: zero recurrences after, persisted correctly across an `ofono`
restart. This is a one-time manual remediation for a persisted setting, not
a file this repo tracks - if you hit the same loop, check
`org.ofono.RadioSettings.GetProperties`'s `TechnologyPreference` value
first.

### Duplicate/stale dispatcher scripts - resolved 2026-07-15

NetworkManager runs dispatcher scripts from **both**
`/etc/NetworkManager/dispatcher.d/` and
`/usr/lib/NetworkManager/dispatcher.d/` when a same-named script exists in
both. An old, pre-MMS-extension copy of `50-clatd-percif` (plus a
`.pre-split-bak`) was still sitting in `/etc/` from an earlier session,
executable, alongside the current one in `/usr/lib/`. The stale copy
predated the `clat-mms` self-loop guard (see "Extending the dispatcher"
above), so it kept reacting to the MMS clatd instance's own tun device
coming up/down. Removed:

```sh
sudo rm /etc/NetworkManager/dispatcher.d/50-clatd-percif \
        /etc/NetworkManager/dispatcher.d/50-clatd-percif.pre-split-bak
```

Also re-confirmed the stock package dispatcher
(`/usr/lib/NetworkManager/dispatcher.d/50-clatd`) was still executable
despite `clatd.service` being masked (commit `285c8db`). Masking the
*target* doesn't stop `clatd@.service`'s `Conflicts=clatd.service` from
still firing on every attempted (if doomed) restart of it - the conflict
resolution runs before systemd discovers the target is masked, stopping
any real per-interface instance in the process. `chmod -x` on the script
itself, not just masking its target, is the actual fix:

```sh
sudo chmod -x /usr/lib/NetworkManager/dispatcher.d/50-clatd
```

### The missing outbound MMS route - resolved 2026-07-15

Even with all of the above healthy, curl to any MMSC backend address
timed out completely, and neither `ccmni1` nor `ccmni2`'s kernel TX
counters moved when `clat-mms` itself clearly received the translated
packets from `tayga`. clatd's own `route-table` option (per its man page)
only ever holds the *return* route - PLAT-prefix traffic addressed back to
the CLAT - it has no equivalent for the outbound direction. With the
default `clat-v6-addr=shared`, that's fine: the CLAT just borrows whatever
route the host OS already has toward the PLAT. But the MMS instance uses
an *explicit* `clat-v6-addr` (see "Getting two clatd instances to coexist"
above, collision #2) to avoid an address-selection collision with the
cellular instance - and explicit-address mode has no route of its own. The
MMS bearer never owns the system default route either
(`v4-defaultroute-enable=0`), so ordinary destination-based routing fell
through to the cellular instance's default route via `ccmni2` instead -
which the carrier's ingress filtering then silently dropped, since the
packet's source address didn't belong to that bearer.

Fixed in `clatd-percif-handler` (`ensure_mms_outbound_route()`): installs
a `default` route via the MMS interface in the same dedicated route table
already used for the return path, plus a `from <clat-v6-addr> lookup
<table>` policy rule so only packets actually sourced from the MMS CLAT's
own address are affected - general system routing is untouched. Verified
live: `ccmni1`'s TX counters now move on every send attempt, confirming
packets actually leave via the right bearer.

### `routectld`'s hardcoded `clat` fallback - resolved 2026-07-15

A second, independent bug, this time in `mmsd` itself (not this repo's
code): `routectld` (see "Confirmed and patched: `mmsd`'s own MMS-context
routing" below) falls back to routing IPv4-destination traffic via a NAT64
translator device when the MMS bearer has no IPv4 address of its own -
but it looked up a device literally named `clat`, the *cellular* instance,
with no awareness that a separate `clat-mms` device now exists
specifically for this traffic. See
`patches/0007-mmsd-routectld-prefer-clat-mms-fallback-device.patch` -
prefers `clat-mms`, falls back to `clat` for setups without the per-bearer
split. Applied the same way as patch 0006 (`routectld.py` is plain
Python, no rebuild needed, just restart `routectld.service` and `mmsd`'s
user service after).

### Dead end investigated first: local routing confirmed correct, MMSC still unreachable via CLAT

With every fix above applied, a real send now gets all the way to an
actual HTTP POST attempt against the MMSC (`mmsd`'s own log shows
`Sending message to: http://<addr>/mms/wapenc`, no more silent routing
failures beforehand) and `ccmni1`'s TX counters confirm packets genuinely
leave via the correct bearer. But across three full send attempts,
cycling through 10+ different `10.x` MMSC backend addresses each time,
**every single one timed out with zero response** - not "some backends
down," a uniform 100% timeout rate. That pattern, after ruling out every
local routing/config issue found above, points at a carrier-side
limitation specific to this 5G NR MMS PDN context - possibly this carrier
only serves MMS over LTE, not NR, which would also explain the original
report that MMS worked for someone else "using the default T-Mobile APN
settings" (no indication they were on 5G NR specifically at the time).
**Tested and ruled out**: swapped the MMS context's APN through three
different values - the T-Mobile-default `mobilenet`, US Mobile's own
provided `wholesale`, and the phone's shipped provider database's
dedicated (SIM-matched, MCC 310/MNC 260) US Mobile entry `pwg` - all three
via live `org.ofono.ConnectionContext.SetProperty` (deactivate, change
`AccessPointName`/`MessageCenter`, reactivate). Identical 100% timeout
result across every one, ruling out APN misconfiguration.

**Also tested and inconclusive**: forced `TechnologyPreference=lte` via
`org.ofono.RadioSettings.SetProperty`, followed by a full radio power
cycle (`org.ofono.Modem.SetProperty("Online", false)` then `true`) to
force re-registration. `NetworkRegistration.Technology` still reported
`nr` afterward, both times. That suggests this network runs 5G NSA
(Non-Standalone) - NR rides as a secondary carrier over an LTE anchor,
and PDN/bearer establishment happens over LTE's control plane regardless
of which RAT label gets reported - so there may not be a genuinely
separate "5G NR MMS PDN" to blame in the first place, undercutting the
RAT-specific theory. Reverted back to `nr` afterward (forcing `lte`
achieved nothing and there's no reason to leave general data on a
degraded preference).

Also worth knowing: `mmsd` itself hardcodes a `Type == "mms"` filter when
looking for `MessageCenter`/APN settings (`ofono_mms_modemmanager.py`) -
it will never read those from a combined `internet`-type context no
matter how the carrier's own database tags it. So even though the
phone's database describes `pwg` as "combined MMS / Cellular Data APN"
with `usage=internet`, collapsing to a genuinely single oFono context
isn't possible without patching `mmsd` too - a second `Type: mms` context
object is unavoidable given the current client software, independent of
what the network side actually supports.

With APN and RAT both ruled out, the MMSC's total, uniform unreachability
looks like it needs either carrier support engagement (ask US Mobile
directly why this SIM/device can't reach it) or a side-by-side packet
capture against a device that's confirmed working, neither of which is
resolvable through further client-side configuration changes alone.

One environment-specific gotcha hit while testing over a WireGuard tunnel
back to a home server for remote access: if the tunnel is configured as a
full-tunnel default route (`AllowedIPs = 0.0.0.0/0, ::/0`), it captures
*all* outbound traffic, including `clat-mms`'s translated packets meant
for the carrier's own private network - confirmed live via `ip -6 route
get` showing the MMSC's translated destination routed out the WireGuard
interface instead of `ccmni1`. If the tunnel's own endpoint is unreachable
at the time, this silently black-holes MMS sends (and looks identical to
every other symptom in this section) as well as general internet access
system-wide. Disconnect the VPN before testing MMS, or add a routing
exception for `clat-mms`-sourced traffic if the tunnel needs to stay up.

### Actual resolution: `mmsd` never asked for an IPv6 address in the first place

Everything above turned out to be chasing the wrong layer. Separately from
this repo's own routing work, general (non-MMS) IPv4 traffic through this
carrier's network was confirmed to have the exact same symptom - packets
leave correctly via `clat`, zero response ever comes back from the PLAT
gateway (`nft`'s own return-path rule counter stuck at `packets 0 bytes 0`
no matter how many outbound packets it sent). But hostname-resolved
traffic worked perfectly the whole time, over plain DNS64 + native IPv6,
never touching CLAT at all - confirmed live (`ping walmart.com` resolving
to a synthesized `2607:7700::` address and getting real replies). So the
carrier's actual, current fault is narrower than "IPv4 is broken": it is
specifically the local CLAT/TAYGA translation path (i.e. anything using a
raw IPv4 socket to a literal address) that gets no response - DNS64 to
native IPv6 works fine, including, it turns out, to the MMSC itself.

`mmsd`'s own resolver just never gave it the chance to use that working
path. `mmsd/utils.py`'s `resolve_host()` hardcoded
`family=socket.AF_INET` - it will never return an AAAA record, synthesized
or otherwise, no matter what the resolver could offer. Every MMS send was
therefore forced through the one local path that happens to be broken on
this carrier right now, regardless of the fact that the exact same
hostname-based DNS64 route that works for everything else would have
reached the same MMSC just fine.

Two fixes, both to `mmsd` itself (not this repo's own code):

1. **`patches/0008-mmsd-resolve-host-prefer-ipv6-dns64.patch`** -
   `resolve_host()` now resolves with `AF_UNSPEC` and explicitly sorts
   IPv6 results first (`getaddrinfo`'s own ordering isn't reliable enough
   to depend on, and the original code built its return list from an
   unordered `set()` besides). Falls back to IPv4 only if the resolver
   genuinely offers nothing else - so the CLAT path (see "Getting two
   clatd instances to coexist" above) still matters as a fallback for
   whatever this carrier's future IPv6/DNS64 availability turns out to be,
   it just isn't the only option any more.
2. **`patches/0009-mmsd-bracket-ipv6-literals-in-mmsc-url.patch`** - once
   `resolve_host()` could actually return an IPv6 literal, a second,
   independent bug surfaced: the code builds the connect URL by dropping
   the resolved address straight into the URL's `netloc` unbracketed
   (`http://2607:7700:0:2:0:2:abe:5147/mms/wapenc`). Per RFC 3986 3.2.2,
   an IPv6 literal in a URL host component must be wrapped in `[...]` -
   without it, the HTTP client can't parse the URL at all (misreads the
   address's own colons as a port separator) and fails before ever
   attempting a connection. Fixed the same bracketing gap in the (currently
   unused, since this carrier's MMSC config has no
   `MessageProxy`) proxy-address construction too, since it's the exact
   same bug waiting to happen the moment a proxy is configured.

**Verified end-to-end, live, 2026-07-15**: with both fixes applied, a real
send resolved the MMSC to a synthesized IPv6 address, connected over
native IPv6 (no CLAT involved at all), got a genuine HTTP 200 back from
the MMSC, and the picture/text was confirmed received on the recipient's
phone. First real, confirmed end-to-end delivery this entire investigation.

This success happened with the MMS-specific `clat-mms` machinery fully
disabled - meaning the fix that actually mattered was never in this
repo's own per-bearer clatd work at all. That work is still real and
still fixes a genuine problem (any future case where DNS64/IPv6
resolution isn't available and `resolve_host()` falls back to IPv4), just
not the one that was actually blocking MMS that day.

### Is dual-clatd itself a source of instability?

Raised after a stretch of interface renames, restart flapping, and a
carrier-side NAT64 outage all overlapping - reasonable to suspect the
second clatd instance was adding to the chaos. Investigated and only
partially true:

- **One confirmed, real bug**, now fixed: the poll-based trigger that
  used to notice the MMS bearer coming up (see "Event-driven instead of
  polling" below - superseded entirely now) ran the handler in
  `--mms-only` mode, which deliberately skips discovering the cellular
  interface to keep each poll cheap - but the stale-instance cleanup loop
  ran regardless and stopped *any* unit that was not the MMS one,
  including a cellular instance a real dispatcher event had started
  moments earlier. Confirmed live: cellular clatd instances were being
  killed within 2-6 seconds of every start, for hours, silently masked
  because Wi-Fi was covering the missing default route. Fixed by skipping
  the cleanup loop entirely in `--mms-only` mode (it has no basis to judge
  non-MMS units anyway, since it never checked them).
- **Not the cause of the rest**: the interface-renaming churn predates
  this repo's MMS work entirely (documented well before any dual-clatd
  code existed), and the carrier-side NAT64/PLAT unreachability is a
  network-side fault independent of how many local clatd instances exist.

The `clat-mms` machinery itself stays in place as a fallback (see "None of
this is needed at all" in `manage_mms()`'s own docstring - it skips
itself entirely on any bearer that already has native IPv4), just no
longer triggered by a timer at all - see below.

### Event-driven instead of polling

Feedback from Bardia: since `mmsd` never talks to NetworkManager either
way, the better trigger point isn't a timer guessing when an MMS bearer
might be active, but `routectld` itself - it already sits on the one
choke point both the send and receive paths call through, right before
either one actually needs the routing (`setup_mms_routes()`, called just
before the POST/GET). `patches/0011-mmsd-routectld-invoke-clatd-percif-handler-on-demand.patch`
adds exactly that: `setup_routes()` now runs `clatd-percif-handler
--mms-only` synchronously first, before doing anything else. Guarded so
it doesn't break installs that don't have the wrapper at all (checks the
file exists and is executable first, skips silently otherwise) - useful
for anyone running `mmsd`/`routectld` without this repo's per-bearer clatd
setup, or on a carrier where the MMS bearer just has native IPv4 and
never needs it in the first place.

This makes the poll timer entirely redundant - removed
(`clatd-percif-mms-poll.timer`/`.service` no longer exist in this repo).
Verified live: with the MMS clatd instance stopped and the (then still
present) poll timer disabled, a real send correctly triggered
`clatd-percif-handler` from inside `routectld` and brought the bearer up
before the HTTP request, no timer involved at all.

### The receive path had the exact same bug, independently

`patches/0008`/`0009` above only covered *sending* - `ofono_mms_service.py`.
The receive path (`ofono_push_notification.py`: handles the incoming WAP
Push notification, then does an HTTP GET against the MMSC to fetch the
actual content) is a separate file with its own copy of the same
resolve-then-connect logic, not a shared code path. It already benefited
from the `resolve_host()` fix (that function itself is shared), but had
its own independent, unfixed copy of the URL-bracketing bug.

`patches/0010-mmsd-bracket-ipv6-literals-in-push-notification-fetch.patch`
- same fix as `0009`, applied to this file's own copy of the logic (and
the same currently-unused proxy-address path too).

**Verified end-to-end, live, 2026-07-15**: a real incoming picture MMS
notification (from the same test recipient) fetched via
`http://[2607:7700:0:2:0:2:abe:5147]/mmsc?...` - bracketed correctly this
time - got HTTP 200, downloaded the full content (SMIL + a JPEG
attachment), and displayed correctly in Chatty. Both directions confirmed
working.

### Applying the `mmsd` patches

```sh
sudo patch -p1 -d /usr/lib/mmsd < patches/0008-mmsd-resolve-host-prefer-ipv6-dns64.patch
sudo patch -p1 -d /usr/lib/mmsd < patches/0009-mmsd-bracket-ipv6-literals-in-mmsc-url.patch
sudo patch -p1 -d /usr/lib/mmsd < patches/0010-mmsd-bracket-ipv6-literals-in-push-notification-fetch.patch
sudo patch -p1 -d /usr/lib/mmsd < patches/0011-mmsd-routectld-invoke-clatd-percif-handler-on-demand.patch
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
systemctl --user restart mmsd
sudo systemctl restart routectld
```

## Modem/RIL data-call churn: a likely root cause for the reconnect storms (found 2026-07-20)

Found while testing the `clatd` per-bearer NAT64 work from its own fork (now
tracked there, see the Notice at the top of this file) against the phone's
Wi-Fi hotspot feature. The hotspot's AP, WPA2, DHCP and NAT/forwarding rules
all checked out correctly, but clients got no internet through it. Chasing
that down surfaced two separate things - one a real local bug worth fixing
here, one bigger than anything this repo can patch.

### First: CLAT and native IPv4 competing for the same default route

The immediate cause of the hotspot's dead IPv4: this carrier's 5G NR context
is normally IPv6-only (as documented above), but was occasionally coming up
with a *native* IPv4 address (via a `dual`-protocol context request) at the
same time `clatd` was already running and had installed its own IPv4 default
route. Two live default routes for the same address family, at different
metrics, meant which one carried a given flow - and therefore whether its
return traffic came back - depended on route metric rather than on which
path the network actually recognized as legitimate for that flow. Forwarded/
NATed traffic (the hotspot's clients) hit this constantly; the phone's own
traffic hit it more rarely since most of it is native IPv6.

This is exactly what AOSP's `netd`/`ClatdController` structurally prevents:
Android never runs CLAT on a network that already has validated native IPv4,
full stop - the two are treated as mutually exclusive per-network, never
raced against each other. `clatd-bearer-manager` (in the `clatd` fork) now
does the same thing: it won't start `clatd` for a bearer that already has a
native IPv4 address, and if native IPv4 shows up mid-watch after `clatd`
already started, it stops `clatd` rather than let the two default routes
keep competing. Confirmed live: forcing that exact dual-stack race
(`ccmni1` with both a native `28.30.217.30` address and a running
`clatd@ccmni1`) and re-running the manager tore down `clatd` and its
competing default route immediately, leaving the single native path
working cleanly.

Also tried, as a more structural fix: setting the internet context's oFono
`Protocol` property from `dual` to `ipv6` directly (matching what Android
itself requests on this carrier - T-Mobile's core network is IPv6-only
network-wide, and 464XLAT/CLAT is *why* it exists; Android has requested
IPv6-only on T-Mobile's default APN since 4.3 specifically so the carrier
never hands out a native IPv4 address to race against). This worked for
that one activation (no native IPv4 came up, single clean CLAT path) but
NetworkManager reasserts `dual` from its own stored connection profile on
the next reactivation - so as a persistence mechanism this needs to happen
in the NM connection profile or oFono provisioning config, not as a live
D-Bus property poke. Not done yet; the `clatd-bearer-manager` mutual-
exclusivity fix above is the one that's actually persistent right now.

### Second, and bigger: the underlying data call itself won't hold

Even with the above fixed, the phone kept losing general data entirely -
not a CLAT-specific symptom, everything (native IPv6 included) would go
dead for stretches. A reboot didn't fix it; an airplane-mode toggle
(`org.ofono.Modem SetProperty Online false` then `true`) sometimes helped
for a while and sometimes didn't. Passive observation (`journalctl -f -u
ofono`, no intervention) over several unattended minutes showed the
"reconnect storm" symptom this file already documents above (Making the
routing fixes persist / `clatd-percif-handler` concurrency section) still
happening, well after that fix landed:

```
Clearing active context
Activating context: 1
setting up data call
Clearing active context
Activating context: 1
setting up data call
```

...repeating every 1-3 seconds, continuously, for minutes at a stretch, with
no `Deactivating context` (a real, intentional teardown) in sight - just
`Clearing` immediately followed by re-`Activating`.

Patch `0004` (`ofono2mm-fix-reconnect-storm-on-context-active-bounce`,
already live in the deployed `/usr/lib/ofono2mm/ofono2mm/mm_bearer.py` -
confirmed by grepping for the `self.disconnecting` guard it adds) fixes a
*different* bug with the same-sounding name: `ofono2mm`'s own deliberate
`Active=False→True` bounce (e.g. to change `Protocol`, same as the live
D-Bus test above) being misread by its own unexpected-drop check and
racing a spurious reconnect against itself. That's confirmed fixed and
isn't what's causing this - the churn above happens with nothing on the
oFono2mm/NetworkManager side deliberately touching `Active` at all.

Root-caused it a layer deeper with full binder-plugin debug logging
(`ofonod --debug=*`, via a temporary `/etc/systemd/system/ofono.service.d/`
override - reverted after capturing, this isn't left enabled):

```
slot1 < [00000090] 146 setupDataCall_1_4
src/binder_data.c:binder_data_call_new_1_4() [status=0,retry=-1,cid=15102,
  active=2,type=1,ifname=ccmni2,...]
slot1 > [00000090] 155 setupDataCallResponse_1_4
src/binder_data.c:binder_data_call_setup_cb() slot1 new data call

  [~4 seconds later, unprompted]

slot1 > 58 dataCallListChanged_1_4
src/binder_data.c:binder_data_call_new_1_4() [status=6695,retry=-1,
  cid=15102,active=0,type=1,ifname=ccmni2,...]
src/binder_gprs_context.c:binder_gprs_context_set_disconnected() slot1
  ofono context 2 deactivated
Clearing active context
Activating context: 1    # (or 2 - both contexts observed hitting this independently)
```

Every cycle has the same shape: `setupDataCall_1_4` succeeds cleanly
(`status=0`), the call goes active, and a few seconds later the *modem*
sends an unsolicited `dataCallListChanged_1_4` reporting that same call
dead with `status=6695` - nothing on the Linux side asked for it to go
away. `6695` isn't a documented AOSP `RadioError`/`DataCallFailCause`
value (those top out in the low hundreds plus a narrow reserved
OEM-extension range); it lands outside all of that, in vendor-proprietary
territory MediaTek doesn't publish. Whichever client owns the context at
the time (oFono/NetworkManager for the internet APN, `mmsd` for MMS - both
independently observed hitting this) reacts by immediately requesting a
new data call, no backoff, so one radio-side hiccup becomes a permanent
1-3s failure loop instead of a single blip.

This is likely the actual trigger behind the reconnect-storm episode
already documented above, not a new independent problem. That section
diagnosed and fixed the *amplification* - concurrent `clatd-percif-handler`
instances racing each other's `ip -6 rule` setup during rapid interface
churn - but never identified what was making the interface churn rapidly
in the first place. An undocumented modem-side data call death every few
seconds, met with an immediate no-backoff reconnect, is exactly the kind
of event that would produce that churn.

Corroborating (not conclusive) evidence that this modem firmware
(`MOLY.NR15.R3.MP.V189`) has genuine exception-handling fragility at this
layer: [CVE-2025-20753](https://www.sentinelone.com/vulnerability-database/cve-2025-20753/),
a DoS in the MediaTek NR15 modem from an uncaught exception triggerable by
network-side conditions. Different specific mechanism, same firmware
family, same general class of problem (baseband dying/dropping state under
normal-looking network conditions, not intentional local action). Public
reports from other FLX1/FLX1s owners describe the same class of symptom
(5G data instability specifically in the US, unexplained), with no
indication FuriLabs has root-caused it yet.

**Status at this point: looked unresolved from the oFono side alone** -
`status=6695` is opaque without MediaTek's internal cause-code tables, and
from outside the container that's all there was to go on. See the reframe
immediately below, though - the vendor RIL's own logs turned out to say a
lot more than the binder-level trace did.

### REFRAME - this is very likely FuriOS's own container/network bridging, not vendor firmware

The `status=6695` framing above raised an obvious question: T-Mobile's
IPv6-only-plus-464XLAT network has been Android's default posture on this
carrier since 4.3, over a decade of real-world use on all kinds of
MediaTek-based Android phones. If this were a genuine baseband defect,
real T-Mobile Android customers on similar-generation MediaTek silicon
would be hitting it too - and there's no sign of that anywhere. That
pushes the likely cause up a layer, into something specific to how FuriOS
runs this modem rather than the modem itself.

The Android container hosting `mtkfusionrild` (the vendor RIL) turned out
to still be running and reachable (`sudo lxc-attach -n android -- ...`),
with a live `logd` and a dedicated `radio` log buffer holding real history
- including the exact time windows already captured from the oFono side
above (the container logs in UTC, the host in EDT/local time; +4h to
convert between the timestamps below and the ones above). Pulling
`logcat -b radio -d` and lining it up with the known `status=6695`
timestamps (`23:33:04`-`23:33:17` UTC = `19:33:04`-`19:33:17` EDT above)
shows the vendor RIL's own account of exactly the same events:

```
D NetUtils: failed to remove default route for ccmni2: No such process
E Atapi   : Can't execute the at command, ret = 8, cmd = (AT+EIF=15102, "ipadd", 2, "26:07:FB:90:9B:61:D4:F2:F4:77:79:54:43:47:96:8D/64", 0)
E Atapi   : Can't execute the at command, ret = 8, cmd = (AT+EIF=15102, "ipadd", 2, "26:07:FB:90:9B:61:D4:F2:F4:77:79:54:43:47:96:8D/64", 0)

  [~4s later]

E Atapi   : Can't execute the at command, ret = 8, cmd = (AT+EIF=15102, "ifst", "down", 0)
```

This isn't a one-off next to the mystery `6695` code - it's the dominant
signature in the whole buffer. Of 644 total `ret = ` occurrences in the
captured radio buffer, 643 are this exact `ret = 8` on an `AT+EIF ipadd`
call, and it shows up on every single data-call cycle checked, across both
the `status=6695` window and the earlier, independently-observed sustained
churn window (`23:26`-`23:28` UTC), on both the internet and MMS contexts,
across dozens of different call IDs as they climb (`5401`, `5502`, `5601`
... `15102`, `15203`, `15302`...).

**Working theory:** `mtkfusionrild` is trying to do its own internal
bookkeeping after a call comes up - pushing the assigned address to the
modem via `AT+EIF ipadd`, and separately trying to manage that interface's
default route itself via its own `NetUtils` helper (note: `lxc-info -n
android` shows the container has the exact same IPs as the host - `clat`'s
`192.0.0.1`/`192.0.0.2`, the hotspot's `10.42.0.1`, the USB link's
`10.15.19.82` - so this isn't a network-namespace-isolation wall, the
container shares the host's netns). On a real, non-containerized Android
device, the RIL is the *only* thing managing that interface's routing, so
this bookkeeping always succeeds. Here, `clatd-bearer-manager`/oFono/
NetworkManager are *also* independently adding and removing routes on
these same interfaces from the host side, uncoordinated with whatever the
RIL's own internal state thinks the routing table looks like. The
`NetUtils: ... No such process` line is consistent with that: `ESRCH`
("No such process") is the same errno the kernel's route netlink code
returns for "the route you're trying to delete doesn't currently exist" -
i.e. the RIL going to clean up a route it thinks it owns and finding it
already gone, changed, or never in the state it expected, because
something else already touched it. The RIL apparently treats repeated
failure of this internal bookkeeping as reason enough to tear the call
down and start over with a fresh call ID - which then fails the exact same
way, forever, since the actual cause (two independent, uncoordinated route
managers on the same interfaces) never goes away.

If this holds up, it reframes the whole thing from "wait on MediaTek" to
"FuriOS-fixable": the fix would live in how the container's vendor-RIL
network bookkeeping is reconciled with (or kept out of the way of) the
host-side oFono/NetworkManager/`clatd-bearer-manager` route management -
not in baseband firmware nobody but MediaTek can touch.

**Isolation test 1 - `clatd-bearer-manager` alone: ruled out.** Disabled
the dispatcher (`chmod -x /usr/lib/NetworkManager/dispatcher.d/50-clat-
bearer-manager`) so nothing of ours touched routes at all, then forced a
clean `Active` bounce on the context. It still churned exactly the same
way - `Active` flapping, interface bouncing between `ccmni2`/`ccmni3`, and
the isolated `logcat -b radio` capture over that window still showed 43
more `ret = 8` failures and 29 more `NetUtils ... No such process` errors.
Our own script isn't the (sole) other party in the race.

**Isolation test 2 - NetworkManager itself: confirmed.** `nmcli device set
/ril_0 managed no` doesn't actually detach an already-connected device at
runtime on this NM version (state stayed `connecting`, kept managing it
regardless) - real isolation needed a scoped drop-in and a full restart:

```
# /etc/NetworkManager/conf.d/99-unmanage-gsm.conf
[keyfile]
unmanaged-devices=type:gsm
```

(`type:gsm` matches only this one modem device - confirmed WiFi, the USB
tethering link, and everything else stayed fully managed and connected
through the `systemctl restart NetworkManager` this requires.) With `/ril_0`
fully unmanaged and `clatd-bearer-manager` back enabled, forced the context
active directly over D-Bus (bypassing NM, which is no longer involved at
all) and watched for 32s straight: **`Active: true`, same interface
(`ccmni2`), zero churn, for the entire window** - the longest unbroken
stretch of stability seen all night. The `logcat -b radio` capture for that
same window shows the `AT+EIF ipadd`/`ifst down` failure loop is
essentially gone: one stray leftover `ret = 8` right at the moment of
activation (a different subcommand, `"ra","no_ra_initial"`, not `ipadd` -
almost certainly residue from state predating the isolation, not a new
occurrence of the loop) and nothing after. Race theory confirmed.

**But this isn't a free fix - NM does two jobs, and unmanaging it kills
both.** Along with whatever's racing the RIL, NM is also the thing that
actually applies oFono's reported bearer config to the kernel: the
interface's IP address, its default route, and the resolver config in
`/etc/resolv.conf`. `clatd-bearer-manager` never needed to do any of that
itself - it only ever added the *NAT64-specific* routes on top of an
interface NM had already brought up. With NM unmanaging the device, none
of that base configuration happens at all: `ccmni2` came up with no global
address, no default route, and no DNS. Manually replicating oFono's
reported IPv6 address/route by hand (once, not racing anything) proved the
underlying connection really is both stable *and* usable when nothing's
stepping on it: real native IPv6 worked end-to-end - `curl` to an IP
literal got a real `301`, `ping -6` to `2606:4700:4700::1111` got real
replies at 44-65ms, sustained. That's the first unambiguous, fully-working,
stable data connection of the whole night. (IPv4 via CLAT was still dead
even in this state - `ping -4 1.1.1.1` still 100% loss - which looks like
the separate, already-noted CLAT-translator issue from earlier in this
file, not this bug; not chased further tonight.) DNS needs its own
replacement too, since systemd-resolved had nothing to point at with NM
out of the picture (`Could not resolve host` on every hostname lookup
until testing switched to IP literals).

Cleaned up after: removed the manual address/route, deleted the
`99-unmanage-gsm.conf` override, restarted `NetworkManager`, confirmed
`/ril_0` came back to normal managed state. This was a scoped experiment,
not a deployed change - the phone is back to its normal (churny)
configuration.

**Status: root cause confirmed, real fix is now well-scoped.** Something
in NetworkManager's own GSM device management races the vendor RIL's
internal `AT+EIF` bookkeeping and is the dominant cause of the context
churn chased through this whole section - confirmed by directly removing
it and watching the churn stop. The practical fix isn't "unmanage the GSM
device" as-is, since that also removes the real IP/route/DNS
configuration NM was providing correctly. Two realistic shapes for an
actual fix: (a) find the *specific* NM action that's racing the RIL (a
narrower target than "all of NM's GSM handling") and stop only that, or
(b) keep the device unmanaged permanently and extend `clatd-bearer-manager`
to take over full base bearer configuration (address/route/DNS) as well as
the NAT64-specific pieces it already owns - a real scope increase for that
tool, but everything needed to do it (oFono's reported `Settings`/
`IPv6.Settings`) is already being read from the same D-Bus properties it
already queries. Either way, this is now something fixable in FuriOS's own
stack, not a vendor-firmware dead end - worth reporting upstream with this
trace regardless, given FuriLabs' limited US-based resourcing for
carrier-specific issues like this one.

### Following up option (b): extended `clatd-bearer-manager`, then found why it's not deployable as-is

Implemented (b) from above in the `clatd` fork: `clatd-bearer-manager` now
reads the full `Settings`/`IPv6.Settings` oFono already negotiated (not
just `Interface`/DNS servers) and applies the address, default route, and
resolver config itself (`ip addr replace`, `ip route replace`, `resolvectl
dns`/`domain`), for both the cellular and MMS bearers.

First deployment (address/route/DNS applied unconditionally on every
invocation) didn't help - churn continued unchanged, because the
dispatcher re-runs `clatd-bearer-manager` on *any* interface event
system-wide, and re-touching already-correct addresses/routes on every
redundant invocation turned out to race the RIL exactly the way
NetworkManager did. Added a settle guard: check current kernel/systemd
state first, skip anything already correct. Verified the guard itself
works - 5 back-to-back manual runs produced zero clatd restarts and zero
`AT+EIF`/`NetUtils` activity in the radio log. With the guard in place and
NetworkManager still fully unmanaging `/ril_0`, a 3-minute unattended
window showed at most one isolated event, versus 40+ in the original
baseline - real native IPv6 confirmed working throughout.

**Real-world testing (not the synthetic curl/ping checks used above)
caught what the isolation testing missed**: with `/ril_0` unmanaged,
`nmcli general status` showed `connected (local only)` / `limited` /
`PrimaryConnection: none` - NetworkManager had no idea an internet
connection existed at all, even though the underlying data path worked
fine. A Facebook PWA reported no internet outright. NM's connectivity
state is what Phosh's status indicator, `xdg-desktop-portal`'s
NetworkMonitor, and `navigator.onLine` for GTK/WebKit-based apps all read
from - unmanaging the device to stop it fighting the RIL also makes the
entire OS blind to the connection that fix produces. Not deployable as
built. Reverted immediately (`unmanaged-devices` override removed, NM
restarted) to restore real usability; confirmed `PrimaryConnection` and
`full` connectivity came back correctly. The `clatd-bearer-manager`
extension (full bearer config + settle guard) itself is harmless and still
in the fork - with NM back to normal management it's mostly redundant
(NM already did the job, the guard just confirms and skips) but not
actively wrong.

### Following up option (a): traced the actual reconnect trigger, patched it, and it didn't work either

`ofono-binder-plugin` has a local build tree already checked out on this
device (`/home/furios/build/ofono-binder-plugin`, git branch `forky`,
with existing uncommitted local work and `+local1`/`+local2` package
history predating tonight - confirms this exact package has already seen
hands-on debugging before). Reading the real source clarified something
the `status=6695` framing got slightly wrong: `AT+EIF` is sent by the
closed-source vendor RIL (`mtkfusionrild`, inside the Android container),
not by `ofono-binder-plugin` - the plugin only reacts to what the RIL
reports via `dataCallListChanged_1_4`
(`binder_gprs_context_call_list_changed()` in `src/binder_gprs_context.c`,
which calls `binder_gprs_context_set_disconnected()` -> `ofono_error
("Clearing active context")` unconditionally, no retry, the instant the
RIL reports the call inactive). There's no `AT+EIF` retry to add at this
layer - it isn't ours to retry.

The actual *reconnect* decision - what fires immediately after oFono
reports the drop - lives one layer up, in `ofono2mm`'s
`MMBearerInterface.ofono_context_changed()` (`mm_bearer.py`): an
unexpected `Active: False` (not self-inflicted - see patch `0004` above,
confirmed still a different, already-fixed bug) immediately fires
`network_manager_set_apn(force=True)`, zero delay. Patched a
`RECONNECT_BACKOFF_SECONDS = 5` wait in front of that call via a small
wrapper coroutine (`reconnect_after_backoff()`), preserving the existing
cancellation semantics (`cancel_reconnect_task()` still cleanly interrupts
the sleep). Deployed by replacing the installed
`/usr/lib/ofono2mm/ofono2mm/mm_bearer.py` directly (backed up first) and
restarting `ModemManager.service`, which runs `ofono2mm` in its place.
Confirmed live via `ofono2mm -v`: connectivity (`PrimaryConnection`,
`full`) stayed intact throughout, unlike the NM approach, since this
never touches NM's own device management at all.

The backoff itself worked exactly as designed - every single drop/
reconnect cycle showed a clean ~5.0s gap between `Active` going `False`
and `network_manager_set_apn` firing:

```
21:14:40.367  Active -> False
21:14:45.371  network_manager_set_apn: Generating Network Manager connection   (5.004s later)
21:14:46.381  Active -> True
21:14:48.246  Active -> False   (only ~2s of uptime)
21:14:53.249  network_manager_set_apn: Generating Network Manager connection   (5.003s later)
```

**But it didn't fix anything.** 64 drops in the same ~10-minute window
(vs. 63 reconnects), and the radio log for that exact window still showed
250 fresh `AT+EIF ipadd`/`ret = 8` failures - the same signature,
happening just as often. The connection sometimes stayed up only ~2
seconds after a backoff-paced reconnect before dropping again. That's a
real, informative negative result: if "retried too soon, landed in the
RIL's leftover bookkeeping window" were the actual mechanism, spacing
reconnects 5 full seconds apart should have avoided it. It didn't - the
failure recurs on essentially *every* fresh call setup, not selectively on
ones that follow too closely behind a previous failure. The "instant
retry races the RIL" theory this fix was built on is likely wrong, or at
best a minor contributing factor rather than the main one.

This also means the earlier NetworkManager-unmanaged test's apparent
success (32s, then 3 minutes, both clean) needs to be held more loosely
than it was at the time. Tonight also produced a 10+ minute fully quiet
stretch under completely normal, unmodified NM management, with nothing
touched - so a clean multi-minute window on its own isn't strong evidence
of anything specific being fixed; this connection appears to have
genuinely variable, possibly stochastic periods of stability regardless of
what's managing it.

Reverted cleanly: `mm_bearer.py` restored from backup, verbose-logging
override removed, `ModemManager.service` restarted fresh. Connectivity
went back to fluctuating between `full` and `limited` on its own shortly
after - consistent with genuine unmodified baseline behavior, not
anything tonight's testing had been suppressing.

**Status: back to open, with two hypotheses now ruled out by direct
evidence rather than assumption.** What's left standing from tonight:
the diagnostic trace itself (the decoded `AT+EIF`/`status=6695` binder-
level correlation) - still real, still reproducible, still worth reporting
upstream. What's ruled out: external route/address churn as the sole
cause (disproven by the backoff test continuing to show identical
`AT+EIF` failures with proper spacing) and "manage it ourselves instead of
NM" as a viable fix (works but breaks connectivity awareness, a worse
trade than the original bug). Genuinely open questions for next time:
whether `AT+EIF ipadd` failing is itself the proximate cause of the
teardown or just a symptom logged alongside the real one; whether signal
conditions/cell handovers correlate with the drop timing better than
anything software-side does; and whether the two changes that *did* ship
tonight (the clatd-gsm routing fix, the CLAT/native-IPv4 exclusivity fix)
are sufficient on their own if this bug's real-world frequency turns out
to be lower than tonight's heavily-instrumented session made it look.

## The vendor RIL formats IPv6 addresses wrongly for `AT+EIF` (real bug, NOT the churn)

**Correction.** An earlier version of this section claimed this bug was the
cause of the churn and cited a 98.9% uptime figure. Both were wrong - see
"What this does not explain" below. The formatting bug is real and the patch
fixes it, but the churn is a separate, still-open problem.

**`mtkfusionrild` registers each data call's IPv6 address with the modem as 16
colon-separated hex bytes. `MOLY.NR15.R3.MP.V189` rejects that form and requires
RFC 4291 notation.** The RIL treats the failure as fatal, tears the call down
(`AT+EIF ... "ifst","down"`) and builds a new one, which is the PDN rebuild every
5-20 seconds and the fresh /64 each time.

### Reproduction

oFono's `org.ofono.FuriLabs.AT.SendCommand` reaches the same AT transport the
RIL uses - probes sent through it show up in the RIL's own `Atapi` log - so the
RIL's exact command can be replayed with only the formatting changed. Take a
*live* cid from `logcat -b radio`:

```sh
dbus-send --system --print-reply --dest=org.ofono /ril_0 \
  org.ofono.FuriLabs.AT.SendCommand string:'AT+EIF=<cid>, "ipadd", 2, "<addr>", 0
'
```

| address argument | result |
|---|---|
| `2607:fb91:22e2:81a8:99a:9139:e12:18ef/64` (RFC 4291) | `OK` |
| `26:07:FB:91:22:E2:81:A8:09:9A:91:39:0E:12:18:EF/64` (what the RIL sends) | `+CME ERROR: 5634` |

Same cid, same address. Reproduced on three independent live cids. Four traps
worth knowing, each of which produces a convincing false negative:

- The `/64` suffix is required; without it even correct notation returns 5634.
- **A stale cid returns 5634 for any format.** cids turn over every few seconds,
  so grab one immediately before testing.
- A nonexistent cid returns **5636**, distinct from 5634 - the modem accepts the
  context reference and still refuses the operation.
- `AT+EIF=?` and `AT+EIF?` return `+CME ERROR: unknown`, but the set form is
  supported. A nonsense command (`AT+EZZZZQ=1`) also returns "unknown", so that
  reply does not mean the command is missing.

### Why an out-of-band shim cannot fix it

The obvious workaround - watch the log and re-issue the command correctly on the
same cid, inside the ~700ms before the RIL gives up - was written and does work:
18 successful registrations in 90 seconds, with the RIL's second attempt then
returning 5634 because the address is already registered.

**Churn was unchanged: 31 drops/90s with the shim against 35 without.** The RIL
decides from its own AT return code, not from modem state. The command itself
has to succeed, which means patching the RIL.

### The fix

The blob is stripped but keeps 10,136 dynamic symbols plus a `.gnu_debugdata`
MiniDebugInfo section with 2,033 more, so it disassembles cleanly with
`aarch64-linux-gnu-objdump`. The formatting is hardcoded in `netagent_io_send`,
selected only by address family - there is no property or runtime branch:

```c
if (family == 2)                     // IPv6
    for (i = 0; i <= 15; i++)
        snprintf(..., i == 0 ? "%02X" : ":%02X", addr[i]);
```

`vendor-ril/patch-mtk-ril-eif.py` flips the separator condition so one is emitted
before *even* indices, pairing the bytes into RFC 4291 full-form. The modem
accepts that form (verified `OK` on a fresh cid before patching anything):

```
0x44f668:  cbnz w8, 0x44f6a4  (350001e8)  ->  cbz  w8, 0x44f670     (34000048)
0x44f66c:  b    0x44f670      (14000001)  ->  tbz  w8, #0, 0x44f6a4 (360001c8)
```

`0x44f66c` is a redundant branch to the next instruction, so nothing has to be
relocated and the file size is unchanged. The script verifies the source hash
and both instruction words before writing, and refuses unrecognized builds.

### Applying it

`/vendor` is already an overlay, and FuriOS ships eight shadowed blobs in it via
`adaptation-radon-configs`/`furios-quirks-api32`:

```
lowerdir=/usr/lib/droid-vendor-overlay:/var/lib/lxc/android/rootfs/vendor
```

So the read-only, verity-backed vendor partition is never touched:

```sh
# on the device, extract the stock library from the container
sudo lxc-attach -n android -- cat /vendor/lib64/libmtk-ril.so > /tmp/libmtk-ril.so

python3 vendor-ril/patch-mtk-ril-eif.py /tmp/libmtk-ril.so /tmp/libmtk-ril-patched.so
sudo install -m644 -o root -g root /tmp/libmtk-ril-patched.so \
  /usr/lib/droid-vendor-overlay/lib64/libmtk-ril.so

# overlayfs does not pick up lowerdir changes while mounted
sudo systemd-run --on-active=3 systemctl reboot
```

Reverting is `sudo rm /usr/lib/droid-vendor-overlay/lib64/libmtk-ril.so` and a
reboot. Stock sha256 `4902322dbe639878...`, patched `42369d2ca10eaa3e...`.

### Verifying it worked

```sh
# Atapi only logs failures, so these should return nothing once patched:
sudo lxc-attach -n android -- /system/bin/logcat -b radio -d | grep 'EIF.*ipadd'
```

`AT+EIF ipadd` failures go from ~100% to zero. That part is confirmed.

### What this does not explain

**The patch does not fix the data instability.** Two independent tests:

- The shim above achieved 18 successful registrations in 90 seconds with churn
  unchanged (31 drops/90s against 35 without).
- With the patch reverted, a data call whose `ipadd` failed **held for a full
  10 minutes with zero teardowns**.

So the modem tolerates the failed registration. The bug is worth fixing on its
own merits - it is plainly wrong and it floods the radio log - but it is not
the stability problem.

An earlier draft credited it with taking uptime from 75-79% to 98.9%. That
comparison was invalid: deploying the patch requires a reboot, and the
connection is stable for a while after *any* reboot. See "the churn degrades
with uptime" below.

### The churn: modem kills healthy calls unsolicited, and it degrades with uptime

A 10-minute binder capture (`ofonod -d '*'`, watchdog paused, 120s settle so the
ofono restart is outside the sample):

```
host->RIL  setupDataCall       : 163
host->RIL  deactivateDataCall  :   0      <- oFono never asks, not once
RIL->host  dataCallListChanged : 325
status=6695                    : 322      <- matches the teardown count exactly
```

Every teardown is the RIL reporting, unsolicited, that a call it just set up
successfully is dead:

```
dataCallListChanged_1_4
  status=6695, cid=50800, active=0, ifname=ccmni0
  Clearing active context / Activating context: 1
slot1 < setupDataCall_1_4
  status=0, cid=50902, active=2, ifname=ccmni2      <- new call is fine
```

And it tracks uptime rather than anything we control:

| | teardowns / 600s |
|---|---|
| ~3-13 min after reboot | **0** |
| ~2.5 h uptime | **139** (one every 4.3s) |

Both on the same device and carrier within ~30 minutes of each other. Something
accumulates - cids climb monotonically, `ccmni` names rotate across ~20
interfaces, and neither has been investigated. This is the open problem.

**Never compare two windows separated by a reboot.** That mistake is what
produced the retracted 98.9% claim.

### How the carrier was ruled out

A Galaxy S25 Ultra on the same SIM, tower and APN, Wi-Fi disabled so it was
genuinely on cellular, held **one** prefix across 24 samples over 4 minutes -
the identical address including the interface identifier - against this device's
14 in the same window, from the same carrier prefix pool. It runs a Qualcomm RIL
that never issues `AT+EIF`.

The same comparison also confirmed the CLAT architecture difference: its
`rmnet_data7` carries `192.0.0.8/27` *and* a global IPv6 on one interface -
modem-offloaded 464XLAT, no tun device, no forwarding step.

## CLAT: this carrier drops translated packets below hop limit 64

Independent of the above, and the reason IPv4-over-CLAT never worked here.

TAYGA copies the IPv4 TTL into the IPv6 hop limit and decrements on translation,
so CLAT traffic leaves at 62 for a default TTL of 64 - lower still for anything
forwarded, such as a hotspot client. This carrier silently drops translated
packets below hop limit 64. Native traffic is unaffected because the carrier's
RA advertises `hop limit 255`.

Measured, `curl -4` to 1.1.1.1 through CLAT, 5 probes each:

| hop limit | 60 | 62 | 63 | **64** | **65** | 254 | 255 |
|---|---|---|---|---|---|---|---|
| success | 0/5 | 0/5 | 0/5 | **5/5** | **5/5** | 0/5 | ok |

The NAT64 is ~13 hops away (replies arrive at hop limit 51), so 62 reaches it
comfortably - this is a policy drop, not TTL expiry. It is also scoped to the
NAT64 path: native IPv6 forced to hop limit 62 succeeded 4/4. `254` fails
reproducibly and is unexplained; `255` matches what the phone already sends.

The fix normalizes hop limit on egress toward the PLAT prefix, which matters
because it also covers **forwarded hotspot-client traffic** that arrives already
decremented - `net.ipv4.ip_default_ttl` would only fix locally-generated packets.
Verified with a client-traffic proxy (`ip_default_ttl=5`): 5/5 with the rule,
0/3 without. IPv4 through CLAT went from 0% to 10/10 and the Wi-Fi hotspot works.

The implementation belongs in `clatd-bearer-manager` in `FuriLabs/clatd-gsm`,
not here, and is not upstream yet - own nftables table (clatd rebuilds its own on every start and would drop a
chain added to it), check-before-write so redundant dispatcher invocations do not
re-touch state, and atomic table replacement.

Note this also makes tethered traffic indistinguishable from first-party traffic
on the NAT64 path. That is unavoidable - after translation and hotspot masquerade
the two are identical - but worth stating plainly in anything user-facing.

## MMS over Wi-Fi: the NAT64 prefix was only routed as a side effect

Every MMS test in this file up to this point ran either over USB-only access or
with Wi-Fi switched off - never with Wi-Fi genuinely connected and preferred,
which is the normal case for most users. Tested that way, MMS failed
reproducibly: `mmsd` resolved the MMSC to a fresh DNS64-synthesized address
correctly via the cellular resolver, but the route to that address went out
`wlan0`.

Same class as the original PLAT-discovery bug documented above - Wi-Fi silently
winning routes meant for cellular-only destinations - just hitting `mmsd`'s
traffic instead of `clatd`'s.

The cause was in `manage_cellular()`: the NAT64 prefix only ever got routed via
cellular as a *side effect* of correcting clatd's self-selected address, so it
was skipped entirely whenever clatd picked correctly on the first try. That is
the common case now that the DNS64-resolver routes are fixed, which is why this
survived so long undetected.

The fix pulls prefix-routing into its own unconditional step
(`ensure_nat64_prefix_routes()`) and additionally routes the RFC 6052 well-known
prefix `64:ff9b::/96`, since `systemd-resolved`'s own local DNS64 stub
synthesizes against that fixed prefix independently of whatever the carrier's
resolver uses. Verified live with Wi-Fi connected and preferred: MMS send and
receive both confirmed working against a previously reproducible failure.

This lives in `clatd-bearer-manager` in `FuriLabs/clatd-gsm`, not here - merged
upstream as PR #1.

## `ofono2mm`: swallowed activation failures produce an NM retry storm

Patch `0012`. `mm_bearer.py::doConnect()` wrapped oFono's `Active=True` in
`asyncio.wait_for(..., timeout=5.0)` and then swallowed every exception whose
text did not contain `"GPRS"`. A failed or slow activation therefore returned
*successfully*, so `Simple.Connect()` handed NetworkManager a bearer whose
`Interface` was still `""`. libmm-glib maps `""` to NULL, so
`nm_modem_set_data_port()` fails with **"missing data port"**, the activation
goes `config-failed`, and NM re-auto-activates immediately - roughly four times
per second.

Also fixed in the same path:

- 5s is below this modem's real setup time; raised to 30s.
- `active_connect` was not decremented on the failure path, so one failed
  activation wedged every later `Connect()` for that bearer.
- `Simple.Connect()` fell back to `Bearer/0` unconditionally on any exception,
  handing back a bearer that might have no interface at all.
- `mm_modem.py` registered `Ports` with port type `0`, outside `MMModemPortType`
  (UNKNOWN=1, NET=2, AT=3) - which is why `mmcli` printed
  `ports: /ril_0 ((null))`. Cosmetic; NM reads the bearer's `Interface`.

NM's retry rate dropped from ~4/second to one per ~5.5s, and the real underlying
error (`DBusError('Operation failed')` from oFono) became visible instead of
being hidden.

## `routectld`: every MMS send fails on a single-APN carrier

Patch `0013`. `_get_mms_interface()` tested for key *presence*:

```python
if "Settings" in properties:
    return properties["Settings"]["Interface"]
```

oFono publishes `Settings`/`IPv6.Settings` for every context but leaves them
**empty** until activation. When MMS shares its APN with the internet context the
MMS context is never activated separately - `mmsd` detects this itself and logs
*"Internet and MMS contexts use the same APN, no activation needed"* - so
`Settings` is present but empty and the lookup raises `KeyError`.

`handle_client` then swallowed the exception and closed the connection without
replying, which to the client is indistinguishable from a hang: `mmsd` logs
`Route daemon closed the connection without a response` and retries forever.
Because `routectld` is not run verbose, a hard `KeyError` produced no log output
anywhere.

The patch looks for `Interface` *inside* the settings dicts, falls back to the
internet bearer when the MMS context has none, and always sends a response so a
failure is reported rather than looking like a hang. With it applied the direct
protocol test returns `{"ok": true}` and MMS send and receive were both confirmed
(`Response status: 200` in each direction).

## NetworkManager keeps a stale modem proxy across a ModemManager restart

Not patched here, but worth knowing when debugging this stack. After restarting
`ModemManager`/`ofono2mm`, NM logs:

```
modem-manager: ModemManager now available
modem-manager: modem with path /org/freedesktop/ModemManager1/Modem/0 already exists, ignoring
```

and then sits in `connecting (prepare)` indefinitely, never calling
`Simple.Connect()` - it is holding a proxy to the dead instance. `systemctl
restart NetworkManager` clears it. This is the same signature as the "NM stuck in
prepare, only Disconnect calls, never Connect" behaviour recorded earlier in this
file, and it also explains Settings showing an empty APN list after a restart.

## Measuring this stack

Two methodology notes that cost a lot of time to learn.

**Drop counts are misleading; measure fraction-of-time-connected.** A reading of
"0 drops in 90 seconds" twice turned out to mean the bearer was dead and no
longer retrying, not that it was stable. `bearer-watchdog` samples every 10s -
default-route interface, global address, and a real TCP probe - and forces a
reconnect after two consecutive failures with a cooldown, logging to CSV so arms
can be compared over tens of minutes.

**This modem is destabilized by intervention.** Repeated manual reconnects,
daemon restarts and forced activations reliably produced a terminal "no address,
no retry" state that did not occur once in ~90 minutes of unattended observation.
Several early conclusions here were confounded by exactly that. Measure passively.

Hypotheses ruled out with direct evidence, recorded so they are not
re-investigated:

| Hypothesis | Evidence against |
|---|---|
| Carrier-side PDN policy | S25 on the same SIM/tower/APN holds one prefix indefinitely |
| APN configuration | `fast.t-mobile.com`, `mobilenet` and `wholesale` all churn identically |
| RAT | LTE churns at least as fast as 5G NR |
| NetworkManager racing the RIL | A 5s reconnect backoff paced retries exactly as designed and left `AT+EIF` failure rates unchanged |
| Wi-Fi hotspot / IWLAN interaction | 78.8% uptime with hotspot up vs 74.7% down |
| Screen state / modem power saving | 78.1% screen-on vs 78.8% screen-off; `handleSendDeviceStateRequest` toggles do not align with drops |
| Carrier NAT64 broken | Direct IPv6 to the PLAT prefix returns real HTTP responses in ~0.2s |
