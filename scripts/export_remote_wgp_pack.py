"""Exports the minimal self-contained PC 2 Remote Wan2GP worker bundle (.zip or folder)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from work.ui.server_remote_wgp import build_remote_wgp_bundle_bytes, export_remote_wgp_folder, push_remote_wgp_update  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export minimal PC 2 Remote GPU Worker bundle or push LAN update.")
    parser.add_argument("out_zip", nargs="?", default="AIMusicVideoStudio_PC2_Worker.zip", help="Destination .zip or folder path")
    parser.add_argument("--folder", action="store_true", help="Write unpacked worker folder instead of .zip (defaults to Downloads/AIMusicVideoStudio_PC2_Worker if out_zip omitted)")
    parser.add_argument("--include-token", action="store_true", help="Include PC 1's configured token in remote_wgp_worker.env")
    parser.add_argument("--push", action="store_true", help="Push update directly to configured online PC 2 instead of writing zip")
    args = parser.parse_args(argv)

    if args.push:
        res = push_remote_wgp_update(root_dir=WORKSPACE_ROOT)
        print(f"[RemoteWGP Update] Updated PC 2 files: {res.get('updated')} (restarting={res.get('restarting')})")
        return 0

    if args.folder or (args.out_zip != "AIMusicVideoStudio_PC2_Worker.zip" and not str(args.out_zip).lower().endswith(".zip")):
        target = "" if args.out_zip == "AIMusicVideoStudio_PC2_Worker.zip" else args.out_zip
        res = export_remote_wgp_folder(target, include_token=bool(args.include_token), root_dir=WORKSPACE_ROOT)
        print(f"[RemoteWGP Folder] Exported {res['file_count']} files -> {res['path']}")
        return 0

    data, entries = build_remote_wgp_bundle_bytes(include_token=bool(args.include_token), root_dir=WORKSPACE_ROOT)
    dest = Path(args.out_zip).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    print(f"[RemoteWGP Bundle] Wrote {dest} ({len(data) / 1024:.1f} KB, {len(entries)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
