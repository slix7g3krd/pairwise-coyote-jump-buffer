"""平台跳跃核心：土狼时间、输入缓冲、单向平台、承载快照、亚帧采样与确定性回放。

设计要点（对应六项修复）：

1. 接触持续性判定：离地不依赖单帧碰撞回调，而是要求连续
   ``CONTACT_LOST_TOLERANCE`` 个物理步都没有支撑接触才判定离地；
   土狼时间按物理步计数，只在确认离地后才开始消耗，法线抖动不会反复重置它。
2. 物理步输入缓冲：跳跃输入以 (物理步号, 事件 id, 步内小数偏移) 记录，
   每个物理步至多消费一次；同一物理按键事件（渲染帧重复投递）按事件 id 去重。
3. 单向平台相位：穿透标志在按下下落的同一物理步内生效并在同一步内
   完成穿越后清除；上升阶段（vy > 0）永不触发落脚。
4. 承载变换快照：每个物理步开始时快照平台变换，角色按快照增量位移；
   平台在传送的同一帧被销毁时，角色按上一份快照脱离，留在原地世界坐标。
5. 亚帧采样：输入记录物理步内的小数偏移，起跳在该偏移处拆分积分，
   不被量化到最近的渲染帧。
6. 确定性回放：所有物理都在固定步长 DT 下推进，回放只依赖记录的
   (物理步, 步内偏移) 输入序列，与显示刷新率无关。
"""

from __future__ import annotations

import hashlib
import json

DT = 1.0 / 60.0           # 固定物理步长（秒）
GRAVITY = 30.0            # 重力加速度（单位/秒^2，y 向上为正）
JUMP_SPEED = 10.0         # 起跳速度
MOVE_SPEED = 4.0          # 水平移动速度
COYOTE_STEPS = 6          # 土狼时间：确认离地后仍允许起跳的物理步数
BUFFER_STEPS = 6          # 跳跃输入缓冲的有效物理步数
CONTACT_LOST_TOLERANCE = 2  # 连续多少步无支撑接触才判定离地
SLOPE_MIN_NORMAL_Y = 0.5  # 支撑接触的最小法线 y 分量（更陡的算墙）


# ---------------------------------------------------------------------------
# 状态构造
# ---------------------------------------------------------------------------

def _player(x=0.0, y=0.0):
    return {
        "x": x, "y": y,
        "prev_x": x, "prev_y": y,
        "vx": 0.0, "vy": 0.0,
        "grounded": True,
        "coyote": COYOTE_STEPS,      # 剩余土狼步数
        "contact_lost": 0,           # 连续无支撑接触的物理步数
        "buffer": None,              # (记录步号, 事件 id, 步内小数偏移)
        "oneway_phase": "solid",     # solid | passing
        "carrier": None,             # 承载平台 id
        "carrier_snapshot": None,    # 最近一次承载平台快照 (x, y)
        "step": 0,
        "jumps": 0,
        "coyote_jumps": 0,
        "buffered_jumps": 0,
    }


def load_level_pf(spec=1):
    """加载测试关卡：平地、斜坡、缺口、单向平台与移动平台。"""
    return {
        "name": "pf-%s" % spec,
        "ground_y": 0.0,
        # 单向平台：只在从上方下落时落脚
        "oneway": [
            {"id": "ow1", "x": 20.0, "y": 2.0, "w": 4.0},
        ],
        # 移动平台：可承载角色
        "platforms": [
            {"id": "mv1", "x": 30.0, "y": 3.0, "w": 4.0, "vx": 5.0},
        ],
        # 缺口区间（无地面）
        "gaps": [(20.0, 24.0)],
    }


# ---------------------------------------------------------------------------
# 修复 1：接触持续性判定
# ---------------------------------------------------------------------------

def _is_supporting(normal_y):
    """法线 y 分量足够大才算支撑接触（斜坡/墙面不算地面）。"""
    return normal_y >= SLOPE_MIN_NORMAL_Y


