"""Plan and dispatch the limited remeasurement queue after a color chart revision.

换色卡后一天测不了几只杯。旧版样杯凭同釉系新/旧配对读数估计换版偏差，按对展示
空位的补位把握排队；没有配对读数时只能先派校准杯，估值永远不进入实际领用候选。
两班共享当日额度，同一杯同一版只派一次；再换卡只撤未开工单。晚到的旧版复测记录
归原单，不能覆盖已经生效的新版库存。
"""
import re

from runtime.errors import BusinessError

from domain import stock, vacancies
from domain.inputs import DIMENSIONS, choice, clock, number, ref, text

SHIFTS = {"day", "night"}
DAY_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")
# 规划口径：只有还在台账、未被占用的旧版杯参与复测排队。
QUEUED = "queued"
STARTED = "started"
SUBMITTED = "submitted"
WITHDRAWN = "withdrawn"
LIVE_ORDER_STATES = (QUEUED, STARTED, SUBMITTED)


def today(conn):
    return conn.execute("SELECT date('now')").fetchone()[0]


def work_day(body, key="work_day"):
    value = body.get(key, None)
    if value is None:
        return None
    value = text(body, key, 10, 10)
    if not DAY_PATTERN.fullmatch(value):
        raise BusinessError("Work day must use the YYYY-MM-DD form", 422, code="input")
    return value


def find_order(conn, key):
    row = conn.execute("SELECT * FROM recheck_orders WHERE code=?", (key,)).fetchone()
    if row is None:
        raise BusinessError("Remeasurement order does not exist", 404, code="order_missing")
    return dict(row)


def quota_row(conn, family, day):
    row = conn.execute(
        "SELECT * FROM recheck_quota WHERE family=? AND work_day=?", (family, day),
    ).fetchone()
    return dict(row) if row else None


def quota_used(conn, family, day):
    """已开工才占额度；撤下的排队单和被再换卡撤掉的单都不占。"""
    return conn.execute(
        "SELECT count(*) FROM recheck_orders WHERE family=? AND work_day=? AND state IN (?,?)",
        (family, day, STARTED, SUBMITTED),
    ).fetchone()[0]


def open_vacancies(conn, family):
    rows = conn.execute("SELECT * FROM display_vacancies WHERE family=? ORDER BY code", (family,))
    return [dict(row) for row in rows if not vacancies.consumed(conn, row["setting"], row["code"])]


def pending_cups(conn, family):
    """当前色卡下仍需复测、且可排产的实体杯。"""
    chart = stock.head(conn, family)
    rows = conn.execute("SELECT * FROM spare_cups WHERE family=? ORDER BY code", (family,))
    pending = []
    for row in rows:
        item = dict(row)
        if item["glaze_revision"] >= chart["revision"] or item["status"] != "stock":
            continue
        held = conn.execute(
            "SELECT 1 FROM cup_holds WHERE cup=? AND state IN ('reserved','collected')", (item["code"],),
        ).fetchone()
        if held:
            continue
        pending.append(item)
    return chart, pending


def paired_readings(conn, family):
    """已提交复测里的新/旧配对：新版读数来自复测单，旧版读数快照在开单时的杯上。"""
    select = conn.execute(
        "SELECT o.cup,r.lightness AS new_l,r.a_axis AS new_a,r.b_axis AS new_b,"
        "o.target_revision AS revision FROM recheck_readings r JOIN recheck_orders o ON o.code=r.\"order\" "
        "WHERE o.family=? AND o.state=? ORDER BY r.recorded_at,r.\"order\"",
        (family, SUBMITTED),
    )
    pairs = []
    for row in select:
        baseline = conn.execute(
            "SELECT lightness,a_axis,b_axis FROM spare_cup_baselines WHERE cup=? AND revision=?",
            (row["cup"], row["revision"] - 1),
        ).fetchone()
        if baseline is None:
            continue
        pairs.append({"cup": row["cup"], "revision": row["revision"],
                      "old": dict(baseline),
                      "new": {"lightness": row["new_l"], "a_axis": row["new_a"], "b_axis": row["new_b"]}})
    return pairs


def bias_estimate(pairs):
    if not pairs:
        return None
    axes = ("lightness", "a_axis", "b_axis")
    shifts = {axis: sum(pair["new"][axis] - pair["old"][axis] for pair in pairs) / len(pairs) for axis in axes}
    magnitude = sum(shifts[axis] ** 2 for axis in axes) ** .5
    return {"paired_cups": sorted(pair["cup"] for pair in pairs), "sample_size": len(pairs),
            "shift": {axis: round(shifts[axis], 5) for axis in axes},
            "mean_bias_magnitude": round(magnitude, 5),
            "basis": "paired_new_minus_old_mean"}


