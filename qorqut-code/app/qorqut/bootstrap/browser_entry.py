import argparse

from .browser import main

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True)
    known, rest = parser.parse_known_args()
    raise SystemExit(main(known.workspace, rest))
