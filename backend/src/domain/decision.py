"""Handoff criterion for 灌溉支线漏损筛查."""


RULE = {"metric": 'average_precision', "operator": '>=', "threshold": 0.6,
        "success_action": 'dispatch_valve_walkthrough', "fallback_action": 'verify_meter_readings'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value >= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