def baseline_of(conn, cup, revision):
    row = conn.execute(
        "SELECT * FROM spare_cup_baselines WHERE cup=? AND revision=?", (cup, revision),
    ).fetchone()
    if row is None:
        raise BusinessError("The original revision reading is missing for this cup", code="baseline_missing")
    return dict(row)


def snapshot_baseline(conn, cup, item):
    conn.execute(
        "INSERT OR IGNORE INTO spare_cup_baselines VALUES (?,?,?,?,?,?,?,?)",
        (cup, item["glaze_revision"], item["lightness"], item["a_axis"], item["b_axis"],
         item["height_mm"], item["finish"], clock(conn)),
    )


def projected_fit(goal, projected):
    from domain import matching  # 局部导入避免与 stock/vacancies 的模块加载顺序耦合
    distance = matching.delta_e(goal, projected)
    height = abs(goal["height_mm"] - projected["height_mm"])
    color_ok = distance <= goal["delta_limit"]
    height_ok = height <= goal["height_limit"]
    finish_ok = projected["finish"] == goal["finish"]
    confidence = max(0.0, 1 - distance / goal["delta_limit"]) * .8 \
        + max(0.0, 1 - height / goal["height_limit"]) * .2
    return {"setting": goal["setting"], "vacancy": goal["code"], "delta_e": round(distance, 5),
            "height_delta": round(height, 5), "within_color_band": color_ok,
            "within_height_band": height_ok, "finish_matches": finish_ok,
            "estimated_eligible": color_ok and height_ok and finish_ok,
            "fill_confidence": round(confidence, 5)}


def calibration_pick(conn, family, cups, goals):
    """无配对读数：挑旧读数离任一现行空位最近的杯做校准杯，先测它拿到第一对样本。"""
    if not cups or not goals:
        return None
    ranked = []
    for item in cups:
        fits = [projected_fit(goal, item) for goal in goals]
        top = max(fits, key=lambda fit: (fit["fill_confidence"], -fit["delta_e"]))
        ranked.append((top["fill_confidence"], item["code"], top))
    ranked.sort(key=lambda entry: (-entry[0], entry[1]))
    _, cup_key, fit = ranked[0]
    return {"cup": cup_key, "setting": fit["setting"], "vacancy": fit["vacancy"],
            "raw_old_reading_delta_e": fit["delta_e"], "fill_confidence": fit["fill_confidence"],
            "reason": "no_paired_reading_measure_calibration_first"}


def set_quota(conn, body, _role):
    family = ref(body, "family")
    stock.family(conn, family)
    day = work_day(body) or today(conn)
    capacity = number(body, "capacity", 0, 10_000, whole=True)
    conn.execute(
        "INSERT INTO recheck_quota VALUES (?,?,?) ON CONFLICT(family,work_day) DO UPDATE SET capacity=excluded.capacity",
        (family, day, capacity),
    )
    return {"family": family, "work_day": day, "capacity": capacity, "used": quota_used(conn, family, day),
            "remaining": max(0, capacity - quota_used(conn, family, day))}


def dispatch(conn, body, _role):
    key = ref(body, "order")
    cup_key = ref(body, "cup")
    shift = choice(body, "shift", SHIFTS)
    day = work_day(body) or today(conn)
    item = stock.cup(conn, cup_key)
    chart = stock.head(conn, item["family"])
    if item["glaze_revision"] >= chart["revision"]:
        raise BusinessError("This cup already matches the current color chart", code="recheck_unneeded")
    if item["status"] != "stock" or conn.execute(
        "SELECT 1 FROM cup_holds WHERE cup=? AND state IN ('reserved','collected')", (cup_key,),
    ).fetchone():
        raise BusinessError("Only unreserved store stock can join the recheck queue", code="cup_in_use")
    duplicate = conn.execute(
        "SELECT code,state FROM recheck_orders WHERE cup=? AND target_revision=?",
        (cup_key, chart["revision"]),
    ).fetchone()
    if duplicate:
        raise BusinessError("The same cup and chart revision can only be dispatched once",
                            code="order_duplicate")
    snapshot_baseline(conn, cup_key, item)
    now = clock(conn)
    conn.execute(
        "INSERT INTO recheck_orders VALUES (?,?,?,?,?,?,?,?,?,?)",
        (key, cup_key, item["family"], chart["revision"], shift, day, QUEUED, now, None, None),
    )
    return find_order(conn, key)


