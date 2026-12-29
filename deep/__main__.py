"""python -m deep ROLE. Each role imports only its own code."""

import sys


def main(args: list[str]) -> int:
    match args:
        case ["probe"]:
            from deep.agent.probe import probe

            return probe()
    print("usage: python -m deep probe", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
