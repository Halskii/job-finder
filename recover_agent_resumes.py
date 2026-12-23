"""Copy the resumes and cover letters the apply agent already made, from its working folder, into your resume and cover letter folders.

    python recover_agent_resumes.py            lists what it would copy
    python recover_agent_resumes.py --go       copies it

Before the apply agent kept copies (it does now), every tailored resume it uploaded stayed in a temporary working folder
(<your temp folder>\\job-finder-claude\\apply\\<job>\\), where Windows may have cleaned some of it out by now. This copies whatever is still there into
the same folders the app's Tailor button writes to, under the same names. A file that is already in the folder is left alone.
"""
from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
import time
from pathlib import Path


def found(root: Path) -> list[Path]:
    """The tailored documents in the agent's working folders, newest first."""
    out = [p for p in root.glob("*/*") if p.is_file() and p.suffix.lower() in (".pdf", ".docx")
           and (p.stem.endswith("_resume") or p.stem.endswith("_cover_letter"))]
    return sorted(out, key=lambda p: p.stat().st_mtime, reverse=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--go", action="store_true", help="copy the files (without it, only list them)")
    ap.add_argument("--from", dest="source", help="the agent's working folder, if it is not in your temp folder")
    args = ap.parse_args(argv)
    import db
    import tailor
    import userdata
    root = Path(args.source) if args.source else Path(tempfile.gettempdir()) / "job-finder-claude" / "apply"
    if not root.is_dir():
        print(f"No agent working folder at {root}. Windows may have cleaned it, or pass --from <folder>.")
        return 1
    conn = db.connect()
    home = userdata.home(conn.user_id)
    copied = skipped = 0
    for p in found(root):
        kind = "cover_letter" if p.stem.endswith("_cover_letter") else "resume"
        dest = tailor.output_folder(kind, home) / p.name
        when = time.strftime("%Y-%m-%d", time.localtime(p.stat().st_mtime))
        if dest.exists():
            skipped += 1
            continue
        print(f"{'copied' if args.go else 'would copy'}: {p.name} ({when}) -> {dest.parent}")
        if args.go:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)
        copied += 1
    print(f"\n{copied} file(s) {'copied' if args.go else 'would be copied'}, {skipped} already there.")
    if not args.go and copied:
        print("Run it again with --go to copy them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
