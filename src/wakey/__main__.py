from wakey import archives
from wakey.cli import main

if __name__ == "__main__":
    # A server process pins itself to wakey-<sha12>.pyz before doing any work, so
    # an upload that rewrites wakey.pyz can never change the bytes it reads.
    archives.reexec_from_copy()
    raise SystemExit(main())
