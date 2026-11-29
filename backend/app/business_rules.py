"""矿山安全监察管理平台 — 跨模块业务规则引擎。

实现10条真实跨模块数据流、业务规则校验和3类岗位准入规则。
所有规则通过 store 读写内存数据，不引入外部依赖。
"""
from __future__ import annotations

import threading
from datetime import date, datetime, timedelta
from typing import Any

from app.store import store


# ---------------------------------------------------------------------------
# Gas concentration thresholds
# ---------------------------------------------------------------------------
GAS_ALERT_THRESHOLD = 1.0        # 瓦斯浓度 >= 1.0% 触发预警
GAS_EMERGENCY_THRESHOLD = 1.5    # 瓦斯浓度 >= 1.5% 触发紧急停产
CO_ALERT_THRESHOLD = 24          # 一氧化碳 >= 24ppm 触发报警

# License expiry window
LICENSE_EXPIRY_WARNING_DAYS = 30

# Rectification deadline tolerance
RECTIFY_OVERDUE_DAYS = 0         # 超过整改期限即标记逾期


# ===========================================================================
# Cross-module flow 1: 矿山登记 → 证照管理 → 井巷设计
# ===========================================================================

def flow_mine_to_license(mine_id: int) -> dict[str, Any]:
    """检查矿山登记状态以决定证照管理是否可确认。"""
    mine = store.find("mine_register", mine_id)
    if mine is None:
        return {"ok": False, "message": f"矿山 {mine_id} 不存在", "mine": None}
    if mine.get("status") != "已确认":
        return {"ok": False, "message": f"矿山 {mine.get('矿山名称')} 尚未确认，无法颁发证照", "mine": mine}
    return {"ok": True, "message": "", "mine": mine}


def flow_license_to_shaft(mine_id: int) -> dict[str, Any]:
    """井巷设计前提：矿山已确认且持有效证照。"""
    mine_result = flow_mine_to_license(mine_id)
    if not mine_result["ok"]:
        return mine_result
    # 检查有效证照（通过 mine_id 字段匹配）
    licenses = [
        row for row in store.rows("license_mgr")
        if row.get("mine_id") == mine_id and row.get("status") == "已确认"
    ]
    if not licenses:
        return {"ok": False, "message": f"矿山没有有效证照，无法进行井巷设计", "mine": mine_result["mine"]}
    return {"ok": True, "message": "", "mine": mine_result["mine"], "licenses": licenses}


# ===========================================================================
# Cross-module flow 2: 井巷设计 → 通风系统 → 瓦斯监测
# ===========================================================================

def flow_shaft_to_ventilation(shaft_id: int) -> dict[str, Any]:
    """通风系统仅对井巷设计中已确认的巷道生效。"""
    shaft = store.find("shaft_plan", shaft_id)
    if shaft is None:
        return {"ok": False, "message": f"巷道方案 {shaft_id} 不存在"}
    if shaft.get("status") != "已确认":
        return {"ok": False, "message": f"巷道方案 {shaft.get('巷道类型')} 尚未确认"}
    return {"ok": True, "message": "", "shaft": shaft}


def flow_ventilation_to_gas(vent_id: int) -> dict[str, Any]:
    """瓦斯监测点引用通风分区，仅已确认通风方案有效。"""
    vent = store.find("ventilation", vent_id)
    if vent is None:
        return {"ok": False, "message": f"通风方案 {vent_id} 不存在"}
    if vent.get("status") != "已确认":
        return {"ok": False, "message": f"通风方案尚未确认"}
    return {"ok": True, "message": "", "ventilation": vent}


# ===========================================================================
# Cross-module flow 3: 瓦斯监测 → 巡检计划 → 巡检记录
# ===========================================================================

def check_gas_thresholds() -> list[dict[str, Any]]:
    """检查所有已确认的瓦斯监测记录，返回超阈值记录列表。"""
    alerts: list[dict[str, Any]] = []
    for row in store.rows("gas_monitor"):
        if row.get("status") != "已确认":
            continue
        try:
            gas_val = float(str(row.get("瓦斯浓度", "0")).replace("%", ""))
        except ValueError:
            gas_val = 0
        try:
            co_val = float(str(row.get("一氧化碳", "0")))
        except ValueError:
            co_val = 0

        level = "normal"
        if gas_val >= GAS_EMERGENCY_THRESHOLD:
            level = "emergency"
        elif gas_val >= GAS_ALERT_THRESHOLD:
            level = "alert"
        elif co_val >= CO_ALERT_THRESHOLD:
            level = "co_alert"

        if level != "normal":
            alerts.append({**row, "alert_level": level, "gas_value": gas_val, "co_value": co_val})
    return alerts