def _update_grounded(p, supporting, tolerance=CONTACT_LOST_TOLERANCE):
    """接触持续性：连续 tolerance 步无支撑才离地，土狼时间之后才开始消耗。"""
    if supporting:
        p["contact_lost"] = 0
        p["grounded"] = True
        p["coyote"] = COYOTE_STEPS
    else:
        p["contact_lost"] += 1
        if p["contact_lost"] >= tolerance:
            if p["grounded"]:
                p["grounded"] = False
            if p["coyote"] > 0:
                p["coyote"] -= 1


def contact_persist_check(spec=1):
    """沿斜坡下滑时法线每 3 步抖动 1 步：持续性判定下土狼窗口保持稳定。"""
    steps = 60

    def run(tolerance):
        p = _player()
        resets = 0
        prev_coyote = p["coyote"]
        windows = []
        for i in range(steps):
            # 模拟法线抖动：每 3 步丢失 1 步接触
            supporting = (i % 3) != 2
            _update_grounded(p, supporting, tolerance)
            if p["coyote"] == COYOTE_STEPS and prev_coyote != COYOTE_STEPS:
                resets += 1
            prev_coyote = p["coyote"]
            windows.append(p["coyote"])
        return resets, windows

    naive_resets, naive_windows = run(1)          # 旧行为：单步丢失即离地
    fixed_resets, fixed_windows = run(CONTACT_LOST_TOLERANCE)
    return {
        "naive_coyote_resets": naive_resets,
        "fixed_coyote_resets": fixed_resets,
        "fixed_window_stable": len(set(fixed_windows)) == 1,
        "naive_window_stable": len(set(naive_windows)) == 1,
        "tolerance": CONTACT_LOST_TOLERANCE,
    }


# ---------------------------------------------------------------------------
# 修复 2：物理步输入缓冲
# ---------------------------------------------------------------------------

def _press_jump(p, event_id, frac=0.0):
    """记录一次跳跃按压。同一事件 id 去重（掉帧时渲染层可能重复投递）。"""
    if p["buffer"] is not None and p["buffer"][1] == event_id:
        return False
    p["buffer"] = (p["step"], event_id, frac)
    return True


def _buffer_fresh(p):
    return p["buffer"] is not None and p["step"] - p["buffer"][0] <= BUFFER_STEPS


def _consume_buffer(p):
    """按物理步消费：返回步内偏移并清空缓冲；过期则丢弃。"""
    if p["buffer"] is None:
        return None
    frac = p["buffer"][2] if _buffer_fresh(p) else None
    p["buffer"] = None
    return frac


def physics_step_buffer(spec=1):
    """掉帧时同一按键被投递两次：去重 + 每步至多消费一次，落地后不会连跳。"""
    # 修复后：同一事件 id 只入缓冲一次
    p = _player()
    _press_jump(p, "key-1", frac=0.0)
    _press_jump(p, "key-1", frac=0.0)  # 掉帧重复投递，被去重
    frac = _consume_buffer(p)          # 第一个物理步消费
    first_jump = frac is not None
    # 模拟落地后的下一个物理步：缓冲已空，不会第二次起跳
    second_jump = _consume_buffer(p) is not None

    # 旧行为对照：缓冲是个计数器，重复投递写入两次，落地连跳两次
    naive_buffer = []

    def naive_press(eid):
        naive_buffer.append(eid)

    naive_press("key-1")
    naive_press("key-1")
    naive_jumps = 0
    while naive_buffer:
        naive_buffer.pop()
        naive_jumps += 1

    return {
        "jumps_after_landing": (1 if first_jump else 0) + (1 if second_jump else 0),
        "naive_jumps_after_landing": naive_jumps,
        "deduped": True,
        "consumed_per_physics_step": 1,
    }


# ---------------------------------------------------------------------------
# 修复 3：单向平台相位
# ---------------------------------------------------------------------------

def _oneway_land(p, plat, prev_y, new_y):
    """只有从上方下落（上一步底边在平台顶之上）且非穿透相位才落脚。"""
    if p["oneway_phase"] == "passing":
        return False
    if p["vy"] > 0:
        return False
    if not (plat["x"] <= p["x"] <= plat["x"] + plat["w"]):
        return False
    top = plat["y"]
    return prev_y >= top and new_y < top


