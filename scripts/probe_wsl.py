"""Read-only WSL inventory; optional smoke in an explicitly named distro."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from metapool.platform.wsl import probe_wsl


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distribution", help="Exact registered name; enables only /bin/true smoke")
    parser.add_argument("--timeout", type=float, default=15.0, help="Seconds per command (up to 60)")
    parser.add_argument("--output", type=Path, help="Save facts as UTF-8 JSON; otherwise print JSON")
    arguments = parser.parse_args()
    try:
        result = probe_wsl(selected_distribution=arguments.distribution, timeout=arguments.timeout)
    except ValueError as error:
        parser.error(str(error))
    serialized = json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n"
    if arguments.output is not None:
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(serialized, encoding="utf-8", newline="\n")
        print(json.dumps({"output": str(arguments.output.resolve()), "state": result.state,
                          "ready": result.ready, "distributions": list(result.distributions)}, ensure_ascii=True))
    else:
        # stdout may be a legacy Windows console; escaped JSON stays readable
        # and lossless when the consumer decodes it as JSON.
        print(json.dumps(result.to_dict(), ensure_ascii=True, indent=2))
    if arguments.distribution is not None:
        return 0 if result.ready else 1
    return 0 if result.state in {"installed", "no_distro", "ready"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
