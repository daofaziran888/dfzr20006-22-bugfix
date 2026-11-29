"""闭坑环评分矿核验的修复验收测试。

场景：西山（mine 1）核验开始时本矿全达标，青峰（mine 2）仍有未达标；
西山本次排水的更正随后到达，审核员提交前置核验回执；
分别办理两矿审核，更正与审核交错时只用一轮证据；
历史回执按当时材料核对，更正生效后的新审核核对现时结果。
"""
from __future__ import annotations

import threading

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "backend"))

from app import business_rules as br
from app.store import store


def _reload_store():
    """重新加载种子数据（各测试间独立）。"""
    import importlib
    import app.seed
    importlib.reload(app.seed)
    from app.store import store as s
    s._tables = {
        name: [dict(row) for row in rows]
        for name, rows in app.seed.SEED_ROWS.items()
    }
    return s


# ===========================================================================
# 分矿证据：闭坑与环评两处共用同一份证据
# ===========================================================================

class TestPerMineEnvEvidence:
    """分矿达标核验：不再把不同矿山的环评放在一起。"""

    def test_mine1_fully_compliant_mine2_not(self):
        """西山核验开始时本矿全达标，青峰仍有未达标。"""
        _reload_store()
        ev1 = br.mine_env_evidence(1)
        assert ev1["total"] == 3          # 地表水污染、扬尘、矿井排水（已确认）
        assert ev1["compliant"] == 3
        assert ev1["non_compliant"] == 0
        assert ev1["can_proceed"] is True

        ev2 = br.mine_env_evidence(2)
        assert ev2["non_compliant"] == 1  # 尾矿库渗漏不达标
        assert ev2["can_proceed"] is False

    def test_draft_record_not_counted_as_failure(self):
        """草稿/待监测记录不算未达标，责任矿不多出异常项。"""
        _reload_store()
        ev1 = br.mine_env_evidence(1)
        # 噪声记录仍是草稿，不作为达标证据，也不算未达标
        assert all(rec["影响因子"] != "噪声" for rec in ev1["records"])
        assert ev1["non_compliant"] == 0

    def test_prereq_check_not_cross_mine(self):
        """前置核验分矿：青峰未达标不再挡下西山的闭坑审核入口。"""
        _reload_store()
        check1 = br.check_closure_prerequisites(1)
        assert check1["env_failures"] == 0
        assert not any("环评" in blocker for blocker in check1["blockers"])

        check2 = br.check_closure_prerequisites(2)
        assert check2["env_failures"] == 1
        assert any("环评" in blocker for blocker in check2["blockers"])

    def test_closure_and_env_share_same_evidence(self):
        """闭坑前置核验与环评详情使用同一份分矿证据。"""
        _reload_store()
        from_closure = br.check_closure_prerequisites(1)["env_evidence"]
        from_env = br.env_for_closure(1)
        assert from_closure["total"] == from_env["total"]
        assert from_closure["compliant"] == from_env["compliant"]
        assert from_closure["non_compliant"] == from_env["non_compliant"]
        assert [r["id"] for r in from_closure["records"]] == [
            r["id"] for r in from_env["records"]
        ]


# ===========================================================================
# 闭坑审核：分矿达标核验实际放行或打回
# ===========================================================================

