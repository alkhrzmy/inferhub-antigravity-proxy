#!/usr/bin/env python3
"""Patch a local Antigravity.app copy to route Gemini API traffic through the local InferHub proxy.

What it changes (same-length 33-byte replacement, no app binaries are modified in place in /Applications):
  1. Contents/Resources/app.asar          dist/lsDefaults.js: LS_API_SERVER_URL -> https://ih-proxy.localhost.localdomain.in
     (also updates the file's asar integrity SHA-256 in the asar header)
  2. Contents/Resources/bin/language_server   all occurrences of generativelanguage.googleapis.com
  3. Ad-hoc re-signs language_server + the outer app bundle so macOS Gatekeeper accepts the edited copy.

The untouched original is saved to ~/antigravity_original.app (used for reverting to stock Antigravity),
and the patched copy is written to ~/antigravity_patched/Antigravity.app.
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

OLD_HOST = b"generativelanguage.googleapis.com"
NEW_HOST = b"ih-proxy.localhost.localdomain.in"
assert len(OLD_HOST) == len(NEW_HOST) == 33

ASAR_REL = Path("Contents/Resources/app.asar")
LS_REL = Path("Contents/Resources/bin/language_server")


def run(cmd):
    print("+ " + " ".join(str(x) for x in cmd), flush=True)
    subprocess.run([str(x) for x in cmd], check=True)


def ditto_copy(src: Path, dst: Path):
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    run(["ditto", str(src), str(dst)])


def host_count(path: Path, needle: bytes) -> int:
    if not path.is_file():
        return 0
    return path.read_bytes().count(needle)


def app_counts(app: Path):
    return host_count(app / ASAR_REL, OLD_HOST), host_count(app / LS_REL, OLD_HOST)


def _find_json_end(buf, start):
    """Return end index of the JSON object starting at buf[start] (brace matching)."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(buf)):
        c = buf[i]
        if in_str:
            if esc:
                esc = False
            elif c == 0x5C:  # backslash
                esc = True
            elif c == 0x22:  # quote
                in_str = False
        else:
            if c == 0x22:
                in_str = True
            elif c in (0x7B, 0x5B):  # { [
                depth += 1
            elif c in (0x7D, 0x5D):  # } ]
                depth -= 1
                if depth == 0:
                    return i + 1
    raise ValueError("unterminated asar header")


