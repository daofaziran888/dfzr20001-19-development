"""复工筛选 / 复工回执 / 工序复工推进的端到端测试。

每一个用例都从真实内存仓库出发：建批次血缘、挂缺陷、冻结、复查、筛选、开回执、
推进工序，断言的是业务结果（哪条记录被放行、生成了几张草稿、旧回执是否失效）。
"""
from __future__ import annotations

import unittest

from app.services import service_for
from app.services.pipeline import pipeline
from app.store import store


def _reset_gate():
    for r in store.rows("testing"):
        r["status"] = "已确认"
    for r in store.rows("certification"):
        r["status"] = "已确认"
        r["有效期至"] = "2027-12-31"


def _make_chain(batch_no: str, *, fixings: int = 1, rolls: int = 1) -> dict[str, list[int]]:
    """同一批茶：一条采摘→萎凋→多个杀青工位（独立支路）→每个工位下的揉捻。"""
    picked = store.rows("picking")[0]
    picked.update({"批次号": batch_no, "status": "已确认", "鲜叶重量": "500",
                   "登记编号": f"{batch_no}-PICK"})
    store.register_lineage(batch_no, "picking", int(picked["id"]))

    wither = store.rows("withering")[0]
    wither.update({"批次号": batch_no, "status": "已确认", "失水率": "30",
                   "上游工序": "picking", "上游记录ID": picked["id"],
                   "登记编号": f"{batch_no}-WITH"})
    store.register_lineage(batch_no, "withering", int(wither["id"]))

    fix_rows = store.rows("fixing")
    fixing_ids = []
    for i in range(fixings):
        row = fix_rows[i]
        row.update({"批次号": batch_no, "status": "已确认", "失重率": "10",
                    "上游工序": "withering", "上游记录ID": wither["id"],
                    "登记编号": f"{batch_no}-FIX{i + 1}"})
        store.register_lineage(batch_no, "fixing", int(row["id"]))
        fixing_ids.append(int(row["id"]))

    roll_rows = store.rows("rolling")
    rolling_ids = []
    for i in range(rolls):
        row = roll_rows[i]
        row.update({"批次号": batch_no, "status": "已确认", "成条率": "90",
                    "上游工序": "fixing", "上游记录ID": fixing_ids[0],
                    "登记编号": f"{batch_no}-ROLL{i + 1}"})
        store.register_lineage(batch_no, "rolling", int(row["id"]))
        rolling_ids.append(int(row["id"]))

    return {"fixing": fixing_ids, "rolling": rolling_ids, "withering": [int(wither["id"])],
            "picking": [int(picked["id"])]}


def _make_defect(batch_no: str, module: str, entry_id: int, dtype: str,
                 register_no: str) -> dict:
    defect_svc = service_for("defect")
    entry, errors = defect_svc.create_entry({
        "缺陷类型": dtype,
        "发现节点": {"fixing": "杀青", "rolling": "揉捻", "withering": "萎凋"}[module],
        "处置方式": "返工复烘",
        "责任人": "品控测试",
        "process_module": module,
        "process_entry_id": entry_id,
        "批次号": batch_no,
        "登记编号": register_no,
    })
    assert entry is not None, errors
    return entry


def _close(defect: dict) -> dict:
    defect_svc = service_for("defect")
    entry, msg = defect_svc.run_action(int(defect["id"]), "关闭缺陷")
    assert entry is not None, msg
    return entry


