"""12306 官方中转结果对比（可选项，失败降级）。"""

from __future__ import annotations

import logging
from typing import Any

from .stitch import plan_identity

logger = logging.getLogger(__name__)


def attach_official_compare(
    result: dict[str, Any],
    crawler: Any,
    from_code: str,
    to_code: str,
    day: str,
    all_leg_identity: set,
) -> None:
    logger.info("查询 12306 官方中转接口分页...")
    official = crawler.fetch_official_plans(from_code, to_code, day)
    our_map = {plan_identity(p): p for p in result["plans"] + result["same_train_plans"]}
    matched, official_only, ours_only = 0, [], []
    official_keys = set()
    for op in official["plans"]:
        segs = op["segments"]
        key = tuple(
            (s["train_code"], s["from_station"], s["to_station"], s["depart_time"], s["arrive_time"])
            for s in segs
        )
        official_keys.add(key)
        if key in our_map:
            matched += 1
        else:
            seg_ids = {
                (s["train_code"], s["from_station"], s["to_station"], s["depart_time"], s["arrive_time"])
                for s in segs
            }
            if not seg_ids.issubset(all_leg_identity):
                reason = "官方车次未出现在自建枚举结果（站点覆盖或查询差异）"
            else:
                reason = "车次已查到但换乘间隔不满足约束（或同车/多段规则差异）"
            official_only.append({**op, "reason": reason})
    # 给命中官方结果的换乘方案打标记，供前端展示来源标签
    for plan in result["plans"] + result["same_train_plans"]:
        plan["official_matched"] = plan_identity(plan) in official_keys
    for key, plan in our_map.items():
        if key not in official_keys:
            ours_only.append(
                {
                    "kind": plan["kind"],
                    "transfer_city": plan["transfer_city"],
                    "transfer_out": plan["transfer_out"],
                    "transfer_in": plan["transfer_in"],
                    "wait_min": plan["wait_min"],
                    "total_min": plan["total_min"],
                    "depart": plan["depart"],
                    "arrive": plan["arrive"],
                    "segments": [
                        {
                            "train_code": leg["train_code"],
                            "from_station": leg["from_station"],
                            "to_station": leg["to_station"],
                            "depart_time": leg["depart_time"],
                            "arrive_time": leg["arrive_time"],
                        }
                        for leg in plan["legs"]
                    ],
                }
            )
    result["official_compare"] = {
        "pages": official["pages"],
        "candidate_hubs": official["candidate_hubs"],
        "official_plan_count": len(official["plans"]),
        "matched_count": matched,
        "official_only_count": len(official_only),
        "ours_only_count": len(ours_only),
        "official_only": official_only,
        "ours_only_sample": ours_only[:20],
    }
    result["summary"]["official_compare"] = {
        "official_plan_count": len(official["plans"]),
        "matched_count": matched,
        "official_only_count": len(official_only),
        "ours_only_count": len(ours_only),
        "candidate_hub_count": len(official["candidate_hubs"]),
        "pages": official["pages"],
    }