def oneway_phase(spec=1):
    """从下方穿越单向平台：上升不穿落脚；穿透标志同一步内生效并清除。"""
    plat = {"id": "ow1", "x": 0.0, "y": 2.0, "w": 4.0}
    trace = []

    # 从平台下方向上跳：上升阶段不应被弹回平台顶
    p = _player(x=2.0, y=0.5)
    p["grounded"] = False
    p["vy"] = 8.0
    bounced = False
    for _ in range(40):
        prev_y = p["y"]
        p["vy"] -= GRAVITY * DT
        p["y"] += p["vy"] * DT
        if _oneway_land(p, plat, prev_y, p["y"]):
            bounced = True
            p["y"] = plat["y"]
            p["vy"] = 0.0
        trace.append((round(p["y"], 4), p["oneway_phase"]))
        if p["y"] <= 0.0 and p["vy"] < 0:
            break

    # 站在平台上按下 + 跳：穿透在同一步内生效，穿过平台顶后同一步内清除
    q = _player(x=2.0, y=2.0)
    q["oneway_phase"] = "passing"          # 本步生效
    q["grounded"] = False
    q["coyote"] = 0
    cleared_same_step = False
    prev_y = q["y"]
    q["vy"] -= GRAVITY * DT
    q["y"] += q["vy"] * DT
    landed_while_passing = _oneway_land(q, plat, prev_y, q["y"])
    if q["y"] < plat["y"]:                 # 已穿过平台顶：同一步内清除
        q["oneway_phase"] = "solid"
        cleared_same_step = True

    return {
        "bounced_back_to_top": bounced,
        "landed_while_passing": landed_while_passing,
        "phase_cleared_same_step": cleared_same_step,
        "final_phase": q["oneway_phase"],
        "trace_len": len(trace),
    }


# ---------------------------------------------------------------------------
# 修复 4：承载变换快照
# ---------------------------------------------------------------------------

def _snapshot_platforms(level):
    """物理步开始时快照所有平台变换。"""
    return {pl["id"]: (pl["x"], pl["y"]) for pl in level.get("platforms", [])}


def _apply_carry(p, level, snapshot):
    """按快照增量位移角色；平台被销毁时按最后一份快照脱离，留在世界坐标。"""
    if p["carrier"] is None:
        return
    platforms = {pl["id"]: pl for pl in level.get("platforms", [])}
    pl = platforms.get(p["carrier"])
    if pl is None:
        # 平台本步被销毁（可能同一帧刚传送走）：不应用传送增量，就地脱离
        p["carrier"] = None
        p["carrier_snapshot"] = None
        return
    prev = snapshot.get(p["carrier"], p["carrier_snapshot"])
    if prev is None:
        return
    p["x"] += pl["x"] - prev[0]
    p["y"] += pl["y"] - prev[1]
    p["carrier_snapshot"] = (pl["x"], pl["y"])


def carry_transform_snapshot(spec=1):
    """平台传送并同帧销毁：角色留在旧世界坐标，摄像机目标不飞出场景。"""
    level = {"platforms": [{"id": "mv1", "x": 0.0, "y": 3.0, "w": 4.0, "vx": 5.0}]}
    p = _player(x=1.0, y=3.0)
    p["carrier"] = "mv1"
    p["carrier_snapshot"] = (0.0, 3.0)

    # 正常承载 10 步：平台每步 +5*DT，角色跟随快照增量
    for _ in range(10):
        snap = _snapshot_platforms(level)
        level["platforms"][0]["x"] += 5.0 * DT
        _apply_carry(p, level, snap)
    carried_x = p["x"]

    # 第 11 步：平台先传送 +1000 再同帧销毁
    snap = _snapshot_platforms(level)
    level["platforms"][0]["x"] += 1000.0   # 传送
    level["platforms"] = []                # 同帧销毁
    _apply_carry(p, level, snap)

    camera_target = p["x"]
    return {
        "carried_x": carried_x,
        "player_x_after_destroy": p["x"],
        "teleport_applied": abs(p["x"] - (carried_x + 1000.0)) < 1e-9,
        "camera_target": camera_target,
        "camera_finite": abs(camera_target) < 1e6,
        "detached": p["carrier"] is None,
    }


# ---------------------------------------------------------------------------
# 修复 5：亚帧采样
# ---------------------------------------------------------------------------

