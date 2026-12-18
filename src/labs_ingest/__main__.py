"""labs_ingest 命令行入口：仅提供 `--selftest`（不联网、不写库）。"""
from __future__ import annotations

import sys

from labs_ingest import __version__


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in ("--selftest", "-s"):
        print("用法: python -m labs_ingest --selftest")
        return 2
    print(f"labs_ingest {__version__} 自检")
    from labs_ingest import import_ as I, zotero
    print(f"  import_ 接口={[x for x in dir(I) if x.islower() and not x.startswith('_')][:6]}")
    print(f"  zotero 接口={[x for x in dir(zotero) if x.islower() and not x.startswith('_')][:4]}")
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