def gas_trigger_inspect_plan(gas_id: int) -> dict[str, Any]:
    """瓦斯超阈值自动生成巡检计划。"""
    gas = store.find("gas_monitor", gas_id)
    if gas is None:
        return {"ok": False, "message": f"监测记录 {gas_id} 不存在"}
    if gas.get("status") != "已确认":
        return {"ok": False, "message": "监测记录未确认"}

    try:
        gas_val = float(str(gas.get("瓦斯浓度", "0")).replace("%", ""))
    except ValueError:
        gas_val = 0

    if gas_val < GAS_ALERT_THRESHOLD:
        return {"ok": False, "message": f"瓦斯浓度 {gas_val}% 未达预警阈值"}

    # 自动生成巡检计划
    plans = store.rows("inspect_plan")
    new_id = max((int(row.get("id", 0)) for row in plans), default=0) + 1
    plan = {
        "id": new_id,
        "巡检区域": f"{gas.get('监测位置', '')} 瓦斯预警巡检",
        "巡检项目": "瓦斯浓度、一氧化碳浓度、通风状态",
        "计划日期": date.today().isoformat(),
        "检查班组": "安监班组A",
        "登记编号": f"INSP-G{gas_id}",
        "负责人": gas.get("负责人", "安监员"),
        "生效版本": "v1",
        "备注说明": f"由瓦斯监测记录 {gas_id} 自动触发（浓度 {gas_val}%）",
        "status": "已确认",
        "pending": False,
        "abnormal": gas_val >= GAS_EMERGENCY_THRESHOLD,
        "trigger_gas_id": gas_id,
    }
    plans.append(plan)
    return {"ok": True, "message": f"已自动生成巡检计划 {new_id}", "plan": plan}


# ===========================================================================
# Cross-module flow 4: 巡检记录 → 隐患整改
# ===========================================================================

def inspect_log_to_hazard(log_id: int) -> dict[str, Any]:
    """巡检记录中检查结论为不合格时，自动生成隐患整改记录。"""
    log = store.find("inspect_log", log_id)
    if log is None:
        return {"ok": False, "message": f"巡检记录 {log_id} 不存在"}
    if log.get("status") != "已确认":
        return {"ok": False, "message": "巡检记录未确认"}

    conclusion = str(log.get("检查结论", ""))
    if "合格" in conclusion and "不合格" not in conclusion:
        return {"ok": False, "message": "巡检结论合格，无需生成隐患"}

    # 自动创建隐患整改
    hazards = store.rows("hazard_rectify")
    new_id = max((int(row.get("id", 0)) for row in hazards), default=0) + 1
    hazard = {
        "id": new_id,
        "隐患描述": f"{log.get('检查点位', '')}：{log.get('问题描述', '检查不合格')}",
        "风险等级": "高风险" if log.get("abnormal") else "中风险",
        "整改措施": "立即停止作业，进行隐患排查与整改",
        "整改期限": (date.today() + timedelta(days=7)).isoformat(),
        "登记编号": f"HAZA-L{log_id}",
        "负责人": log.get("负责人", "安监员"),
        "生效版本": "v1",
        "备注说明": f"由巡检记录 {log_id} 自动生成",
        "status": "草稿",
        "pending": True,
        "abnormal": log.get("abnormal", False),
        "source_inspect_log_id": log_id,
    }
    hazards.append(hazard)
    return {"ok": True, "message": f"已自动生成隐患整改 {new_id}", "hazard": hazard}


# ===========================================================================
# Cross-module flow 5: 隐患整改 → 整改验收
# ===========================================================================

def verify_hazard_rectify(hazard_id: int) -> dict[str, Any]:
    """整改验收关联隐患整改，每个隐患只能验收一次。"""
    hazard = store.find("hazard_rectify", hazard_id)
    if hazard is None:
        return {"ok": False, "message": f"隐患单 {hazard_id} 不存在"}
    if hazard.get("status") != "已确认":
        return {"ok": False, "message": "隐患尚未整改完成，不可验收"}

    # 检查是否已有验收记录
    for row in store.rows("rectify_verify"):
        if str(row.get("登记编号", "")) == f"RECT-H{hazard_id}":
            return {"ok": False, "message": f"隐患单 {hazard_id} 已有验收记录", "existing": row}

    return {"ok": True, "message": "", "hazard": hazard}


# ===========================================================================
# Cross-module flow 6: 应急预案 → 演练记录 → 安全培训
# ===========================================================================

def flow_plan_to_drill(plan_id: int) -> dict[str, Any]:
    """演练记录关联应急预案，仅已确认预案可执行演练。"""
    plan = store.find("emergency_plan", plan_id)
    if plan is None:
        return {"ok": False, "message": f"应急预案 {plan_id} 不存在"}
    if plan.get("status") != "已确认":
        return {"ok": False, "message": "应急预案尚未确认"}
    return {"ok": True, "message": "", "plan": plan}


def drill_to_training(drill_id: int) -> dict[str, Any]:
    """演练评估得分低于60分或参演人数不足时，建议安排安全培训。"""
    drill = store.find("drill_record", drill_id)
    if drill is None:
        return {"ok": False, "message": f"演练记录 {drill_id} 不存在"}
    if drill.get("status") != "已确认":
        return {"ok": False, "message": "演练记录未确认"}

    try:
        score = float(str(drill.get("评估得分", "0")))
    except ValueError:
        score = 0

    try:
        participants = int(str(drill.get("参演人数", "0")))
    except ValueError:
        participants = 0

    needs_training = score < 60 or participants < 10
    reason = ""
    if score < 60:
        reason += f"演练得分 {score} 低于60分；"
    if participants < 10:
        reason += f"参演人数 {participants} 不足10人；"

    return {
        "ok": True,
        "needs_training": needs_training,
        "reason": reason.strip("；"),
        "drill": drill,
    }


