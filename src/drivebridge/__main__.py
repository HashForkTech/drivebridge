"""Drive Bridge entry point."""

import argparse
import subprocess
import sys

from .controller import Controller


def main() -> int:
    parser = argparse.ArgumentParser(description="Mount Google Drive and keep selected files offline.")
    parser.add_argument("mode", choices=("gui", "mount", "sync-offline"), nargs="?", default="gui")
    args = parser.parse_args()
    controller = Controller()
    try:
        if args.mode == "mount":
            controller.mount()
        elif args.mode == "sync-offline":
            controller.run_offline()
        else:
            from .ui import run

            return run(controller)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Drive Bridge: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
