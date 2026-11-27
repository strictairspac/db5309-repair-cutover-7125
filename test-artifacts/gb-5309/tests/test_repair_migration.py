"""整单补交与工时刻度换版的演练测试。

在仓库根目录执行，需要可创建 schema 的 PostgreSQL 16 测试库：

    GB5309_DATABASE_URL=postgresql://app:secret@127.0.0.1:5432/workflow \
    PYTHONPATH=backend python -m unittest discover -s test-artifacts/gb-5309/tests -v

立案校验、版次重算和验收单汇总是纯函数，不连接数据库也会执行。
"""

import json
import os
import unittest
from decimal import Decimal

import sqlalchemy
from sqlalchemy import text

from src.services import domain
from src.services.repair_migration import RepairMigration, fold_state

DATABASE_URL = os.getenv("GB5309_DATABASE_URL")


def base_payload():
    return {
        "batch_size": 2,
        "max_batches": 3,
        "orders": [{"ticket": "ZD-101", "legacy_hours": "1.25", "revision": 3}],
        "events": [],
        "corrections": [],
    }


def one_sheet_payload(correction):
    payload = base_payload()
    payload["events"] = [
        {"ticket": "ZD-101", "legacy_hours": "1.50", "revision": 4, "sheet": "JD-1", "after_batch": 1}]
    payload["corrections"] = [correction]
    return payload


class ValidateTest(unittest.TestCase):
    """立案格式校验。"""

    def test_sample_is_valid(self):
        domain.validate(domain.SPEC["sample"])

    def test_correction_requires_known_sheet(self):
        payload = one_sheet_payload(
            {"sheet": "JD-9", "credential": "PZ-1", "after_batch": 1,
             "entries": [{"ticket": "ZD-101", "legacy_hours": "1.00", "revision": 4}]})
        with self.assertRaisesRegex(ValueError, "没有对应的原始改时单"):
            domain.validate(payload)

    def test_sheet_shares_one_arrival_point(self):
        payload = base_payload()
        payload["events"] = [
            {"ticket": "ZD-101", "legacy_hours": "1.50", "revision": 4, "sheet": "JD-1", "after_batch": 1},
            {"ticket": "ZD-102", "legacy_hours": "0.50", "revision": 1, "sheet": "JD-1", "after_batch": 2},
        ]
        with self.assertRaisesRegex(ValueError, "到达批次不一致"):
            domain.validate(payload)

    def test_credential_format(self):
        payload = one_sheet_payload(
            {"sheet": "JD-1", "credential": "重试-1", "after_batch": 1,
             "entries": [{"ticket": "ZD-101", "legacy_hours": "1.00", "revision": 4}]})
        with self.assertRaisesRegex(ValueError, "更正凭据"):
            domain.validate(payload)

    def test_correction_entries_required(self):
        payload = one_sheet_payload(
            {"sheet": "JD-1", "credential": "PZ-1", "after_batch": 1, "entries": []})
        with self.assertRaisesRegex(ValueError, "补交条目"):
            domain.validate(payload)

    def test_retried_credential_is_accepted_at_intake(self):
        correction = {"sheet": "JD-1", "credential": "PZ-1", "after_batch": 1,
                      "entries": [{"ticket": "ZD-101", "legacy_hours": "1.00", "revision": 4}]}
        payload = one_sheet_payload(correction)
        payload["corrections"].append(dict(correction))
        domain.validate(payload)


class FoldTest(unittest.TestCase):
    """按原有版次规则重算工时。"""

    def test_revision_rules(self):
        arrived = [
            {"seq": 1, "revision": 2, "legacy_hours": Decimal("1.50")},
            {"seq": 2, "revision": 1, "legacy_hours": Decimal("0.50")},
            {"seq": 3, "revision": 2, "legacy_hours": Decimal("1.50")},
            {"seq": 4, "revision": 2, "legacy_hours": Decimal("1.75")},
            {"seq": 5, "revision": 3, "legacy_hours": Decimal("2.00")},
        ]
        current, outcomes = fold_state((1, Decimal("1.00")), arrived, {1, 2, 3, 4, 5})
        self.assertEqual(current, (3, Decimal("2.00")))
        self.assertEqual(outcomes[1], ("双写已消费", 2))
        self.assertEqual(outcomes[2], ("过期已消费", 2))
        self.assertEqual(outcomes[3], ("重复已消费", 2))
        self.assertEqual(outcomes[4], ("同版冲突", 2))
        self.assertEqual(outcomes[5], ("双写已消费", 3))

    def test_no_source_left(self):
        current, outcomes = fold_state(None, [], set())
        self.assertIsNone(current)
        self.assertEqual(outcomes, {})