def start(conn, body, _role):
    key = ref(body, "order")
    order = find_order(conn, key)
    if order["state"] != QUEUED:
        raise BusinessError("Only a queued remeasurement order can be started", code="order_not_queued")
    chart = stock.head(conn, order["family"])
    if order["target_revision"] != chart["revision"]:
        raise BusinessError("A newer color chart superseded this order before it started",
                            code="order_superseded")
    day = work_day(body) or order["work_day"]
    if day != order["work_day"]:
        raise BusinessError("The order belongs to a different shared work day", code="work_day_mismatch")
    quota = quota_row(conn, order["family"], day)
    if quota is None:
        raise BusinessError("No shared remeasurement capacity is published for this day", code="quota_missing")
    used = quota_used(conn, order["family"], day)
    if used >= quota["capacity"]:
        raise BusinessError("Both shifts have consumed the shared remeasurement quota", code="quota_exhausted")
    now = clock(conn)
    conn.execute(
        "UPDATE recheck_orders SET state=?,started_at=? WHERE code=?", (STARTED, now, key),
    )
    result = find_order(conn, key)
    result["quota"] = {"work_day": day, "capacity": quota["capacity"], "used": used + 1,
                       "remaining": max(0, quota["capacity"] - used - 1)}
    return result


def submit(conn, body, _role):
    key = ref(body, "order")
    order = find_order(conn, key)
    if order["state"] == SUBMITTED:
        raise BusinessError("This remeasurement order already carries a reading", code="reading_exists")
    if order["state"] != STARTED:
        raise BusinessError("Only a started remeasurement order can accept a reading", code="order_not_started")
    item = stock.cup(conn, order["cup"])
    if ref(body, "physical_mark") != item["physical_mark"]:
        raise BusinessError("The reading needs the original sample cup marker", code="physical_mark")
    edition = conn.execute(
        "SELECT * FROM glaze_editions WHERE family=? AND revision=?",
        (order["family"], order["target_revision"]),
    ).fetchone()
    if edition is None or ref(body, "chart_ref") != edition["chart_ref"]:
        raise BusinessError("The incoming reading does not name the order's color chart", code="glaze_obsolete")
    observed = {
        "lightness": number(body, "lightness", 0, 100),
        "a_axis": number(body, "a_axis", -128, 128),
        "b_axis": number(body, "b_axis", -128, 128),
        "height_mm": number(body, "height_mm", 10, 400),
        "finish": choice(body, "finish", {"matte", "gloss"}),
    }
    intake = ref(body, "intake_ref")
    now = clock(conn)
    conn.execute(
        "INSERT INTO recheck_readings VALUES (?,?,?,?,?,?,?,?,?)",
        (key, edition["chart_ref"], *(observed[axis] for axis in DIMENSIONS[:4]),
         observed["finish"], intake, now),
    )
    conn.execute(
        "UPDATE recheck_orders SET state=?,submitted_at=? WHERE code=?", (SUBMITTED, now, key),
    )
    head = stock.head(conn, order["family"])
    note = f"recheck:{order['code']}"
    if head["revision"] == order["target_revision"]:
        # 单子仍是当前版：复测读数转正，覆盖该杯库存。
        conn.execute(
            "UPDATE spare_cups SET glaze_revision=?,lightness=?,a_axis=?,b_axis=?,height_mm=?,finish=?,"
            "status='stock' WHERE code=?",
            (head["revision"], *(observed[axis] for axis in DIMENSIONS), order["cup"]),
        )
        stock.event(conn, order["cup"], "remeasured", head["revision"], edition["chart_ref"])
        applied = "stock_updated"
    else:
        # 晚到的旧版复测：归原单留痕，绝不能覆盖新版库存。
        stock.event(conn, order["cup"], "late_recheck_archived", order["target_revision"], note)
        applied = "archived_under_original_order"
    return {**find_order(conn, key), "intake_ref": intake, "chart_ref": edition["chart_ref"],
            "reading": observed, "stock_effect": applied,
            "current_revision": head["revision"], "inventory_touched": applied == "stock_updated"}


def withdraw_pending(conn, family):
    """再换卡：只撤未开工的单；已开工（含已交）照扣额度，留到提交时归档。"""
    rowcount = conn.execute(
        "UPDATE recheck_orders SET state=? WHERE family=? AND state=?",
        (WITHDRAWN, family, QUEUED),
    ).rowcount
    return rowcount


