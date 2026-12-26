#!/usr/bin/env python3
import sys


def main(argv=None):
    try:
        from qorqut.service.main import main as serve
    except ImportError as exc:
        raise SystemExit(f"server.py: the Qorqut host is not importable by this interpreter ({exc}); "
                         "use start.sh or the explicit host interpreter with the instance selections") from None
    return serve(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