# ===========================================================================
# Cross-module flow 7: 设备检测 → 物资供应
# ===========================================================================

def equip_inspect_to_supply(inspect_id: int) -> dict[str, Any]:
    """设备检测不合格时自动生成物资供应申请。"""
    insp = store.find("equip_inspect", inspect_id)
    if insp is None:
        return {"ok": False, "message": f"检测记录 {inspect_id} 不存在"}
    if insp.get("status") != "已确认":
        return {"ok": False, "message": "检测记录未确认"}

    result = str(insp.get("检测结果", ""))
    if "合格" in result and "不合格" not in result:
        return {"ok": False, "message": "设备检测合格，无需补充物资"}

    # 自动生成物资申请
    supplies = store.rows("supply_chain")
    new_id = max((int(row.get("id", 0)) for row in supplies), default=0) + 1
    supply = {
        "id": new_id,
        "物资名称": f"{insp.get('设备名称', '')} 备件及维修材料",
        "规格型号": f"检测问题: {result}",
        "申请数量": 1,
        "紧急程度": "紧急" if insp.get("abnormal") else "普通",
        "登记编号": f"SUPP-E{inspect_id}",
        "负责人": insp.get("负责人", "矿长"),
        "生效版本": "v1",
        "备注说明": f"由设备检测记录 {inspect_id} 自动生成",
        "status": "草稿",
        "pending": True,
        "abnormal": insp.get("abnormal", False),
        "source_equip_inspect_id": inspect_id,
    }
    supplies.append(supply)
    return {"ok": True, "message": f"已自动生成物资申请 {new_id}", "supply": supply}


# ===========================================================================
# Cross-module flow 8: 事故上报 → 隐患整改 → 闭坑审查
# ===========================================================================

def accident_to_hazard(accident_id: int) -> dict[str, Any]:
    """事故上报后自动创建相关隐患整改项。"""
    acc = store.find("accident_log", accident_id)
    if acc is None:
        return {"ok": False, "message": f"事故记录 {accident_id} 不存在"}
    if acc.get("status") != "已确认":
        return {"ok": False, "message": "事故记录未确认"}

    hazards = store.rows("hazard_rectify")
    new_id = max((int(row.get("id", 0)) for row in hazards), default=0) + 1
    hazard = {
        "id": new_id,
        "隐患描述": f"事故 {acc.get('事故类型', '')} 相关隐患排查 ({acc.get('初步原因', '')})",
        "风险等级": "高风险",
        "整改措施": f"针对事故原因 {acc.get('初步原因', '')} 进行全面排查整改",
        "整改期限": (date.today() + timedelta(days=3)).isoformat(),
        "登记编号": f"HAZA-A{accident_id}",
        "负责人": acc.get("负责人", "安监员"),
        "生效版本": "v1",
        "备注说明": f"由事故记录 {accident_id} 自动生成",
        "status": "已确认",
        "pending": False,
        "abnormal": True,
        "source_accident_id": accident_id,
    }
    hazards.append(hazard)
    return {"ok": True, "message": f"已自动生成隐患整改 {new_id}", "hazard": hazard}


def check_closure_prerequisites(mine_id: int) -> dict[str, Any]:
    """闭坑审查前置条件检查（分矿）。

    隐患、事故、环评均按矿山归属核验，不再把不同矿山的记录混在一起：
    一矿存在未达标环评时，不再挡下另一矿的闭坑审核入口。
    """
    mine_id = _as_mine_id(mine_id)
    mine = store.find("mine_register", mine_id) if mine_id is not None else None
    if mine is None:
        return {
            "ok": False,
            "message": f"矿山 {mine_id} 不存在",
            "mine_id": mine_id,
            "can_close": False,
            "blockers": [f"矿山 {mine_id} 不存在"],
        }

    # 1) 本矿隐患整改必须已完成
    open_hazards = [
        row for row in store.rows("hazard_rectify")
        if _as_mine_id(row.get("mine_id")) == mine_id
        and row.get("status") in ("草稿", "待确认")
    ]

    # 2) 本矿是否有未处理事故
    open_accidents = [
        row for row in store.rows("accident_log")
        if _as_mine_id(row.get("mine_id")) == mine_id
        and row.get("status") not in ("已确认", "已撤回")
    ]

    # 3) 本矿环评记录是否全部达标（与环境影响模块共用同一份分矿证据）
    evidence = mine_env_evidence(mine_id)
    env_failures = evidence["non_compliant_records"]

    can_close = len(open_hazards) == 0 and len(open_accidents) == 0 and len(env_failures) == 0

    blockers: list[str] = []
    if open_hazards:
        blockers.append(f"有 {len(open_hazards)} 条隐患未整改完成")
    if open_accidents:
        blockers.append(f"有 {len(open_accidents)} 条事故未结案")
    if env_failures:
        blockers.append(f"有 {len(env_failures)} 条环评不达标")

    return {
        "ok": True,
        "mine_id": mine_id,
        "mine_name": mine.get("矿山名称"),
        "can_close": can_close,
        "blockers": blockers,
        "open_hazards": len(open_hazards),
        "open_accidents": len(open_accidents),
        "env_failures": len(env_failures),
        "env_evidence": evidence,
        "unattributed_env": len(evidence["unattributed"]),
    }


