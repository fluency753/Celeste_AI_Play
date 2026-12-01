"""从空闲的桥接实例读取已加载地图目录，JSON 写到标准输出。"""
import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from orchestrator.campaign_catalog import read_idle_catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True, help="空闲实例的桥接端口")
    args = parser.parse_args()
    try:
        catalog = read_idle_catalog(args.port, timeout=30)
    except (OSError, ValueError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(json.dumps(catalog, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
