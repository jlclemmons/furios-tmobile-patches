#!/usr/bin/env python3
"""
Patch libmtk-ril.so so it formats IPv6 addresses the way the modem expects.

The RIL registers each data call's IPv6 address with the modem via
AT+EIF ipadd, formatted as 16 colon-separated hex bytes. MOLY.NR15.R3.MP.V189
rejects that with CME 5634 and requires RFC 4291 notation. The RIL treats the
failure as fatal, tears the call down and builds a new one, which is why the
PDN is rebuilt every few seconds and takes a fresh /64 each time.

The formatting is hardcoded in netagent_io_send, selected only by address
family - there is no property or runtime branch to change it:

    if (family == 2)                     // IPv6
        for (i = 0; i <= 15; i++)
            snprintf(..., i == 0 ? "%02X" : ":%02X", addr[i]);

This flips the separator condition so one is emitted before *even* indices
rather than every index, pairing the bytes into RFC 4291 full-form:

    26:07:FB:91:22:E2:81:A8:...   ->   2607:FB91:22E2:81A8:...

The instruction at 0x44f66c is a redundant branch to the next instruction, so
the second half of the fix costs nothing and no code has to be relocated. The
file size is unchanged, which keeps the ELF layout valid.

Deploy the result to /usr/lib/droid-vendor-overlay/lib64/libmtk-ril.so and
reboot; see README. This is keyed to one specific build - it refuses to run if
the bytes it expects are not there.
"""

import argparse
import hashlib
import struct
import sys

KNOWN_INPUT_SHA256 = (
    "4902322dbe6398782fc7dfdde163f4386a43f4b010f0d5e85bc8d7d83f1f8a47"
)

# file offset == virtual address for .text in this object
PATCH = {
    # cbnz w8, 0x44f6a4   ->   cbz w8, 0x44f670
    #   index 0 takes the no-separator path
    0x44F668: (0x350001E8, 0x34000048),
    # b 0x44f670          ->   tbz w8, #0, 0x44f6a4
    #   even index takes the separator path, odd falls through without one
    0x44F66C: (0x14000001, 0x360001C8),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="stock /vendor/lib64/libmtk-ril.so")
    parser.add_argument("dest", help="where to write the patched library")
    parser.add_argument(
        "--force", action="store_true",
        help="apply even if the source hash is not the known build",
    )
    args = parser.parse_args()

    blob = bytearray(open(args.source, "rb").read())

    digest = hashlib.sha256(blob).hexdigest()
    if digest != KNOWN_INPUT_SHA256:
        print(f"source sha256 {digest}\nexpected       {KNOWN_INPUT_SHA256}",
              file=sys.stderr)
        if not args.force:
            print("refusing to patch an unrecognized build; offsets are "
                  "specific to this one. Re-derive them before using --force.",
                  file=sys.stderr)
            return 1

    for offset, (expected, replacement) in PATCH.items():
        found = struct.unpack_from("<I", blob, offset)[0]
        if found != expected:
            print(f"{offset:#x}: expected {expected:#010x}, found {found:#010x}"
                  " - aborting", file=sys.stderr)
            return 1

        struct.pack_into("<I", blob, offset, replacement)
        print(f"{offset:#x}: {expected:#010x} -> {replacement:#010x}")

    open(args.dest, "wb").write(blob)
    print(f"\nwrote {args.dest}")
    print(f"sha256 {hashlib.sha256(blob).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