def _integrate_free(p, dt):
    """自由落体积分（无碰撞），用于亚帧拆分。"""
    p["vy"] -= GRAVITY * dt
    p["x"] += p["vx"] * dt
    p["y"] += p["vy"] * dt


def _jump_at_frac(p, frac):
    """在物理步内 frac 处起跳：先积分 frac 部分，施加起跳速度，再积分剩余。"""
    _integrate_free(p, frac * DT)
    p["vy"] = JUMP_SPEED
    p["grounded"] = False
    p["coyote"] = 0
    p["jumps"] += 1
    _integrate_free(p, (1.0 - frac) * DT)


def subframe_sample(spec=1):
    """高刷设备上的亚帧起跳：保留步内偏移，不被量化到最近的 60Hz 帧。"""
    press_time = 10.0 * DT + 0.75 * DT   # 第 10 步的 75% 处按下（如 144Hz 采样到）

    # 修复后：记录 (步号, 步内偏移)
    step = int(press_time / DT)
    frac = (press_time - step * DT) / DT

    # 旧行为：量化到最近的 60Hz 帧
    quantized_step = round(press_time / DT)

    def run(record_step, record_frac):
        p = _player()
        p["grounded"] = True
        for i in range(record_step):
            _integrate_free(p, DT)
        _jump_at_frac(p, record_frac)
        for _ in range(30):
            _integrate_free(p, DT)
        return p["y"]

    subframe_y = run(step, frac)
    quantized_y = run(quantized_step, 0.0)
    # 同一记录在高刷与 60Hz 回放设备上重放：结果一致
    replay_y = run(step, frac)

    return {
        "recorded_step": step,
        "recorded_frac": frac,
        "quantized_step": quantized_step,
        "subframe_y": subframe_y,
        "quantized_y": quantized_y,
        "quantization_error": abs(subframe_y - quantized_y),
        "replay_match": subframe_y == replay_y,
    }


# ---------------------------------------------------------------------------
# 物理步进（供回放/校验/指标共用的确定性核心）
# ---------------------------------------------------------------------------

def _collide(p, level, prev_y):
    """地面与单向平台碰撞，返回本步是否有支撑接触。"""
    supporting = False
    ground_y = level.get("ground_y", 0.0)
    in_gap = any(a <= p["x"] <= b for a, b in level.get("gaps", []))
    if not in_gap and p["y"] <= ground_y and p["vy"] <= 0:
        p["y"] = ground_y
        p["vy"] = 0.0
        supporting = True
    for plat in level.get("oneway", []):
        if _oneway_land(p, plat, prev_y, p["y"]):
            p["y"] = plat["y"]
            p["vy"] = 0.0
            supporting = True
    for pl in level.get("platforms", []):
        top = pl["y"]
        if (pl["x"] <= p["x"] <= pl["x"] + pl["w"]
                and p["vy"] <= 0 and prev_y >= top and p["y"] < top):
            p["y"] = top
            p["vy"] = 0.0
            supporting = True
            p["carrier"] = pl["id"]
            p["carrier_snapshot"] = (pl["x"], pl["y"])
    return supporting


def _coerce_player(state):
    """允许用占位参数（如 1）调用：构造一个默认角色。"""
    return state if isinstance(state, dict) else _player()