class TestClosureAuditPerMine:
    """分别办理两矿审核：放行与打回互不影响。"""

    def test_audit_mine1_approved_mine2_rejected(self):
        _reload_store()
        # 西山：本矿全达标 → 放行
        result1 = br.audit_closure(1)
        assert result1["ok"] is True
        assert result1["receipt"]["decision"] == "放行"
        assert result1["receipt"]["mine_id"] == 1
        assert store.find("closure_audit", 1)["status"] == "已确认"

        # 青峰：尾矿库渗漏未达标 → 打回，不影响西山已放行的结果
        result2 = br.audit_closure(2)
        assert result2["ok"] is False
        assert result2["receipt"]["decision"] == "打回"
        assert "尾矿库渗漏" in result2["message"]
        assert store.find("closure_audit", 2)["status"] == "草稿"
        assert store.find("closure_audit", 1)["status"] == "已确认"

    def test_rejection_syncs_env_correction_list(self):
        """打回结果同步环境补正清单，环境负责人据此重新提交原记录。"""
        _reload_store()
        br.audit_closure(2)
        corrections = br.env_correction_list(mine_id=2)
        assert corrections["pending"] == 1
        item = corrections["items"][0]
        assert item["env_id"] == 3
        assert item["负责人"] == "李安监"
        assert item["resolved"] is False

        # 环境负责人按补正清单更正原记录并重新提交
        fix = br.correct_env_record(
            3,
            {"达标状况": "达标", "治理措施": "坝体加固完成，渗滤液收集升级"},
            reason="按补正清单完成尾矿库治理",
        )
        assert fix["ok"] is True
        assert fix["entry"]["id"] == 3  # 原记录重新提交，不另起新记录

        corrections_after = br.env_correction_list(mine_id=2)
        assert corrections_after["pending"] == 0
        assert corrections_after["items"][0]["resolved"] is True

        # 补正后青峰审核放行
        assert br.audit_closure(2)["ok"] is True

    def test_other_mine_receipt_rejected(self):
        """拿他矿的前置核验回执仍应退回。"""
        _reload_store()
        receipt_m2 = br.submit_closure_prereq_receipt(2)["receipt"]
        result = br.audit_closure(1, receipt_id=receipt_m2["id"])
        assert result["ok"] is False
        assert "不符" in result["message"]
        assert "退回" in result["message"]
        # 退回不代表打回：闭坑方案状态不被改动
        assert store.find("closure_audit", 1)["status"] == "草稿"

    def test_matching_receipt_accepted(self):
        """本矿前置核验回执可用于本矿闭坑审核。"""
        _reload_store()
        prereq = br.submit_closure_prereq_receipt(1)
        assert prereq["receipt"]["evidence"]["non_compliant"] == 0
        result = br.audit_closure(1, receipt_id=prereq["receipt"]["id"])
        assert result["ok"] is True
        assert result["receipt"]["prereq_receipt_id"] == prereq["receipt"]["id"]

    def test_generic_action_uses_per_mine_check(self):
        """通用动作入口的「审核闭坑」同样走分矿达标核验。"""
        _reload_store()
        from app.services.closure_audit import ClosureAuditService
        svc = ClosureAuditService()
        entry, message = svc.run_action(2, "审核闭坑")
        assert entry is None
        assert "打回" in message
        assert store.find("closure_audit", 2)["abnormal"] is True

        entry1, _ = svc.run_action(1, "审核闭坑")
        assert entry1 is not None
        assert entry1["status"] == "已确认"


# ===========================================================================
# 更正与审核并发：只用一轮证据
# ===========================================================================