def bias(conn, body, _role):
    family = ref(body, "family")
    stock.family(conn, family)
    chart, cups = pending_cups(conn, family)
    pairs = paired_readings(conn, family)
    estimate = bias_estimate(pairs)
    response = {"family": family, "current_revision": chart["revision"], "paired_sample_size": len(pairs),
                "bias": estimate, "calibration_cup": None}
    if estimate is None:
        response["calibration_cup"] = calibration_pick(
            conn, family, cups, open_vacancies(conn, family),
        )
    return response


def plan(conn, body, _role):
    family = ref(body, "family")
    stock.family(conn, family)
    chart, cups = pending_cups(conn, family)
    goals = open_vacancies(conn, family)
    pairs = paired_readings(conn, family)
    estimate = bias_estimate(pairs)
    live = {
        row["cup"]: dict(row) for row in conn.execute(
            "SELECT * FROM recheck_orders WHERE family=? AND state IN (?,?,?)",
            (family, *LIVE_ORDER_STATES),
        )
    }
    items = []
    for item in cups:
        entry = {"cup": item["code"], "measured_revision": item["glaze_revision"],
                 "target_revision": chart["revision"], "physical_mark": item["physical_mark"],
                 "order": live.get(item["code"], {}).get("code"),
                 "order_state": live.get(item["code"], {}).get("state")}
        if estimate is None:
            # 无配对：只给校准建议，不产出任何补位估值。
            entry["estimated"] = False
            entry["best_fit"] = None
            entry["fill_confidence"] = None
        else:
            projected = {**item,
                         "lightness": item["lightness"] + estimate["shift"]["lightness"],
                         "a_axis": item["a_axis"] + estimate["shift"]["a_axis"],
                         "b_axis": item["b_axis"] + estimate["shift"]["b_axis"]}
            fits = [projected_fit(goal, projected) for goal in goals]
            best = max(fits, key=lambda fit: (fit["estimated_eligible"], fit["fill_confidence"],
                                              -fit["delta_e"]), default=None)
            entry["estimated"] = True
            entry["projected_reading"] = {
                axis: (round(projected[axis], 5) if axis != "finish" else projected[axis])
                for axis in ("lightness", "a_axis", "b_axis", "height_mm", "finish")
            }
            entry["best_fit"] = best
            entry["fill_confidence"] = best["fill_confidence"] if best else None
        items.append(entry)
    items.sort(key=lambda entry: (
        entry["order_state"] is not None,
        not (entry["best_fit"] or {}).get("estimated_eligible", False) if entry["estimated"] else True,
        -(entry["fill_confidence"] or -1),
        entry["cup"],
    ))
    return {"family": family, "current_revision": chart["revision"], "bias": estimate,
            "calibration_cup": None if estimate else calibration_pick(conn, family, cups, goals),
            "estimates_are_planning_only": True,
            "estimates_excluded_from_checkout_candidates": True,
            "queue": items, "open_vacancies": [{"setting": g["setting"], "vacancy": g["code"]} for g in goals]}


def order_view(conn, body, _role):
    order = find_order(conn, ref(body, "order"))
    reading = conn.execute("SELECT * FROM recheck_readings WHERE \"order\"=?", (order["code"],)).fetchone()
    quota = quota_row(conn, order["family"], order["work_day"])
    return {**order, "reading": dict(reading) if reading else None,
            "quota_capacity": quota["capacity"] if quota else None}


def order_list(conn, body, _role):
    family = ref(body, "family")
    state = body.get("state")
    if state is not None:
        state = choice(body, "state", {QUEUED, STARTED, SUBMITTED, WITHDRAWN})
        rows = conn.execute(
            "SELECT * FROM recheck_orders WHERE family=? AND state=? ORDER BY work_day,code", (family, state),
        )
    else:
        rows = conn.execute(
            "SELECT * FROM recheck_orders WHERE family=? ORDER BY work_day,code", (family,),
        )
    return {"family": family, "state": state, "orders": [dict(row) for row in rows]}


def quota_status(conn, body, _role):
    family = ref(body, "family")
    stock.family(conn, family)
    day = work_day(body) or today(conn)
    quota = quota_row(conn, family, day)
    used = quota_used(conn, family, day)
    if quota is None:
        return {"family": family, "work_day": day, "capacity": None, "used": used, "remaining": None,
                "published": False}
    return {"family": family, "work_day": day, "capacity": quota["capacity"], "used": used,
            "remaining": max(0, quota["capacity"] - used), "published": True}