class TestResumeScreening(unittest.TestCase):
    """复工筛选只按“当前申请里已复查通过的实际工序 + 所在支路”放行。"""

    def setUp(self):
        store.reset()

    def test_screening_needs_recheck_conclusion(self):
        """缺陷已关闭但复查未通过：筛选不出可复工记录；复查通过后才放行。"""
        batch_no = "BATCH-RESUME-A"
        chain = _make_chain(batch_no)
        defect = _make_defect(batch_no, "fixing", chain["fixing"][0],
                              "含水率不合格", "DEF-A")
        _close(defect)

        result = pipeline.screen_resume_candidates(batch_no)
        self.assertEqual(result["total"], 0, "没有复查结论不应放行")

        pipeline.record_defect_recheck(int(defect["id"]), "复查合格，同意复工", "品控")
        result = pipeline.screen_resume_candidates(batch_no, "复查合格，同意复工")
        self.assertEqual(result["total"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["module"], "fixing")
        self.assertEqual(candidate["entry_id"], chain["fixing"][0])
        self.assertEqual(candidate["defect_id"], int(defect["id"]))
        self.assertEqual(candidate["status"], "已确认")

    def test_other_branch_keeps_stopped(self):
        """同批次另一条独立支路因其他缺陷冻结时，继续停工且不出现在筛选结果里。"""
        batch_no = "BATCH-RESUME-B"
        chain = _make_chain(batch_no)
        defect_a = _make_defect(batch_no, "fixing", chain["fixing"][0],
                                "外形缺陷", "DEF-B1")
        _close(defect_a)
        # 同一批次再建第二个杀青工位（独立支路），被另一缺陷冻结、还没复查。
        chain2 = _make_chain(batch_no, fixings=2, rolls=0)
        defect_b = _make_defect(batch_no, "fixing", chain2["fixing"][1],
                                "异味污染", "DEF-B2")
        _close(defect_b)

        pipeline.record_defect_recheck(int(defect_a["id"]), "复查通过，同意复工", "品控")
        result = pipeline.screen_resume_candidates(batch_no)
        self.assertEqual(result["total"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["entry_id"], chain["fixing"][0])
        self.assertNotEqual(candidate["branch"],
                            store.get_branch_of(batch_no, "fixing", chain2["fixing"][1]))
        # 另一支路仍然冻结
        self.assertTrue(store.is_frozen("fixing", chain2["fixing"][1]))
        self.assertIn(int(defect_b["id"]),
                      store.get_freezing_defect_ids("fixing", chain2["fixing"][1]))

    def test_freeze_only_covers_defect_branch(self):
        """关闭缺陷不许把同批次其他支路的记录一并冻结。"""
        batch_no = "BATCH-RESUME-C"
        chain = _make_chain(batch_no)
        chain2 = _make_chain(batch_no, fixings=2, rolls=0)
        defect = _make_defect(batch_no, "fixing", chain["fixing"][0],
                              "水分超标", "DEF-C")
        _close(defect)
        self.assertTrue(store.is_frozen("fixing", chain["fixing"][0]))
        self.assertFalse(store.is_frozen("fixing", chain2["fixing"][1]))


class TestResumeReceiptFlow(unittest.TestCase):
    """复工回执与真实工序草稿：最多生成一张，旧回执可重开核对。"""

    def setUp(self):
        store.reset()

    def _prepare(self, batch_no: str, *, recheck: str = "复查合格，同意复工"):
        chain = _make_chain(batch_no)
        defect = _make_defect(batch_no, "fixing", chain["fixing"][0],
                              "含水率不合格", f"DEF-{batch_no}")
        _close(defect)
        pipeline.record_defect_recheck(int(defect["id"]), recheck, "品控")
        screening = pipeline.screen_resume_candidates(batch_no, recheck)
        self.assertEqual(screening["total"], 1)
        candidate = screening["candidates"][0]
        resume, msg = pipeline.create_resume_application(
            candidate["batch_no"], candidate["module"], candidate["entry_id"],
            defect_id=candidate["defect_id"], operator="班组")
        self.assertIsNotNone(resume, msg)
        receipt, msg = pipeline.issue_resume_receipt(int(resume["id"]), operator="品控")
        self.assertIsNotNone(receipt, msg)
        return chain, defect, resume, receipt

    def test_receipt_advance_makes_exactly_one_draft(self):
        """重开旧回执推进：只生成一张真实工序草稿，重复提交返回原草稿。"""
        batch_no = "BATCH-RECEIPT-1"
        chain, defect, resume, receipt = self._prepare(batch_no)
        before = len(store.rows("rolling"))

        entry, msg, _ = pipeline.advance_with_receipt(int(receipt["id"]), operator="班组")
        self.assertIsNotNone(entry, msg)
        self.assertEqual(entry["status"], "草稿")
        self.assertEqual(entry["上游工序"], "fixing")
        self.assertEqual(entry["上游记录ID"], chain["fixing"][0])
        self.assertEqual(entry["复工回执ID"], receipt["id"])
        self.assertEqual(len(store.rows("rolling")), before + 1)
        # 原缺陷来源已解除
        self.assertFalse(store.is_frozen("fixing", chain["fixing"][0]))

        # 重复提交（不同 request_id，同一次查找的重复提交）也只返回原草稿
        entry2, msg2, _ = pipeline.advance_with_receipt(int(receipt["id"]),
                                                        request_id="repeat-1")
        self.assertIsNotNone(entry2)
        self.assertEqual(entry2["id"], entry["id"])
        self.assertEqual(len(store.rows("rolling")), before + 1, "不得生成第二张草稿")

    def test_same_request_id_and_receipt_returns_original(self):
        """同一 request_id 的重复提交要查回原结果，实际推进最多一张草稿。"""
        batch_no = "BATCH-RECEIPT-2"
        chain, defect, resume, receipt = self._prepare(batch_no)
        request_id = "resume-req-2"
        e1, m1, _ = pipeline.advance_with_receipt(int(receipt["id"]), request_id=request_id)
        self.assertIsNotNone(e1, m1)
        count_after_first = len(store.rows("rolling"))

        e2, m2, _ = pipeline.advance_with_receipt(int(receipt["id"]), request_id=request_id)
        self.assertTrue("幂等" in m2 or "已办理" in m2, m2)
        self.assertEqual(e2["id"], e1["id"])
        self.assertEqual(len(store.rows("rolling")), count_after_first)

    def test_reopen_old_receipt_reports_new_defect_and_draft(self):
        """让班组重开旧回执，核对新缺陷编号和有无已办的实际草稿。"""
        batch_no = "BATCH-RECEIPT-3"
        chain, defect, resume, receipt = self._prepare(batch_no)

        # 先办理一次，生成一张草稿
        draft, msg, _ = pipeline.advance_with_receipt(int(receipt["id"]))
        self.assertIsNotNone(draft, msg)

        # 再登记一条新缺陷（未处置）
        new_defect = _make_defect(batch_no, "fixing", chain["fixing"][0],
                                  "异味污染", "DEF-NEW-3")
        reread, _ = pipeline.get_resume_receipt(int(receipt["id"]))
        self.assertEqual(reread["状态"], "已办理")
        self.assertEqual(reread["生成草稿ID"], draft["id"])
        pending = pipeline.pending_defects_on_receipt(reread)
        self.assertTrue(any(p["defect_id"] == int(new_defect["id"]) for p in pending),
                        "重开旧回执应能看到新缺陷编号")
        # 新缺陷仍待处置时，旧回执不能再用
        blocked, blocked_msg, _ = pipeline.advance_with_receipt(int(receipt["id"]))
        self.assertIsNone(blocked)
        self.assertIn(str(int(new_defect["id"])) or "待处置", blocked_msg)


class TestLateDefectBlocksStaleRelease(unittest.TestCase):
    """停在“读完旧回执、尚未写草稿”时录入新缺陷，再恢复原请求。"""

    def setUp(self):
        store.reset()

    def test_late_defect_blocks_restored_request(self):
        """同一 request 在读到旧回执后录新缺陷再恢复：正式登记的新缺陷要写草稿前拦住。"""
        batch_no = "BATCH-LATE-1"
        chain = _make_chain(batch_no)
        old_defect = _make_defect(batch_no, "fixing", chain["fixing"][0],
                                  "含水率不合格", "DEF-LATE-OLD")
        _close(old_defect)
        pipeline.record_defect_recheck(int(old_defect["id"]), "复查合格，同意复工", "品控")
        resume, msg = pipeline.create_resume_application(
            batch_no, "fixing", chain["fixing"][0],
            defect_id=int(old_defect["id"]), operator="班组")
        receipt, msg = pipeline.issue_resume_receipt(int(resume["id"]), operator="品控")
        self.assertIsNotNone(receipt, msg)

        # 班组已经读到这张回执（此刻回执有效），但还没写草稿
        read_back, _ = pipeline.get_resume_receipt(int(receipt["id"]))
        self.assertTrue(read_back["有效"])
        request_id = "late-request-1"

        # 品控这时正式记入甲的新缺陷（仍待处置，还没关闭）
        new_defect = _make_defect(batch_no, "fixing", chain["fixing"][0],
                                  "外形缺陷", "DEF-LATE-NEW")

        # 恢复原请求
        entry, message, _ = pipeline.advance_with_receipt(
            int(receipt["id"]), request_id=request_id)
        self.assertIsNone(entry)
        self.assertIn("待处置", message)
        self.assertIn(str(int(new_defect["id"])), message)
        # 没有生成草稿
        self.assertFalse(read_back["已生成草稿"])
        self.assertEqual(read_back["生成草稿ID"], None)
        # 旧回执已失效
        receipt_now, _ = pipeline.get_resume_receipt(int(receipt["id"]))
        self.assertEqual(receipt_now["状态"], "已失效")
        self.assertFalse(receipt_now["有效"])

    def test_new_defect_blocks_stale_release_in_screening(self):
        """新缺陷仍待处置时，旧放行结果不能再作为复工入口出现在筛选里。"""
        batch_no = "BATCH-LATE-3"
        chain = _make_chain(batch_no)
        old_defect = _make_defect(batch_no, "fixing", chain["fixing"][0],
                                  "含水率不合格", "DEF-LATE3-OLD")
        _close(old_defect)
        pipeline.record_defect_recheck(int(old_defect["id"]), "复查合格，同意复工", "品控")
        self.assertEqual(pipeline.screen_resume_candidates(batch_no)["total"], 1)

        new_defect = _make_defect(batch_no, "fixing", chain["fixing"][0],
                                  "异味污染", "DEF-LATE3-NEW")
        screened = pipeline.screen_resume_candidates(batch_no)
        self.assertEqual(screened["total"], 0, "旧放行被新缺陷挡住，不应出现在筛选结果")
        self.assertEqual(
            [c for c in screened["candidates"] if c["defect_id"] == int(old_defect["id"])], [])

        # 新缺陷处置并复查通过后，复工入口重新出现（按新缺陷编号）
        _close(new_defect)
        pipeline.record_defect_recheck(int(new_defect["id"]), "复查合格，同意复工", "品控")
        again = pipeline.screen_resume_candidates(batch_no)
        defects = {c["defect_id"] for c in again["candidates"]}
        self.assertIn(int(new_defect["id"]), defects)
        self.assertNotIn(int(old_defect["id"]), defects,
                         "旧放行的申请已失效，不应再被当作可复工结果")

    def test_new_defect_cannot_be_confirmed_on_stopped_process(self):
        """新缺陷仍待处置时，甲工位记录不能绕过复工直接用旧动作确认/推进。"""
        batch_no = "BATCH-LATE-2"
        chain = _make_chain(batch_no)
        defect = _make_defect(batch_no, "fixing", chain["fixing"][0],
                              "含水率不合格", "DEF-LATE-2")
        _close(defect)
        fixing_svc = service_for("fixing")
        ok, reason = fixing_svc.validate_action(store.find("fixing", chain["fixing"][0]), "记录杀青")
        self.assertFalse(ok)
        self.assertIn("停工", reason or "")
        # 普通推进也被冻结拦住
        entry, msg = pipeline.advance_batch("fixing", chain["fixing"][0], batch_no,
                                            request_id="direct-advance-2")
        self.assertIsNone(entry)
        self.assertIn("冻结", msg)


class TestScreeningAndResumeIdempotency(unittest.TestCase):
    """同一次查找与复工重复提交要能查回原结果。"""

    def setUp(self):
        store.reset()

    def test_screening_idempotent(self):
        batch_no = "BATCH-IDEM-SCREEN"
        chain = _make_chain(batch_no)
        defect = _make_defect(batch_no, "fixing", chain["fixing"][0], "破损", "DEF-IDEM-S")
        _close(defect)
        pipeline.record_defect_recheck(int(defect["id"]), "复查通过", "品控")
        first = pipeline.screen_resume_candidates(batch_no, request_id="screen-req")
        second = pipeline.screen_resume_candidates(batch_no, request_id="screen-req")
        self.assertEqual(first, second)

    def test_resume_application_and_receipt_idempotent(self):
        batch_no = "BATCH-IDEM-APPLY"
        chain = _make_chain(batch_no)
        defect = _make_defect(batch_no, "fixing", chain["fixing"][0], "破损", "DEF-IDEM-A")
        _close(defect)
        pipeline.record_defect_recheck(int(defect["id"]), "复查通过", "品控")
        screening = pipeline.screen_resume_candidates(batch_no)
        candidate = screening["candidates"][0]
        r1, _ = pipeline.create_resume_application(
            batch_no, candidate["module"], candidate["entry_id"],
            defect_id=candidate["defect_id"], request_id="apply-1")
        r2, m2 = pipeline.create_resume_application(
            batch_no, candidate["module"], candidate["entry_id"],
            defect_id=candidate["defect_id"], request_id="apply-1")
        self.assertIn("幂等", m2)
        self.assertEqual(r1["id"], r2["id"])
        receipts_before = len(store.rows("resume_receipt"))
        c1, _ = pipeline.issue_resume_receipt(int(r1["id"]), request_id="receipt-1")
        c2, _ = pipeline.issue_resume_receipt(int(r1["id"]), request_id="receipt-1")
        self.assertEqual(c1["id"], c2["id"])
        self.assertEqual(len(store.rows("resume_receipt")), receipts_before + 1)


class TestFullNarrative(unittest.TestCase):
    """完整叙事：从原列表打开复工结果推进，再用另一条独立支路核对可否继续。"""

    def setUp(self):
        store.reset()

    def test_branch_a_resumes_branch_b_still_stopped(self):
        batch_no = "BATCH-NARRATIVE"
        chain = _make_chain(batch_no)
        chain2 = _make_chain(batch_no, fixings=2, rolls=0)

        defect_a = _make_defect(batch_no, "fixing", chain["fixing"][0],
                                "含水率不合格", "DEF-N1")
        _close(defect_a)
        defect_b = _make_defect(batch_no, "fixing", chain2["fixing"][1],
                                "异味污染", "DEF-N2")
        _close(defect_b)
        pipeline.record_defect_recheck(int(defect_a["id"]), "复查合格，同意复工", "品控")

        screening = pipeline.screen_resume_candidates(batch_no, "复查合格，同意复工")
        fix_candidates = [c for c in screening["candidates"] if c["module"] == "fixing"]
        self.assertEqual(len(fix_candidates), 1)
        candidate = fix_candidates[0]
        self.assertEqual(candidate["entry_id"], chain["fixing"][0])

        resume, msg = pipeline.create_resume_application(
            candidate["batch_no"], candidate["module"], candidate["entry_id"],
            defect_id=candidate["defect_id"], operator="班组")
        receipt, msg = pipeline.issue_resume_receipt(int(resume["id"]), operator="品控")
        draft, msg, _ = pipeline.advance_with_receipt(int(receipt["id"]))
        self.assertIsNotNone(draft, msg)
        self.assertEqual(draft["批次号"], batch_no)

        # 再用另一条独立支路查看它能否继续办理
        result = pipeline.screen_resume_candidates(batch_no, "复查合格，同意复工")
        remaining = [c for c in result["candidates"]
                     if c["entry_id"] in (chain2["fixing"][1],)
                     or store.get_branch_of(batch_no, "fixing", c["entry_id"])
                     == store.get_branch_of(batch_no, "fixing", chain2["fixing"][1])]
        self.assertEqual(remaining, [], "另一支路尚未复查，不能出现在可复工结果中")
        self.assertTrue(store.is_frozen("fixing", chain2["fixing"][1]))


if __name__ == "__main__":
    unittest.main()