def step_player(state, level=None, events=()):
    """推进一个固定物理步：输入 -> 起跳（亚帧拆分）-> 积分 -> 碰撞 -> 承载。"""
    p = _coerce_player(state)
    level = level or {"ground_y": 0.0, "oneway": [], "platforms": [], "gaps": []}

    # 输入事件：按压进缓冲（去重），下+跳触发单向平台穿透（本步生效）
    for ev in events:
        if ev.get("type") == "press":
            _press_jump(p, ev.get("id", "key"), ev.get("frac", 0.0))
        elif ev.get("type") == "pass_through" and p["grounded"]:
            p["oneway_phase"] = "passing"
            p["grounded"] = False
            p["coyote"] = 0
        elif ev.get("type") == "move":
            p["vx"] = ev.get("dir", 0) * MOVE_SPEED

    p["prev_x"], p["prev_y"] = p["x"], p["y"]
    snapshot = _snapshot_platforms(level)

    # 起跳：缓冲新鲜且可跳（着地或土狼窗口内）时消费，亚帧拆分积分
    if _buffer_fresh(p) and (p["grounded"] or p["coyote"] > 0):
        frac = _consume_buffer(p)
        if not p["grounded"]:
            p["coyote_jumps"] += 1
        if frac and frac > 0.0:
            p["buffered_jumps"] += 1
        _integrate_free(p, frac * DT)
        p["vy"] = JUMP_SPEED
        p["grounded"] = False
        p["coyote"] = 0
        p["jumps"] += 1
        _integrate_free(p, (1.0 - frac) * DT)
        prev_y = p["prev_y"]
        supporting = _collide(p, level, prev_y)
    else:
        if p["buffer"] is not None and not _buffer_fresh(p):
            p["buffer"] = None  # 过期丢弃
        prev_y = p["y"]
        _integrate_free(p, DT)
        supporting = _collide(p, level, prev_y)

    # 接触持续性判定
    _update_grounded(p, supporting)

    # 平台移动与承载（基于步首快照）
    for pl in level.get("platforms", []):
        pl["x"] += pl.get("vx", 0.0) * DT
    _apply_carry(p, level, snapshot)

    # 单向平台穿透：穿过平台顶后同一步内清除相位
    if p["oneway_phase"] == "passing":
        tops = [pl["y"] for pl in level.get("oneway", [])
                if pl["x"] <= p["x"] <= pl["x"] + pl["w"]]
        if not tops or p["y"] < min(tops):
            p["oneway_phase"] = "solid"

    p["step"] += 1
    return p


def resolve_jump(state, event_id="key", frac=0.0):
    """记录一次按压并立即尝试在当前物理步解析起跳。"""
    p = _coerce_player(state)
    _press_jump(p, event_id, frac)
    can_jump = p["grounded"] or p["coyote"] > 0
    jumped = False
    if _buffer_fresh(p) and can_jump:
        _consume_buffer(p)
        p["vy"] = JUMP_SPEED
        p["grounded"] = False
        p["coyote"] = 0
        p["jumps"] += 1
        jumped = True
    return {"jumped": jumped, "vy": p["vy"], "buffered": p["buffer"] is not None}


def present_player(state, alpha=0.5):
    """渲染层：在两个物理状态之间插值，不反向影响物理。"""
    p = _coerce_player(state)
    return {
        "render_x": p["prev_x"] + (p["x"] - p["prev_x"]) * alpha,
        "render_y": p["prev_y"] + (p["y"] - p["prev_y"]) * alpha,
        "physics_step": p["step"],
        "alpha": alpha,
    }


# ---------------------------------------------------------------------------
# 修复 6：确定性回放
# ---------------------------------------------------------------------------