class TestCorrectionAuditConcurrency:
    """环评更正与审核并发时，只用一轮证据计算达标数和原因。"""

    def test_audit_reads_env_evidence_exactly_once(self):
        """一笔审核只取一轮环评证据。"""
        _reload_store()
        reads: list[str] = []
        original_rows = store.rows

        def spy(module: str):
            reads.append(module)
            return original_rows(module)

        store.rows = spy  # type: ignore[assignment]
        try:
            result = br.audit_closure(1)
        finally:
            store.rows = original_rows  # type: ignore[assignment]
        assert result["ok"] is True
        assert reads.count("env_impact") == 1

    def test_interleaved_correction_and_audit(self):
        """西山一次更正和一笔审核交错：审核引用的矿山和证据自洽。"""
        _reload_store()
        prereq = br.submit_closure_prereq_receipt(1)["receipt"]
        outcomes: dict[str, dict] = {}

        def do_audit():
            outcomes["audit"] = br.audit_closure(1, receipt_id=prereq["id"])

        def do_correct():
            outcomes["correct"] = br.correct_env_record(
                5, {"达标状况": "不达标"}, reason="本次排水复测超标"
            )

        threads = [
            threading.Thread(target=do_audit),
            threading.Thread(target=do_correct),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert outcomes["correct"]["ok"] is True
        receipt = outcomes["audit"]["receipt"]
        evidence = receipt["evidence"]
        # 审核引用的是本矿
        assert receipt["mine_id"] == 1
        # 一轮证据：达标数与未达标数自洽，原因与证据一一对应
        assert evidence["total"] == evidence["compliant"] + evidence["non_compliant"]
        assert len(receipt["reasons"]) == evidence["non_compliant"]
        if receipt["decision"] == "放行":
            assert evidence["non_compliant"] == 0
        else:
            assert evidence["non_compliant"] == 1
            assert evidence["non_compliant_records"][0]["影响因子"] == "矿井排水"

        # 更正生效后的新审核核对现时结果
        follow = br.audit_closure(1)
        assert follow["receipt"]["decision"] == "打回"
        assert follow["receipt"]["evidence"]["non_compliant"] == 1

    def test_correction_then_new_audit_uses_current_result(self):
        """更正生效后，新审查核对现时结果；历史回执仍核对当时材料。"""
        _reload_store()
        first = br.audit_closure(1)
        assert first["receipt"]["decision"] == "放行"
        receipt_id = first["receipt"]["id"]

        # 西山本次排水的更正随后到达
        fix = br.correct_env_record(5, {"达标状况": "不达标"}, reason="本次排水复测超标")
        assert fix["ok"] is True

        # 历史回执按当时的环评材料核对，仍然一致
        verified = br.verify_closure_receipt(receipt_id)
        assert verified["consistent"] is True
        assert verified["evidence_at_review"]["non_compliant"] == 0
        assert verified["current_evidence"]["non_compliant"] == 1

        # 更正生效后的新审核核对现时结果 → 打回
        second = br.audit_closure(1)
        assert second["receipt"]["decision"] == "打回"
        assert "矿井排水" in second["message"]
        # 打回同步到补正清单
        corrections = br.env_correction_list(mine_id=1)
        assert any(item["env_id"] == 5 for item in corrections["items"])


# ===========================================================================
# 缺少归属的记录：回查并补正
# ===========================================================================

class TestEnvAttribution:
    """沿调用链修正环评归属：登记保留归属，缺失可回查补正。"""

    def test_create_entry_keeps_mine_id(self):
        """登记接口保留 mine_id，不再造出缺少归属的记录。"""
        _reload_store()
        from app.services.env_impact import EnvImpactService
        svc = EnvImpactService()
        entry, missing = svc.create_entry({
            "影响因子": "废气排放",
            "监测频率": "每月一次",
            "达标状况": "达标",
            "mine_id": "1",
        })
        assert not missing
        assert entry["mine_id"] == 1

    def test_unattributed_record_trace_and_correct(self):
        """缺少归属的记录能回查并补正，补正后计入对应矿山证据。"""
        _reload_store()
        from app.services.env_impact import EnvImpactService
        svc = EnvImpactService()
        entry, _ = svc.create_entry({
            "影响因子": "固废堆存",
            "监测频率": "每季一次",
            "达标状况": "不达标",
        })
        assert entry.get("mine_id") is None
        # 记录确认后仍无归属
        svc.run_action(entry["id"], "提交确认")
        svc.run_action(entry["id"], "记录环评")

        # 回查：出现在缺少归属清单里
        unattributed = br.unattributed_env_records()
        assert any(row["id"] == entry["id"] for row in unattributed)
        # 不计入任何矿山的达标证据
        assert br.mine_env_evidence(2)["non_compliant"] == 1

        # 补正归属到青峰后计入青峰证据
        fix = br.correct_env_record(entry["id"], {"mine_id": 2}, reason="补正归属青峰")
        assert fix["ok"] is True
        assert br.mine_env_evidence(2)["non_compliant"] == 2
        assert not any(row["id"] == entry["id"] for row in br.unattributed_env_records())

    def test_correct_to_invalid_mine_rejected(self):
        """补正到不存在的矿山被退回。"""
        _reload_store()
        result = br.correct_env_record(1, {"mine_id": 99}, reason="错误归属")
        assert result["ok"] is False
        assert store.find("env_impact", 1)["mine_id"] == 1

    def test_correction_log_traceable(self):
        """更正留痕：可回查变更内容。"""
        _reload_store()
        br.correct_env_record(5, {"达标状况": "不达标"}, reason="本次排水复测超标")
        logs = store.rows("_env_correction_log")
        assert len(logs) == 1
        assert logs[0]["env_id"] == 5
        assert logs[0]["changes"][0]["field"] == "达标状况"
        assert logs[0]["changes"][0]["old"] == "达标"
        assert logs[0]["changes"][0]["new"] == "不达标"