class ReportTest(unittest.TestCase):
    """验收单汇总列出采用工时与仍有的同版冲突。"""

    def test_gate_lists_pending_corrections_and_conflicts(self):
        orders = [{"ticket": "ZD-1", "legacy_hours": "1.75", "revision": 3,
                   "shadow_ticks": 7, "shadow_revision": 3, "status": "一致"}]
        events = [{"seq": 1, "sheet": "JD-1", "after_batch": 1, "ticket": "ZD-1",
                   "legacy_hours": "2.00", "revision": 3, "status": "同版冲突", "observed_revision": 3}]
        corrections = [{"seq": 1, "sheet": "JD-1", "credential": "PZ-1", "after_batch": 2,
                        "status": "待换单", "removed_events": None, "inserted_events": None,
                        "recomputed_tickets": None, "exited_tickets": None}]
        report = domain._report(orders, events, corrections, [], [])
        self.assertEqual(report["metrics"]["切换门禁"], "暂缓切换")
        gate = {row["核对项"]: row["判定"] for row in report["sections"][0]["rows"]}
        self.assertEqual(gate["同版冲突事件"], "阻断")
        self.assertEqual(gate["待换单更正"], "阻断")
        conflicts = report["sections"][-1]["rows"]
        self.assertEqual(conflicts, [{"工单号": "ZD-1", "提交工时（小时）": "2.00", "提交版次": 3,
                                      "采用工时（小时）": "1.75", "采用版次": 3}])