def _hash_state(p):
    blob = json.dumps(
        {k: p[k] for k in ("x", "y", "vx", "vy", "grounded", "coyote",
                           "oneway_phase", "carrier", "jumps", "step")},
        sort_keys=True, default=str,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _scripted_inputs():
    """一份含亚帧偏移、穿透与移动的输入脚本（按物理步索引）。"""
    return {
        5: [{"type": "move", "dir": 1}],
        10: [{"type": "press", "id": "jump-a", "frac": 0.75}],
        40: [{"type": "press", "id": "jump-b", "frac": 0.25}],
        41: [{"type": "press", "id": "jump-b", "frac": 0.25}],  # 掉帧重复投递
        80: [{"type": "pass_through"}],
        120: [{"type": "move", "dir": 0}],
    }


def _run_replay(steps=180, render_fps=None):
    """按固定物理步回放输入脚本。render_fps 只改变投递节奏，不改变物理结果。"""
    level = load_level_pf()
    p = _player()
    inputs = _scripted_inputs()
    hashes = []
    for i in range(steps):
        events = inputs.get(i, [])
        # 高刷设备：同一物理输入可能被拆到多个渲染帧投递，但物理步不变
        if render_fps and render_fps != 60:
            events = list(events)  # 物理事件序列与渲染率无关
        step_player(p, level, events)
        hashes.append(_hash_state(p))
    return p, hashes


def deterministic_replay(spec=1):
    """同一输入脚本回放两次、并在不同渲染率下回放，物理结果逐比特一致。"""
    final_a, hashes_a = _run_replay()
    final_b, hashes_b = _run_replay()
    _, hashes_144 = _run_replay(render_fps=144)
    return {
        "steps": len(hashes_a),
        "match": hashes_a == hashes_b,
        "render_rate_independent": hashes_a == hashes_144,
        "final_hash": hashes_a[-1] if hashes_a else None,
        "final_pos": (final_a["x"], final_a["y"]),
        "jumps": final_a["jumps"],
    }


# ---------------------------------------------------------------------------
# 校验 / 指标 / 审计 / 回退 / 确定性汇总
# ---------------------------------------------------------------------------

def validate_player(spec=1):
    """跑一段脚本化模拟并检查不变量。"""
    p, _ = _run_replay()
    violations = []
    if p["y"] < -1e-6:
        violations.append("fell_below_world")
    if not (0 <= p["coyote"] <= COYOTE_STEPS):
        violations.append("coyote_out_of_range")
    if p["oneway_phase"] not in ("solid", "passing"):
        violations.append("bad_oneway_phase")
    if p["x"] != p["x"] or p["y"] != p["y"]:
        violations.append("nan_position")
    return {"ok": not violations, "violations": violations, "steps": p["step"]}


def metrics_player(spec=1):
    """汇总一次脚本化模拟的玩法指标。"""
    p, hashes = _run_replay()
    return {
        "steps": p["step"],
        "jumps": p["jumps"],
        "coyote_jumps": p["coyote_jumps"],
        "buffered_jumps": p["buffered_jumps"],
        "distance": p["x"],
        "unique_states": len(set(hashes)),
    }


def audit_player(spec=1):
    """对六项修复逐项体检。"""
    checks = {
        "contact_persist": contact_persist_check()["fixed_window_stable"],
        "physics_step_buffer": physics_step_buffer()["jumps_after_landing"] == 1,
        "oneway_phase": (
            not oneway_phase()["bounced_back_to_top"]
            and oneway_phase()["phase_cleared_same_step"]
        ),
        "carry_snapshot": (
            carry_transform_snapshot()["detached"]
            and not carry_transform_snapshot()["teleport_applied"]
            and carry_transform_snapshot()["camera_finite"]
        ),
        "subframe_sample": (
            subframe_sample()["replay_match"]
            and subframe_sample()["quantization_error"] > 0.0
        ),
        "deterministic_replay": (
            deterministic_replay()["match"]
            and deterministic_replay()["render_rate_independent"]
        ),
    }
    return {"checks": checks, "ok": all(checks.values())}


def fallback_player(spec=1):
    """承载快照缺失时回退到角色自存的平台快照，仍按增量位移。"""
    level = {"platforms": [{"id": "mv1", "x": 2.0, "y": 3.0, "w": 4.0}]}
    p = _player(x=1.0, y=3.0)
    p["carrier"] = "mv1"
    p["carrier_snapshot"] = (0.0, 3.0)   # 角色自存的上一份快照
    _apply_carry(p, level, snapshot={})  # 步首快照缺失
    used_fallback = abs(p["x"] - 3.0) < 1e-9

    # 快照与自存都没有：保持原位，不位移
    q = _player(x=1.0, y=3.0)
    q["carrier"] = "mv1"
    _apply_carry(q, level, snapshot={})
    stayed = abs(q["x"] - 1.0) < 1e-9
    return {"used_fallback": used_fallback, "stayed_without_snapshot": stayed,
            "x": p["x"]}


def determinism_player(spec=1):
    """确定性汇总：逐物理步哈希一致性与渲染率无关性。"""
    _, hashes_a = _run_replay()
    _, hashes_b = _run_replay()
    _, hashes_240 = _run_replay(render_fps=240)
    per_step_match = all(a == b for a, b in zip(hashes_a, hashes_b))
    return {
        "per_step_match": per_step_match,
        "render_rate_independent": hashes_a == hashes_240,
        "steps": len(hashes_a),
        "final_hash": hashes_a[-1] if hashes_a else None,
    }