def patch_asar(path: Path) -> int:
    """Byte-replace OLD_HOST in embedded files and update per-file asar integrity hashes."""
    data = bytearray(path.read_bytes())
    idx = data.find(b'{"files"')
    if idx < 0:
        raise ValueError(f"{path}: asar header not found")
    json_end = _find_json_end(data, idx)
    header_json = json.loads(bytes(data[idx:json_end]).decode("utf-8"))
    json_len = json_end - idx
    data_start = idx + ((json_len + 3) // 4) * 4

    def walk(files, prefix=""):
        for name, ent in (files or {}).items():
            full = prefix + name
            if "files" in ent:
                yield from walk(ent["files"], full + "/")
            else:
                yield full, ent

    changed = 0
    header_bytes = bytes(data[idx:json_end])
    for rel, ent in walk(header_json.get("files", {})):
        if ent.get("unpacked") or ent.get("link") or "offset" not in ent or "size" not in ent:
            continue
        off = data_start + int(ent["offset"])
        size = int(ent["size"])
        content = bytes(data[off:off + size])
        if OLD_HOST not in content:
            continue
        count = content.count(OLD_HOST)
        new_content = content.replace(OLD_HOST, NEW_HOST)
        if len(new_content) != len(content):
            raise ValueError("internal error: hostname replacement changed file size")
        data[off:off + size] = new_content

        integ = ent.get("integrity")
        if isinstance(integ, dict) and integ.get("hash"):
            blocks = integ.get("blocks") or []
            if blocks and (len(blocks) != 1 or blocks[0] != integ["hash"]):
                raise ValueError(
                    f"{rel}: multi-block asar integrity is not supported by this patcher"
                )
            old_hash = integ["hash"].encode()
            new_hash = hashlib.sha256(new_content).hexdigest().encode()
            if header_bytes.count(old_hash) == 0:
                raise ValueError(f"{rel}: integrity hash not found in asar header")
            header_bytes = header_bytes.replace(old_hash, new_hash)
        changed += 1
        print(f"  asar: patched {rel} ({count} hostname occurrence(s), size {size})")

    if changed == 0:
        raise ValueError("no file containing the old hostname was found in app.asar")
    if len(header_bytes) != json_len:
        raise ValueError("internal error: asar header length changed")
    data[idx:json_end] = header_bytes

    # sanity check: header still parses and changed entries have valid integrity
    parsed = json.loads(bytes(data[idx:json_end]).decode("utf-8"))
    for rel, ent in walk(parsed.get("files", {})):
        if not ent.get("integrity") or "offset" not in ent:
            continue
        off = data_start + int(ent["offset"])
        size = int(ent["size"])
        content = bytes(data[off:off + size])
        if OLD_HOST in content:
            raise ValueError(f"{rel}: old hostname still present after patch")
        integ = ent["integrity"]
        if integ.get("blocks") and len(integ["blocks"]) == 1:
            if hashlib.sha256(content).hexdigest() != integ["hash"]:
                raise ValueError(f"{rel}: integrity mismatch after patch")
    path.write_bytes(data)
    return changed


def patch_language_server(path: Path) -> int:
    data = path.read_bytes()
    count = data.count(OLD_HOST)
    if count == 0:
        raise ValueError("no hostname occurrences found in language_server")
    new_data = data.replace(OLD_HOST, NEW_HOST)
    if len(new_data) != len(data):
        raise ValueError("internal error: language_server size changed")
    path.write_bytes(new_data)
    print(f"  language_server: patched {count} hostname occurrence(s)")
    return count


def main():
    home = Path.home()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", default="/Applications/Antigravity.app",
                    help="stock Antigravity.app (default: /Applications/Antigravity.app)")
    ap.add_argument("--backup", default=str(home / "antigravity_original.app"),
                    help="untouched backup path (default: ~/antigravity_original.app)")
    ap.add_argument("--patched", default=str(home / "antigravity_patched" / "Antigravity.app"),
                    help="output patched app (default: ~/antigravity_patched/Antigravity.app)")
    args = ap.parse_args()

    if sys.platform != "darwin":
        sys.exit("This patcher only supports macOS.")
    source = Path(args.source).expanduser()
    backup = Path(args.backup).expanduser()
    patched = Path(args.patched).expanduser()

    if not (source / "Contents/Info.plist").is_file():
        sys.exit(f"Not an app bundle: {source}")

    src_counts = app_counts(source)
    bak_counts = app_counts(backup) if backup.exists() else (0, 0)
    print(f"source {source}: old-hostname counts app.asar={src_counts[0]} language_server={src_counts[1]}")
    if backup.exists():
        print(f"backup {backup}: old-hostname counts app.asar={bak_counts[0]} language_server={bak_counts[1]}")

    if src_counts[0] > 0 and src_counts[1] > 0:
        # Source is stock: refresh the backup (unless source is the backup itself).
        if source.resolve() != backup.resolve():
            print(f"Saving stock backup -> {backup}")
            ditto_copy(source, backup)
        patch_from = source
    elif bak_counts[0] > 0 and bak_counts[1] > 0:
        print(f"Source already patched; using stock backup as patch base: {backup}")
        patch_from = backup
    else:
        sys.exit("Could not find a stock Antigravity.app (source is patched and no valid backup exists).\n"
                 "Reinstall stock Antigravity from the official installer, then re-run this script.")

    print(f"Copying {patch_from} -> {patched}")
    ditto_copy(patch_from, patched)

    print("Patching app.asar ...")
    patch_asar(patched / ASAR_REL)
    print("Patching language_server ...")
    patch_language_server(patched / LS_REL)

    print("Ad-hoc re-signing ...")
    run(["xattr", "-cr", str(patched)])
    run(["codesign", "--force", "--sign", "-", str(patched / LS_REL)])
    run(["codesign", "--force", "--deep", "--sign", "-", str(patched)])
    run(["codesign", "--verify", "--verbose=2", str(patched)])

    print()
    print("Patched app ready:", patched)
    print("Backup (stock):", backup)
    print()
    print("Next steps:")
    print("  1. Quit Antigravity completely.")
    print("  2. Swap the patched app into /Applications:")
    print(f"       sudo rm -rf /Applications/Antigravity.app")
    print(f"       sudo ditto {patched} /Applications/Antigravity.app")
    print("       sudo xattr -cr /Applications/Antigravity.app")
    print("  3. Open Antigravity -> Settings -> Models -> enable \"Using your Gemini API key\"")
    print("     and paste your InferHub key. Keep the same key in ~/.inferhub-proxy/key.txt.")


if __name__ == "__main__":
    main()