@unittest.skipUnless(DATABASE_URL, "需要 GB5309_DATABASE_URL 指向可创建 schema 的 PostgreSQL 16 数据库")
class MigrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = sqlalchemy.create_engine(DATABASE_URL)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def solve(self, payload):
        return domain.solve(payload, self.engine)

    def sections(self, report):
        return {section["title"]: section["rows"] for section in report["sections"]}

    def adopted_hours(self, sections):
        return {row["工单号"]: row["旧工时（小时）"] for row in sections["工单读数"]}

    def test_sample_matches_expect(self):
        report = self.solve(domain.SPEC["sample"])
        for key, value in domain.SPEC["expect"].items():
            self.assertEqual(report["metrics"][key], value, key)
        sections = self.sections(report)
        adopted = self.adopted_hours(sections)
        self.assertNotIn("ZD-100", adopted)  # 失去全部来源的修衣单退出验收
        self.assertEqual(adopted["ZD-104"], "0.75")  # 补交后重算的采用工时
        self.assertEqual(adopted["ZD-106"], "1.00")
        corrections = sections["整单补交"]
        self.assertEqual([row["判定"] for row in corrections], ["已换单", "重复凭据"])
        self.assertEqual(corrections[0]["退出验收工单"], ["ZD-100"])

    def test_correction_entries_keep_original_arrival_point(self):
        payload = {
            "batch_size": 2, "max_batches": 5,
            "orders": [
                {"ticket": "ZD-201", "legacy_hours": "1.00", "revision": 1},
                {"ticket": "ZD-202", "legacy_hours": "2.00", "revision": 1},
                {"ticket": "ZD-203", "legacy_hours": "3.00", "revision": 1},
            ],
            "events": [
                {"ticket": "ZD-201", "legacy_hours": "1.50", "revision": 2, "sheet": "JD-1", "after_batch": 1},
            ],
            "corrections": [
                {"sheet": "JD-1", "credential": "PZ-1", "after_batch": 2,
                 "entries": [{"ticket": "ZD-202", "legacy_hours": "2.25", "revision": 5}]},
            ],
        }
        report = self.solve(payload)
        sections = self.sections(report)
        events = sections["双写事件消费"]
        self.assertEqual([(row["工单号"], row["交错批次"], row["判定"]) for row in events],
                         [("ZD-202", 1, "双写已消费")])  # 补交条目沿用原先到达位置
        adopted = self.adopted_hours(sections)
        self.assertEqual(adopted["ZD-201"], "1.00")  # 旧单失效后按存量快照重算
        self.assertEqual(adopted["ZD-202"], "2.25")  # 已回填工单被补交重算覆盖
        self.assertEqual(report["metrics"]["切换门禁"], "允许切换")

    def test_other_sheets_confirmed_changes_survive(self):
        payload = {
            "batch_size": 10, "max_batches": 1,
            "orders": [{"ticket": "ZD-301", "legacy_hours": "1.00", "revision": 1}],
            "events": [
                {"ticket": "ZD-301", "legacy_hours": "1.50", "revision": 2, "sheet": "JD-1", "after_batch": 1},
                {"ticket": "ZD-301", "legacy_hours": "1.75", "revision": 3, "sheet": "JD-2", "after_batch": 1},
            ],
            "corrections": [
                {"sheet": "JD-1", "credential": "PZ-1", "after_batch": 1,
                 "entries": [{"ticket": "ZD-301", "legacy_hours": "2.00", "revision": 3}]},
            ],
        }
        report = self.solve(payload)
        sections = self.sections(report)
        self.assertEqual(report["metrics"]["切换门禁"], "暂缓切换")
        self.assertEqual(self.adopted_hours(sections)["ZD-301"], "1.75")  # 其他交接号已确认的改时不丢
        conflicts = sections["同版冲突明细"]
        self.assertEqual([(row["提交工时（小时）"], row["采用工时（小时）"]) for row in conflicts],
                         [("2.00", "1.75")])

    def test_pending_correction_blocks_gate(self):
        payload = {
            "batch_size": 1, "max_batches": 1,
            "orders": [{"ticket": "ZD-401", "legacy_hours": "1.00", "revision": 1}],
            "events": [
                {"ticket": "ZD-401", "legacy_hours": "1.50", "revision": 2, "sheet": "JD-1", "after_batch": 1},
            ],
            "corrections": [
                {"sheet": "JD-1", "credential": "PZ-1", "after_batch": 4,
                 "entries": [{"ticket": "ZD-401", "legacy_hours": "1.75", "revision": 3}]},
            ],
        }
        report = self.solve(payload)
        self.assertEqual(report["metrics"]["切换门禁"], "暂缓切换")
        gate = {row["核对项"]: row["判定"] for row in self.sections(report)["切换门禁"]}
        self.assertEqual(gate["待换单更正"], "阻断")

    def test_failed_correction_keeps_old_sheet(self):
        migration = RepairMigration(self.engine)
        migration.install(
            [{"ticket": "ZD-501", "legacy_hours": "1.00", "revision": 1}],
            [{"ticket": "ZD-501", "legacy_hours": "1.50", "revision": 2, "sheet": "JD-1", "after_batch": 0}],
            [])
        try:
            with self.engine.begin() as conn:
                conn.execute(text(f"""
                    INSERT INTO {migration.corrections} (seq, sheet, credential, after_batch, entries)
                    VALUES (1, 'JD-1', 'PZ-9', 0, CAST(:entries AS jsonb))
                """), {"entries": json.dumps([{"ticket": "ZD-501", "legacy_hours": "999", "revision": 3}])})
            with self.assertRaises(Exception):
                migration.correct(0)
            with self.engine.connect() as conn:
                events = conn.execute(text(
                    f"SELECT ticket, status FROM {migration.events} ORDER BY seq")).all()
                correction = conn.execute(text(
                    f"SELECT status FROM {migration.corrections} WHERE seq = 1")).one()
            self.assertEqual([(row.ticket, row.status) for row in events], [("ZD-501", "待消费")])
            self.assertEqual(correction.status, "待换单")  # 换单失败仍保留旧版
        finally:
            migration.close()

    def test_retried_credential_has_no_second_effect(self):
        payload = {
            "batch_size": 5, "max_batches": 1,
            "orders": [{"ticket": "ZD-601", "legacy_hours": "1.00", "revision": 1}],
            "events": [
                {"ticket": "ZD-601", "legacy_hours": "1.50", "revision": 2, "sheet": "JD-1", "after_batch": 1},
            ],
            "corrections": [
                {"sheet": "JD-1", "credential": "PZ-1", "after_batch": 1,
                 "entries": [{"ticket": "ZD-601", "legacy_hours": "1.75", "revision": 3}]},
                {"sheet": "JD-1", "credential": "PZ-1", "after_batch": 1,
                 "entries": [{"ticket": "ZD-601", "legacy_hours": "0.25", "revision": 9}]},
            ],
        }
        report = self.solve(payload)
        sections = self.sections(report)
        self.assertEqual([row["判定"] for row in sections["整单补交"]], ["已换单", "重复凭据"])
        self.assertEqual(self.adopted_hours(sections)["ZD-601"], "1.75")  # 同一更正凭据重试不重复生效

    def test_correction_before_sheet_arrival_swaps_queue(self):
        payload = {
            "batch_size": 1, "max_batches": 2,
            "orders": [
                {"ticket": "ZD-701", "legacy_hours": "1.00", "revision": 1},
                {"ticket": "ZD-702", "legacy_hours": "2.00", "revision": 1},
            ],
            "events": [
                {"ticket": "ZD-701", "legacy_hours": "1.50", "revision": 2, "sheet": "JD-1", "after_batch": 2},
            ],
            "corrections": [
                {"sheet": "JD-1", "credential": "PZ-1", "after_batch": 1,
                 "entries": [{"ticket": "ZD-701", "legacy_hours": "1.75", "revision": 3}]},
            ],
        }
        report = self.solve(payload)
        sections = self.sections(report)
        self.assertEqual(self.adopted_hours(sections)["ZD-701"], "1.75")
        events = sections["双写事件消费"]
        self.assertEqual([(row["提交版次"], row["判定"]) for row in events], [(3, "双写已消费")])


if __name__ == "__main__":
    unittest.main()
