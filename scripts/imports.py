"""Report non-stdlib imports in oeg/ runtime modules.

Usage: python3 scripts/imports.py [--help]
Exit 0 when every import is stdlib or a relative oeg import, 1 otherwise.
"""
import ast
import pathlib
import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    root = pathlib.Path(__file__).resolve().parent.parent / "oeg"
    mods = set()
    for path in sorted(root.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods.add(node.module.split(".")[0])
    stdlib = set(sys.stdlib_module_names)
    extra = sorted(m for m in mods if m not in stdlib)
    print("runtime modules:", " ".join(sorted(mods)))
    if extra:
        print("NON-STDLIB:", " ".join(extra))
        return 1
    print("NON-STDLIB: none")
    return 0


if __name__ == "__main__":
    sys.exit(main())
