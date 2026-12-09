"""运行题面同款六根派查场景并按签号回读机会与占款。

用法（在 ``backend/`` 目录）::

    python -m scripts.demo_dispatch
    python scripts/demo_dispatch.py

输出为 JSON：三晚配对、每签机会/占款、两笔钱余额、晚到禁停处理与 300ms 自检。
"""

import json
import sys
from pathlib import Path

# 允许直接以文件路径运行：把 backend/ 放进 sys.path。
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from src.domain.dispatch import check_spec_compliance, demo_request, run_dispatch  # noqa: E402


def main() -> int:
    result = run_dispatch(**demo_request())
    summary = {
        "session_id": result["session_id"],
        "status": result["status"],
        "max_plan_ms": result["max_plan_ms"],
        "within_300ms": result["within_300ms"],
        "spec_compliance": check_spec_compliance(result),
        "first_night_root_chance": result["first_night"]["root_chance"],
        "nights": [
            {
                "night": n["night"],
                "sign_no": n["sign_no"],
                "pair": n["pair"],
                "chance": n["chance"],
                "occupied": n["occupied"],
                "late_ban_on_revealed_pair": n["late_ban_on_revealed_pair"],
            }
            for n in result["nights"]
        ],
        "funds_initial": result["funds_initial"],
        "charged": result["charged"],
        "funds_remaining": result["funds_remaining"],
        "late_records": result["late_records"],
        "tickets_readback": [
            {
                "sign_no": t["签号"],
                "status": t["status"],
                "night": t["night"],
                "pair": t["pair"],
                "chance": t["机会"],
                "occupied": t["占款"],
            }
            for t in result["tickets"]
        ],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all(check_spec_compliance(result).values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
