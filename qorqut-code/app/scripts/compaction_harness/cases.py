"""Pick the test cases: recorded compactions, mostly first ones, some a few deep, some many deep.

    python scripts/compaction_harness/cases.py [--seed 1]

Prints one ``agent session boundary`` line per case and a cost estimate. A session contributes its first compaction
and, where it is deep enough, one from compactions 3 to 8 and one from 15 on, so the handoff chain is paid for once.
"""
import argparse
from pathlib import Path
import random
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.compaction_harness import run, transcripts

FIRST, MIDDLE, DEEP = 14, 10, 6
CHAIN_COST, TEST_COST = 0.27, 0.66      # dollars per handoff written and per boundary tested


def compactions(path):
    return sum('"subtype":"compact_boundary"' in line for line in open(path, errors="replace"))


def pick(seed):
    sessions = []
    for path in transcripts.session_files(run.CLAUDE_PROJECTS):
        if count := compactions(path):
            sessions.append((path.parent.name.rsplit("-agents-", 1)[1], path.stem[:8], count))
    random.Random(seed).shuffle(sessions)
    per_agent, cases = {}, []

    def taken(low, high):
        return sum(low <= case[2] <= high for case in cases)

    for agent, session, count in sorted(sessions, key=lambda item: -min(item[2], 15)):
        if per_agent.get(agent, 0) >= 3:
            continue
        chosen = {1} if taken(1, 1) < FIRST else set()
        if count >= 3 and taken(3, 8) < MIDDLE:
            chosen.add(min(count, 3 + (len(cases) % 6)))
        if count >= 15 and taken(15, float("inf")) < DEEP:
            chosen.add(min(count, 15 + 3 * (len(cases) % 4)))
        if chosen:
            per_agent[agent] = per_agent.get(agent, 0) + 1
            cases += [(agent, session, boundary) for boundary in sorted(chosen)]
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=1)
    cases = pick(parser.parse_args().seed)
    chains = {}
    for case in cases:
        print(*case)
        chains[case[:2]] = max(chains.get(case[:2], 0), case[2])
    print(f"# {len(cases)} cases in {len(chains)} sessions, {sum(chains.values())} handoffs to write, about "
          f"${sum(chains.values()) * CHAIN_COST + len(cases) * TEST_COST:.0f}", file=sys.stderr)


if __name__ == "__main__":
    main()