# ===========================================================================
# Cross-module flow 9: 环境影响 → 闭坑审查（分矿达标核验）
# ===========================================================================

# 环评证据锁：审核与更正互斥，保证一笔审核只用一轮证据计算达标数和原因，
# 环评更正与审核并发时不会算出一半新一半旧的混杂结果。
ENV_EVIDENCE_LOCK = threading.RLock()

# 内部台账表（下划线前缀，不参与业务模块统计）
RECEIPT_TABLE = "_closure_receipts"          # 前置核验/闭坑审核回执
CORRECTION_TABLE = "_env_corrections"        # 环境补正清单
CORRECTION_LOG_TABLE = "_env_correction_log"  # 环评更正日志
RECEIPT_SCHEMA = "closure-receipt/v1"


def _as_mine_id(value: Any) -> int | None:
    """把归属字段归一成 int；缺失或无法识别时返回 None。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def _mine_name(mine_id: int | None) -> str:
    mine = store.find("mine_register", mine_id) if mine_id is not None else None
    return str(mine.get("矿山名称")) if mine else f"矿山{mine_id}"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _project_env_record(row: dict[str, Any]) -> dict[str, Any]:
    """把环评记录投影成证据快照，后续更正不会串改已留存的证据。"""
    return {
        "id": row.get("id"),
        "登记编号": row.get("登记编号"),
        "影响因子": row.get("影响因子"),
        "监测频率": row.get("监测频率"),
        "达标状况": row.get("达标状况"),
        "治理措施": row.get("治理措施"),
        "负责人": row.get("负责人"),
        "生效版本": row.get("生效版本"),
        "status": row.get("status"),
        "mine_id": _as_mine_id(row.get("mine_id")),
    }


def mine_env_evidence(mine_id: int) -> dict[str, Any]:
    """分矿环评达标证据：闭坑审查与环境影响两处共用同一份证据。

    只统计本矿已确认的环评记录；草稿/待确认/已撤回不作为达标证据。
    缺少归属（或归属矿山不存在）的记录不计入任何矿山，单独列出以便回查补正。
    """
    mine_id = _as_mine_id(mine_id)
    rows = [_project_env_record(row) for row in list(store.rows("env_impact"))]
    mine_rows = [row for row in rows if row["mine_id"] == mine_id]
    confirmed = [row for row in mine_rows if row.get("status") == "已确认"]
    compliant = [
        row for row in confirmed
        if str(row.get("达标状况") or "").strip() == "达标"
    ]
    non_compliant = [
        row for row in confirmed
        if str(row.get("达标状况") or "").strip() != "达标"
    ]
    excluded = [row for row in mine_rows if row.get("status") != "已确认"]
    unattributed = [
        row for row in rows
        if row["mine_id"] is None
        or store.find("mine_register", row["mine_id"]) is None
    ]
    return {
        "mine_id": mine_id,
        "mine_name": _mine_name(mine_id),
        "total": len(confirmed),
        "compliant": len(compliant),
        "non_compliant": len(non_compliant),
        "can_proceed": len(non_compliant) == 0,
        "records": confirmed,
        "non_compliant_records": non_compliant,
        "excluded_records": excluded,
        "unattributed": unattributed,
        "snapshot_at": _now(),
    }


def env_for_closure(mine_id: int) -> dict[str, Any]:
    """指定矿山的环评达标汇总：与闭坑审核使用同一份分矿证据。"""
    evidence = mine_env_evidence(mine_id)
    return {
        "ok": True,
        "mine_id": evidence["mine_id"],
        "mine_name": evidence["mine_name"],
        "total": evidence["total"],
        "compliant": evidence["compliant"],
        "non_compliant": evidence["non_compliant"],
        "can_proceed": evidence["can_proceed"],
        "records": evidence["records"],
        "non_compliant_records": evidence["non_compliant_records"],
        "unattributed": evidence["unattributed"],
        "snapshot_at": evidence["snapshot_at"],
    }


def submit_closure_prereq_receipt(mine_id: int) -> dict[str, Any]:
    """审核员提交闭坑前置核验回执：分矿核验并留存当时的环评材料。"""
    with ENV_EVIDENCE_LOCK:
        check = check_closure_prerequisites(mine_id)
        if not check.get("ok"):
            return check
        receipts = store.rows(RECEIPT_TABLE)
        receipt = {
            "id": _next_id(receipts),
            "schema": RECEIPT_SCHEMA,
            "kind": "前置核验",
            "mine_id": check["mine_id"],
            "mine_name": check["mine_name"],
            "closure_id": None,
            "can_close": check["can_close"],
            "can_proceed": check["env_evidence"]["can_proceed"],
            "blockers": check["blockers"],
            "reasons": check["blockers"],
            "evidence": check["env_evidence"],
            "created_at": _now(),
        }
        receipts.append(receipt)
    return {
        "ok": True,
        "message": f"{check['mine_name']}前置核验回执已提交（回执#{receipt['id']}）",
        "receipt": receipt,
    }


def audit_closure(closure_id: int, receipt_id: int | None = None) -> dict[str, Any]:
    """闭坑审核：按分矿环评达标核验实际放行或打回，并留存审核回执。

    - 回执归属校验：提交的前置核验回执必须属于本矿，拿他矿的回执一律退回；
    - 一轮证据：达标数与打回原因由同一次证据快照计算，更正并发不混杂；
    - 打回结果同步环境补正清单，环境负责人据此重新提交原记录。
    """
    closure = store.find("closure_audit", closure_id)
    if closure is None:
        return {"ok": False, "message": f"闭坑方案 {closure_id} 不存在或已归档"}
    if closure.get("status") == "已撤回":
        return {"ok": False, "message": f"闭坑方案 {closure_id} 已撤回，不能审核"}
    mine_id = _as_mine_id(closure.get("mine_id"))
    if mine_id is None:
        return {"ok": False, "message": f"闭坑方案 {closure_id} 缺少矿山归属，无法审核"}
    mine_name = _mine_name(mine_id)

    prereq = None
    if receipt_id is not None:
        prereq = next(
            (r for r in store.rows(RECEIPT_TABLE) if int(r.get("id", 0)) == receipt_id),
            None,
        )
        if prereq is None:
            return {"ok": False, "message": f"前置核验回执 {receipt_id} 不存在"}
        if _as_mine_id(prereq.get("mine_id")) != mine_id:
            return {
                "ok": False,
                "message": (
                    f"前置核验回执#{receipt_id}属于{prereq.get('mine_name')}，"
                    f"与本闭坑方案所属{mine_name}不符，退回"
                ),
                "entry": closure,
            }

    with ENV_EVIDENCE_LOCK:
        evidence = mine_env_evidence(mine_id)  # 一轮证据，全笔审核共用
        failures = evidence["non_compliant_records"]
        reasons = [
            f"{rec.get('影响因子')}（{rec.get('登记编号')}）达标状况为「{rec.get('达标状况')}」"
            for rec in failures
        ]
        can_proceed = evidence["can_proceed"]
        if can_proceed:
            closure["status"] = "已确认"
            closure["pending"] = True
            closure["abnormal"] = False
            decision = "放行"
            message = (
                f"闭坑方案已审核闭坑：{mine_name}分矿环评核验 "
                f"{evidence['compliant']}/{evidence['total']} 达标"
            )
        else:
            closure["status"] = "草稿"
            closure["pending"] = True
            closure["abnormal"] = True
            decision = "打回"
            message = (
                f"闭坑审核打回：{mine_name}有 {len(failures)} 条环评未达标"
                f"（{'；'.join(reasons)}），已同步环境补正清单"
            )
        receipts = store.rows(RECEIPT_TABLE)
        receipt = {
            "id": _next_id(receipts),
            "schema": RECEIPT_SCHEMA,
            "kind": "闭坑审核",
            "mine_id": mine_id,
            "mine_name": mine_name,
            "closure_id": closure_id,
            "prereq_receipt_id": prereq.get("id") if prereq else None,
            "decision": decision,
            "can_proceed": can_proceed,
            "reasons": reasons,
            "evidence": evidence,
            "created_at": _now(),
        }
        receipts.append(receipt)
        if not can_proceed:
            _sync_env_corrections(evidence, receipt)
    return {
        "ok": can_proceed,
        "message": message,
        "entry": closure,
        "receipt": receipt,
        "evidence": evidence,
    }


def _sync_env_corrections(evidence: dict[str, Any], receipt: dict[str, Any]) -> None:
    """闭坑审核打回时，把本矿未达标环评记录同步到环境补正清单。"""
    corrections = store.rows(CORRECTION_TABLE)
    now = _now()
    for rec in evidence["non_compliant_records"]:
        reason = f"闭坑审核打回（回执#{receipt['id']}）：达标状况「{rec.get('达标状况')}」"
        # 该记录此刻未达标，历史补正项必然仍未解决，直接更新而非重复登记
        existing = next(
            (c for c in corrections if c.get("env_id") == rec.get("id")),
            None,
        )
        if existing is not None:
            existing.update({
                "receipt_id": receipt["id"],
                "reason": reason,
                "resolved": False,
                "updated_at": now,
            })
            continue
        corrections.append({
            "id": _next_id(corrections),
            "env_id": rec.get("id"),
            "mine_id": evidence["mine_id"],
            "mine_name": evidence["mine_name"],
            "影响因子": rec.get("影响因子"),
            "登记编号": rec.get("登记编号"),
            "负责人": rec.get("负责人"),
            "reason": reason,
            "source": "closure_audit",
            "receipt_id": receipt["id"],
            "resolved": False,
            "created_at": now,
            "resolved_at": None,
        })


def env_correction_list(mine_id: int | None = None) -> dict[str, Any]:
    """环境补正清单：审核打回同步的补正项 + 缺少归属待补正的记录。

    补正项状态按原记录现时结果派生：原记录重新提交并确认达标后自动销号。
    """
    mine_id = _as_mine_id(mine_id) if mine_id is not None else None
    items: list[dict[str, Any]] = []
    for entry in store.rows(CORRECTION_TABLE):
        env = store.find("env_impact", int(entry.get("env_id", 0) or 0))
        resolved = bool(
            env is not None
            and env.get("status") == "已确认"
            and str(env.get("达标状况") or "").strip() == "达标"
        )
        item = dict(entry)
        item["resolved"] = resolved
        item["现时达标状况"] = env.get("达标状况") if env else None
        item["现时状态"] = env.get("status") if env else None
        if resolved and not item.get("resolved_at"):
            item["resolved_at"] = _now()
        if mine_id is None or _as_mine_id(item.get("mine_id")) == mine_id:
            items.append(item)
    return {
        "ok": True,
        "mine_id": mine_id,
        "items": items,
        "pending": sum(1 for item in items if not item["resolved"]),
        "unattributed": unattributed_env_records(),
    }


def unattributed_env_records() -> list[dict[str, Any]]:
    """缺少矿山归属（或归属矿山不存在）的环评记录，供回查补正。"""
    result: list[dict[str, Any]] = []
    for row in store.rows("env_impact"):
        mid = _as_mine_id(row.get("mine_id"))
        if mid is None or store.find("mine_register", mid) is None:
            result.append({
                "id": row.get("id"),
                "登记编号": row.get("登记编号"),
                "影响因子": row.get("影响因子"),
                "达标状况": row.get("达标状况"),
                "负责人": row.get("负责人"),
                "status": row.get("status"),
                "mine_id": row.get("mine_id"),
                "reason": "缺少矿山归属" if mid is None else f"归属矿山 {mid} 不存在",
            })
    return result


def correct_env_record(
    env_id: int,
    changes: dict[str, Any],
    reason: str = "",
    corrected_by: str | None = None,
) -> dict[str, Any]:
    """环评更正/归属补正：更正原记录并写更正日志，环境负责人据此重新提交。

    更正只改原记录，历史审核回执仍保留当时的环评材料；
    更正生效后的新审查核对现时结果。
    """
    env = store.find("env_impact", env_id)
    if env is None:
        return {"ok": False, "message": f"环评记录 {env_id} 不存在或已归档"}
    allowed = ("影响因子", "监测频率", "达标状况", "治理措施", "备注说明")
    with ENV_EVIDENCE_LOCK:
        log_changes: list[dict[str, Any]] = []
        for field in allowed:
            if field in changes and changes[field] is not None:
                new_value = str(changes[field]).strip()
                if new_value and new_value != str(env.get(field) or ""):
                    log_changes.append({"field": field, "old": env.get(field), "new": new_value})
                    env[field] = new_value
        if "mine_id" in changes and changes["mine_id"] is not None:
            new_mine = _as_mine_id(changes["mine_id"])
            if new_mine is None or store.find("mine_register", new_mine) is None:
                return {"ok": False, "message": f"归属矿山 {changes['mine_id']} 不存在，补正被退回"}
            if new_mine != _as_mine_id(env.get("mine_id")):
                log_changes.append({"field": "mine_id", "old": env.get("mine_id"), "new": new_mine})
                env["mine_id"] = new_mine
        if not log_changes:
            return {"ok": False, "message": "没有需要更正的内容"}
        env["生效版本"] = _bump_version(env.get("生效版本"))
        if any(c["field"] == "达标状况" for c in log_changes) and env.get("status") == "已确认":
            env["abnormal"] = str(env.get("达标状况") or "").strip() != "达标"
        logs = store.rows(CORRECTION_LOG_TABLE)
        log = {
            "id": _next_id(logs),
            "env_id": env_id,
            "mine_id": _as_mine_id(env.get("mine_id")),
            "reason": reason or "环评更正",
            "corrected_by": corrected_by or env.get("负责人"),
            "changes": log_changes,
            "corrected_at": _now(),
        }
        logs.append(log)
    return {
        "ok": True,
        "message": f"环评记录 {env_id} 已更正并重新提交（{len(log_changes)} 项变更）",
        "entry": env,
        "correction": log,
    }


def _bump_version(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("v"):
        head, _, suffix = text[1:].partition(".")
        if head.isdigit() and suffix.isdigit():
            return f"v{head}.{int(suffix) + 1}"
    return f"{text or 'v1'}-c1"


def list_closure_receipts(mine_id: int | None = None) -> dict[str, Any]:
    """核验/审核回执列表，可按矿山过滤。"""
    mine_id = _as_mine_id(mine_id) if mine_id is not None else None
    items: list[dict[str, Any]] = []
    for receipt in store.rows(RECEIPT_TABLE):
        if mine_id is not None and _as_mine_id(receipt.get("mine_id")) != mine_id:
            continue
        evidence = receipt.get("evidence") or {}
        items.append({
            "id": receipt.get("id"),
            "kind": receipt.get("kind"),
            "mine_id": receipt.get("mine_id"),
            "mine_name": receipt.get("mine_name"),
            "closure_id": receipt.get("closure_id"),
            "decision": receipt.get("decision"),
            "can_proceed": receipt.get("can_proceed"),
            "non_compliant": evidence.get("non_compliant"),
            "created_at": receipt.get("created_at"),
        })
    return {"ok": True, "items": items, "total": len(items)}


def verify_closure_receipt(receipt_id: int) -> dict[str, Any]:
    """核对审核/核验回执：用回执留存的当时环评材料重算结论，并对照现时结果。

    历史回执按当时的材料核对，不受后续更正影响；现时结果单独返回供对照。
    """
    receipt = next(
        (r for r in store.rows(RECEIPT_TABLE) if int(r.get("id", 0)) == receipt_id),
        None,
    )
    if receipt is None:
        return {"ok": False, "message": f"回执 {receipt_id} 不存在"}
    evidence = receipt.get("evidence") or {}
    records = evidence.get("records", [])
    non_compliant = [
        rec for rec in records
        if str(rec.get("达标状况") or "").strip() != "达标"
    ]
    recomputed_can_proceed = len(non_compliant) == 0
    consistent = (
        recomputed_can_proceed == bool(receipt.get("can_proceed"))
        and len(non_compliant) == int(evidence.get("non_compliant", -1))
        and len(records) == int(evidence.get("total", -2))
    )
    current = mine_env_evidence(receipt.get("mine_id"))
    return {
        "ok": True,
        "receipt_id": receipt_id,
        "kind": receipt.get("kind"),
        "mine_id": receipt.get("mine_id"),
        "mine_name": receipt.get("mine_name"),
        "closure_id": receipt.get("closure_id"),
        "decision": receipt.get("decision"),
        "consistent": consistent,
        "message": "回执与当时环评材料核对一致" if consistent else "回执与当时环评材料不符",
        "evidence_at_review": evidence,
        "current_evidence": current,
        "verified_at": _now(),
    }


# ===========================================================================
# Cross-module flow 10: 班前会管理 → 巡检计划
# ===========================================================================

def foreman_to_inspect(foreman_id: int) -> dict[str, Any]:
    """根据班前会出勤情况分配巡检人员。"""
    foreman = store.find("foreman_shift", foreman_id)
    if foreman is None:
        return {"ok": False, "message": f"班前记录 {foreman_id} 不存在"}
    if foreman.get("status") != "已确认":
        return {"ok": False, "message": "班前记录未确认"}

    try:
        shift_enrollment = int(str(foreman.get("出勤人数", "0")))
    except ValueError:
        shift_enrollment = 0

    work_area = str(foreman.get("作业面", ""))

    if shift_enrollment < 3:
        return {"ok": False, "message": f"出勤人数 {shift_enrollment} 不足，无法分配巡检任务", "available": shift_enrollment}

    # 按出勤人数创建巡检计划
    inspect_teams = max(1, shift_enrollment // 3)
    plans = store.rows("inspect_plan")
    created: list[dict[str, Any]] = []
    for i in range(inspect_teams):
        new_id = max((int(row.get("id", 0)) for row in plans), default=0) + 1
        plan = {
            "id": new_id,
            "巡检区域": f"{work_area} 第{i+1}组区域",
            "巡检项目": "安全设施、通风状态、瓦斯浓度",
            "计划日期": date.today().isoformat(),
            "检查班组": f"班次{i+1}组",
            "登记编号": f"INSP-F{foreman_id}-{i+1}",
            "负责人": foreman.get("负责人", "安监员"),
            "生效版本": "v1",
            "备注说明": f"由班前会记录 {foreman_id} 出勤 {shift_enrollment} 人自动分配",
            "status": "已确认",
            "pending": False,
            "abnormal": False,
            "source_foreman_id": foreman_id,
        }
        plans.append(plan)
        created.append(plan)

    return {
        "ok": True,
        "message": f"已创建 {len(created)} 个巡检计划",
        "plans": created,
        "available": shift_enrollment,
    }


# ===========================================================================
# Business validation rules (independent validators)
# ===========================================================================

def validate_gas_threshold(values: dict[str, Any]) -> tuple[bool, str]:
    """校验瓦斯浓度阈值。"""
    gas_str = str(values.get("瓦斯浓度", "0")).replace("%", "")
    try:
        gas_val = float(gas_str)
    except ValueError:
        return False, "瓦斯浓度必须是数值"

    if gas_val >= GAS_EMERGENCY_THRESHOLD:
        return True, f"警报：瓦斯浓度 {gas_val}% 已达紧急停产阈值 {GAS_EMERGENCY_THRESHOLD}%"
    elif gas_val >= GAS_ALERT_THRESHOLD:
        return True, f"预警：瓦斯浓度 {gas_val}% 已达预警阈值 {GAS_ALERT_THRESHOLD}%"
    return True, "正常"


def check_license_expiry() -> list[dict[str, Any]]:
    """检查证照即将过期（30天以内）。"""
    expiring: list[dict[str, Any]] = []
    today = date.today()
    for row in store.rows("license_mgr"):
        if row.get("status") != "已确认":
            continue
        expiry_str = str(row.get("有效期至", ""))
        try:
            expiry = date.fromisoformat(expiry_str)
            days_left = (expiry - today).days
            if days_left <= LICENSE_EXPIRY_WARNING_DAYS:
                expiring.append({**row, "days_left": days_left})
        except ValueError:
            pass
    return expiring


def check_rectify_overdue() -> list[dict[str, Any]]:
    """检查逾期的隐患整改项。"""
    overdue: list[dict[str, Any]] = []
    today = date.today()
    for row in store.rows("hazard_rectify"):
        if row.get("status") in ("已撤回", "已确认"):
            continue
        deadline_str = str(row.get("整改期限", ""))
        try:
            deadline = date.fromisoformat(deadline_str)
            days_overdue = (today - deadline).days
            if days_overdue > RECTIFY_OVERDUE_DAYS:
                overdue.append({**row, "days_overdue": days_overdue})
        except ValueError:
            pass
    return overdue


def get_rectify_overview() -> dict[str, Any]:
    """隐患整改概览。"""
    rows = store.rows("hazard_rectify")
    drafted = sum(1 for r in rows if r.get("status") == "草稿")
    confirmed = sum(1 for r in rows if r.get("status") == "待确认")
    done = sum(1 for r in rows if r.get("status") == "已确认")
    overdue = check_rectify_overdue()
    return {
        "total": len(rows),
        "drafted": drafted,
        "in_progress": confirmed,
        "completed": done,
        "overdue": len(overdue),
    }


# ===========================================================================
# Dashboard / cross-module summary
# ===========================================================================

def cross_module_dashboard() -> dict[str, Any]:
    """跨模块综合看板。"""
    gas_alerts = check_gas_thresholds()
    expiring_licenses = check_license_expiry()
    overdue_rectify = check_rectify_overdue()

    # 闭坑前置核验按矿山分别统计，不再把各矿环评混在一起
    closure_mine_ids = sorted({
        mid for mid in (_as_mine_id(row.get("mine_id")) for row in store.rows("closure_audit"))
        if mid is not None
    })
    per_mine = [check_closure_prerequisites(mid) for mid in closure_mine_ids]
    closure_ready = bool(per_mine) and all(item["can_close"] for item in per_mine)
    closure_blockers = [
        f"{item['mine_name']}：{blocker}"
        for item in per_mine
        for blocker in item["blockers"]
    ]

    return {
        "gas_alerts": len(gas_alerts),
        "gas_alert_details": [
            {"id": a["id"], "location": a.get("监测位置"), "level": a["alert_level"],
             "gas": a.get("gas_value"), "co": a.get("co_value")}
            for a in gas_alerts
        ],
        "expiring_licenses": len(expiring_licenses),
        "expiring_license_details": [
            {"id": l["id"], "type": l.get("证照类型"), "days_left": l.get("days_left")}
            for l in expiring_licenses
        ],
        "overdue_rectifications": len(overdue_rectify),
        "overdue_details": [
            {"id": r["id"], "desc": r.get("隐患描述"), "days_overdue": r.get("days_overdue")}
            for r in overdue_rectify
        ],
        "closure_ready": closure_ready,
        "closure_blockers": closure_blockers,
    }


# ===========================================================================
# Persona / role access control
# ===========================================================================

PERSONA_MODULES = {
    "安监员": [
        "mine_register", "gas_monitor", "inspect_plan", "inspect_log",
        "hazard_rectify", "rectify_verify", "training_safe", "env_impact",
    ],
    "矿长": [
        "license_mgr", "emergency_plan", "drill_record", "foreman_shift",
        "accident_log", "supply_chain",
    ],
    "技术专家组": [
        "shaft_plan", "ventilation", "equip_inspect", "closure_audit",
    ],
}

PERSONA_DESC = {
    "安监员": "负责矿山登记、瓦斯监测、巡检计划与记录、隐患排查整改、安全培训和环境影响评估",
    "矿长": "负责证照管理、应急预案、演练记录、班前会管理、事故上报和物资供应审批",
    "技术专家组": "负责井巷设计审核、通风系统核定、设备检测和闭坑审查",
}


def persona_modules(persona: str) -> list[str]:
    """获取指定岗位可访问的模块列表。"""
    return PERSONA_MODULES.get(persona, [])


def check_persona_access(persona: str, module: str) -> bool:
    """检查指定岗位是否有准入规则访问某模块。"""
    return module in PERSONA_MODULES.get(persona, [])