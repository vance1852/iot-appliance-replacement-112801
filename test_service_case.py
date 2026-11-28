"""逐户办件引擎的联调测试：合成班次回放加边界场景。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.request import urlopen

from device_feed import DeviceFeed
from service_case import (
    Credential,
    Engine,
    FileSink,
    HttpSink,
    load_site,
    load_trace,
    replay,
)


SITE = load_site("fixtures/site.json")


class Builder:
    """按到达顺序合成设备信封，游标自动递增。"""

    def __init__(self):
        self.cursor = 0
        self.envelopes = []

    def add(self, device, event, **payload):
        self.cursor += 1
        self.envelopes.append({"cursor": self.cursor, "device": device,
                               "event": event, "payload": payload})
        return self

    def order(self, oid="O1", home="H1", new="B11", old="A91", model="B", old_type="washer"):
        return self.add("desk", "order", id=oid, home=home, new=new, old=old,
                        old_type=old_type, model=model)

    def deliver(self, oid, serial, home):
        return self.add("scanner", "deliver", order=oid, serial=serial, home=home)

    def interface(self, home="H1", mode="P", at=20, usable_until=300):
        return self.add("tester", "interface", home=home, mode=mode, at=at,
                        usable_until=usable_until)

    def cycle(self, serial, home="H1", boot=1, session=1, stage="complete",
              start=21, end=80):
        return self.add("tester", "cycle", home=home, serial=serial, boot=boot,
                        session=session, stage=stage,
                        interval=[start, end] if stage == "complete" else [start, start + 4])

    def offline(self, boot):
        return self.add("tester", "offline", boot=boot)

    def online(self, boot):
        return self.add("tester", "online", boot=boot)

    def temp_request(self, oid, serial="T11", accepted=True):
        return self.add("desk", "temporary_request", order=oid, serial=serial,
                        resident_accepted=accepted)

    def temp_delivered(self, oid, serial, home):
        return self.add("scanner", "temporary_delivered", order=oid, home=home, serial=serial)

    def taken(self, oid, old, manifest="MX"):
        return self.add("recycler", "taken", order=oid, old=old, manifest=manifest)

    def manifest(self, mid="MX", items=("A91",), at=66):
        return self.add("recycler", "manifest", id=mid, items=list(items), at=at)

    def scan(self, mid="MX", station="S1", at=70):
        return self.add("recycler", "manifest_scan", id=mid, station=station, at=at)

    def match(self, item, mid="MX", station="S1", at=72):
        return self.add("recycler", "item_match", id=mid, station=station, item=item, at=at)

    def correction(self, prior, actual, mid="MX", station="S1", at=142):
        return self.add("recycler", "correction", id=mid, station=station,
                        prior=prior, actual=actual, at=at)

    def amend(self, oid, old_new, new_serial, model, retains_old):
        return self.add("desk", "amend", order=oid, old_new=old_new,
                        new_serial=new_serial, model=model, retains_old=retains_old)

    def subsidy(self, oid, sid, new_serial, old):
        return self.add("desk", "subsidy_issued", order=oid, id=sid,
                        new_serial=new_serial, old=old)

    def build(self):
        return list(self.envelopes)


def run_builder(builder, sink=None):
    engine = Engine(SITE, sink=sink)
    engine.run(builder.build())
    return engine


def happy_path(builder=None, oid="O1", home="H1", new="A17", old="A91",
               model="A", old_type="washer", serial_passes=True):
    """下单、到户、接口、完整运行的可安装基线（型号与房间接口适配）。"""
    b = builder or Builder()
    b.order(oid=oid, home=home, new=new, old=old, model=model, old_type=old_type)
    b.deliver(oid, new, home)
    b.interface(home=home, mode=SITE["models"][model]["port"])
    if serial_passes:
        b.cycle(new, home=home)
    return b


class ShiftReplayTests(unittest.TestCase):
    """对 fixtures/shift.ndjson 全量回放的断言。"""

    def setUp(self):
        self.engine = replay(load_site("fixtures/site.json"),
                             load_trace("fixtures/shift.ndjson"))
        self.o1 = self.engine.cases["O1"]
        self.o2 = self.engine.cases["O2"]

    def test_delivery_preserved_and_installation_claims_actual_serial(self):
        # B11 与改单后的 A17 都到户；接口观测属于房间 H1
        self.assertEqual(self.o1.delivered, {"B11", "A17"})
        self.assertEqual({obs.mode for obs in self.o1.interfaces}, {"P"})
        # B11 是型号 B，H1 只有 P 口，运行不能验收；A17（型号 A）可以
        self.assertFalse(self.o1.serial_passes("B11"))
        self.assertTrue(self.o1.serial_passes("A17"))
        self.assertTrue(self.o1.install_eligible())
        self.assertEqual(self.o1.current_new_serial(), "A17")

    def test_session_identity_uses_boot_session_serial(self):
        keys = set(self.o1.cycles)
        # B11 的 started 与 complete 同属 boot5/session1；A17 在 boot6
        self.assertIn((5, 1, "B11"), keys)
        self.assertIn((6, 1, "A17"), keys)
        b11 = self.o1.cycles[(5, 1, "B11")]
        self.assertEqual(b11.run_seconds, 59)

    def test_offline_then_late_complete_keeps_delivery_and_clears_retest(self):
        # 断联时 B11 只有启动；cursor15 补报完整运行，复测需求消除
        self.assertFalse(self.o1.awaiting_retest())
        self.assertIn("B11", self.o1.delivered)

    def test_temporary_reserve_exclusivity_and_port_fit(self):
        temp_decisions = [d for d in self.engine.decisions if d["kind"] == "temporary_decision"]
        # O1 先到先得拿到 T11
        self.assertEqual([d["order"] for d in temp_decisions], ["O1", "O2"])
        self.assertEqual(temp_decisions[0]["outcome"], "granted")
        # O2 再申请同一台：被互斥挡住，且 T 是 P 口，H2 是 Q 口也不适用
        self.assertEqual(self.o2.temp_decision["outcome"], "blocked")
        self.assertIn("reserve_held_by_another_case", self.o2.temp_decision["reasons"])
        self.assertIn("reserve_port_incompatible", self.o2.temp_decision["reasons"])
        # 备用机实际运行读回后才视为服役
        self.assertTrue(self.o1.temp_active())

    def test_take_gate_requires_install_or_temporary(self):
        # O1 拆旧时新机尚不可装，但住户已接受、T11 已交付且资料适配，闸门放行
        self.assertIn("A91", self.o1.take_authorized)
        self.assertFalse(any(d["kind"] == "take_blocked" for d in self.engine.decisions))

    def test_manifest_route_alone_does_not_credit_a_case(self):
        # cursor12 只是运输箱到站扫码，两户都不能仅凭路线获得有效处置
        mx = self.engine.manifests["MX"]
        self.assertEqual(mx["scans"][0]["station"], "S1")
        # 全量回放结束时 O1 的 A91 先核对后被更正推翻，O2 的 A92 经更正确认
        self.assertEqual(self.o1.old_status, "disputed")
        self.assertTrue(self.o2.old_accepted())
        # 路线扫码本身只留下到站证据，不产生 accepted 事实
        self.assertTrue(all(ev["fact"] != "accepted"
                            for ev in self.o1.old_evidence if ev.get("fact") == "station_scan"))

    def test_item_match_and_correction_routing(self):
        # cursor18 A91 核对到 S1；cursor20 更正实际是 A92
        self.assertEqual(self.o1.old_status, "disputed")
        self.assertEqual(self.o2.old_status, "accepted")
        correction = self.o1.old_evidence[-1]
        self.assertEqual(correction["fact"], "correction_disputed")

    def test_amendment_keeps_old_but_original_trial_is_not_new_evidence(self):
        self.assertEqual(len(self.o1.amendments), 1)
        self.assertEqual(self.o1.amendments[0]["retains_old"], "A91")
        # B11 的试运行不能充当 A17 的验收证据
        self.assertFalse(self.o1.serial_passes("B11"))
        self.assertTrue(self.o1.serial_passes("A17"))

    def test_subsidy_issued_then_held_after_correction_with_trace(self):
        self.assertIsInstance(self.o1.credential, Credential)
        self.assertEqual(self.o1.credential.status, "held")
        self.assertEqual(self.o1.credential.held_reason, "old_item_reassigned")
        facts = [entry["fact"] for entry in self.o1.credential.trace]
        self.assertEqual(facts, ["issued", "held"])
        self.assertFalse(self.o1.credential_usable())
        self.assertEqual(self.o1.waiting_for(), "old_recertification")
        self.assertIn("subsidy_recertify", self.o1.owed_services())
        self.assertIn("old_disputed", self.o1.owed_services())

    def test_backfill_window_states(self):
        # O1 实物有争议；O2 仅经运输箱扫码后由更正确认实物
        self.assertEqual(self.o1.old_window_state(), "disputed")
        self.assertEqual(self.o2.old_window_state(), "past_return_node")

    def test_o2_is_waiting_for_delivery(self):
        snap = next(s for s in self.engine.snapshots() if s["order"] == "O2")
        self.assertEqual(snap["waiting_for"], "delivery_new")
        self.assertIn("delivery_new", snap["owed_services"])
        self.assertIsNone(snap["subsidy"]["credential"])

    def test_resident_desk_labels(self):
        rows = {row["order"]: row for row in self.engine.resident_desk()}
        self.assertEqual(rows["O1"]["waiting_label"], "等待旧机归属重新认证")
        self.assertTrue(any("补贴" in label for label in rows["O1"]["owed_labels"]))
        self.assertEqual(rows["O2"]["waiting_label"], "等待新机到户")
        self.assertFalse(rows["O2"]["credential_ready"])


class RetestTests(unittest.TestCase):
    def test_offline_with_only_started_keeps_delivered_and_flags_retest(self):
        b = happy_path(serial_passes=False)
        b.cycle("A17", stage="started", boot=1, session=1)
        b.offline(1)
        engine = run_builder(b)
        case = engine.cases["O1"]
        self.assertIn("A17", case.delivered)          # 到户状态保留
        self.assertTrue(case.awaiting_retest())
        self.assertFalse(case.install_eligible())
        self.assertEqual(case.waiting_for(), "install_retest")
        self.assertIn("install_retest", case.owed_services())

    def test_retest_clears_when_same_serial_completes_on_later_boot(self):
        b = happy_path(serial_passes=False)
        b.cycle("A17", stage="started", boot=1, session=1)
        b.offline(1)
        b.online(2)
        # 会话号 1 在新开机号上重用，仍按 boot 区分
        b.cycle("A17", boot=2, session=1, start=30, end=90)
        engine = run_builder(b)
        case = engine.cases["O1"]
        self.assertFalse(case.awaiting_retest())
        self.assertTrue(case.install_eligible())

    def test_session_number_reuse_does_not_merge_cycles(self):
        b = happy_path(serial_passes=False)
        b.cycle("A17", stage="started", boot=1, session=1)
        b.offline(1)
        b.online(2)
        b.cycle("A17", boot=2, session=1, start=30, end=90)
        engine = run_builder(b)
        self.assertEqual(set(engine.cases["O1"].cycles),
                         {(1, 1, "A17"), (2, 1, "A17")})


class TakeGateTests(unittest.TestCase):
    def test_take_blocked_when_not_installable_and_no_temporary(self):
        b = happy_path(serial_passes=False)
        b.taken("O1", "A91")
        engine = run_builder(b)
        case = engine.cases["O1"]
        self.assertNotIn("A91", case.take_authorized)
        self.assertEqual(case.old_status, "registered")
        self.assertIn("take_review", case.owed_services())
        decision = engine.decisions[-1]
        self.assertEqual(decision["kind"], "take_blocked")

    def test_resident_declined_temporary_blocks_take(self):
        b = happy_path(serial_passes=False)
        b.temp_request("O1", accepted=False)
        b.taken("O1", "A91")
        engine = run_builder(b)
        self.assertEqual(engine.cases["O1"].temp_decision["reasons"], ["resident_declined"])
        self.assertNotIn("A91", engine.cases["O1"].take_authorized)

    def test_take_allowed_once_temporary_granted_and_delivered(self):
        b = happy_path(serial_passes=False)
        b.temp_request("O1")
        b.temp_delivered("O1", "T11", "H1")
        b.taken("O1", "A91")
        engine = run_builder(b)
        case = engine.cases["O1"]
        self.assertIn("A91", case.take_authorized)
        self.assertEqual(case.old_status, "taken")
        # 备用机尚未有运行读回：拆旧已放行，但临时服务恢复使用仍欠着
        self.assertFalse(case.temp_active())
        self.assertIn("temporary_restore", case.owed_services())

    def test_take_allowed_when_new_machine_installable(self):
        b = happy_path()
        b.taken("O1", "A91")
        engine = run_builder(b)
        self.assertIn("A91", engine.cases["O1"].take_authorized)


class ReserveTests(unittest.TestCase):
    def test_reserve_cannot_be_claimed_by_two_homes(self):
        b = happy_path(oid="O1")
        b.order(oid="O2", home="H2", new="B12", old="A92", model="B")
        b.temp_request("O1")
        b.temp_request("O2")
        engine = run_builder(b)
        self.assertEqual(engine.cases["O1"].temp_decision["outcome"], "granted")
        self.assertEqual(engine.cases["O2"].temp_decision["outcome"], "blocked")
        self.assertEqual(engine.reserve_holder["T11"], "O1")

    def test_unknown_reserve_serial_blocked(self):
        b = happy_path()
        b.add("desk", "temporary_request", order="O1", serial="T99", resident_accepted=True)
        engine = run_builder(b)
        self.assertIn("reserve_unknown", engine.cases["O1"].temp_decision["reasons"])


class RecyclingTests(unittest.TestCase):
    def _two_old_manifest(self):
        b = happy_path(oid="O1", old="A91")
        b.order(oid="O2", home="H2", new="B12", old="A92", model="B")
        b.manifest(items=("A91", "A92"))
        return b
    def test_route_scan_credits_neither_case(self):
        b = self._two_old_manifest()
        b.scan()
        engine = run_builder(b)
        self.assertNotEqual(engine.cases["O1"].old_status, "accepted")
        self.assertNotEqual(engine.cases["O2"].old_status, "accepted")
        # 但到站扫码意味着已过可退节点
        self.assertEqual(engine.cases["O1"].old_window_state(), "past_return_node")

    def test_item_match_credits_only_matched_serial(self):
        b = self._two_old_manifest()
        b.scan()
        b.match("A91")
        engine = run_builder(b)
        self.assertTrue(engine.cases["O1"].old_accepted())
        self.assertFalse(engine.cases["O2"].old_accepted())

    def test_correction_moves_acceptance_and_holds_issued_credential(self):
        b = self._two_old_manifest()
        b.scan()
        b.match("A91")
        # O1 凭 A91 核销（基线新机 A17 已可验收）
        b.subsidy("O1", "S-1", "A17", "A91")
        b.correction("A91", "A92")
        engine = run_builder(b)
        o1, o2 = engine.cases["O1"], engine.cases["O2"]
        self.assertEqual(o1.old_status, "disputed")
        self.assertTrue(o2.old_accepted())
        self.assertEqual(o1.credential.status, "held")
        self.assertEqual(o1.credential.trace[-1]["fact"], "held")

    def test_late_backfill_after_amendment_preserves_qualification(self):
        # 先改单，再补报旧机签收：资格保留，原新机试运行不能作新单证据
        b = happy_path(serial_passes=False)
        b.amend("O1", "A17", "A18", "A", "A91")
        b.deliver("O1", "A18", "H1")
        b.cycle("A18", boot=2, start=99, end=141)
        b.manifest(items=("A91",))
        b.scan()
        b.match("A91", at=200)
        engine = run_builder(b)
        case = engine.cases["O1"]
        eligible, missing = case.subsidy_eligible()
        self.assertTrue(eligible, missing)
        self.assertFalse(case.serial_passes("A17"))

    def test_station_type_mismatch_does_not_accept(self):
        b = happy_path(old_type="cooler")
        b.manifest(items=("A91",))
        b.scan(station="S1")       # S1 只收 washer
        b.match("A91", station="S1")
        engine = run_builder(b)
        self.assertNotEqual(engine.cases["O1"].old_status, "accepted")
        self.assertEqual(engine.cases["O1"].old_evidence[-1]["fact"], "station_type_mismatch")

    def test_in_transit_state_before_station_scan(self):
        b = happy_path()
        b.taken("O1", "A91")
        b.manifest(items=("A91",))
        engine = run_builder(b)
        self.assertEqual(engine.cases["O1"].old_window_state(), "in_transit")


class InterfaceAndRunTests(unittest.TestCase):
    def test_expired_interface_observation_not_applicable(self):
        b = happy_path()
        # 重放一台新机，运行时刻超出接口适用期
        b.amend("O1", "A17", "A18", "A", "A91")
        b.deliver("O1", "A18", "H1")
        b.cycle("A18", boot=2, start=301, end=360)
        engine = run_builder(b)
        self.assertFalse(engine.cases["O1"].serial_passes("A18"))

    def test_short_run_belows_min_run(self):
        b = Builder()
        b.order(model="A", new="A17")
        b.deliver("O1", "A17", "H1")
        b.interface(mode="P", usable_until=300)
        b.cycle("A17", start=21, end=40)   # 型号 A 需 30s，19s 不达标
        engine = run_builder(b)
        self.assertFalse(engine.cases["O1"].serial_passes("A17"))

    def test_wrong_port_interface_does_not_qualify(self):
        # 型号 B 需要 Q 口，H1 只有 P 口，即便运行达标也不能验收
        b = Builder()
        b.order(model="B", new="B11")
        b.deliver("O1", "B11", "H1")
        b.interface(mode="P")
        b.cycle("B11", start=21, end=80)
        engine = run_builder(b)
        self.assertFalse(engine.cases["O1"].serial_passes("B11"))


class SubsidyTests(unittest.TestCase):
    def test_issuance_before_conditions_marked_invalid(self):
        b = happy_path(serial_passes=False)
        b.subsidy("O1", "S-X", "A17", "A91")
        engine = run_builder(b)
        case = engine.cases["O1"]
        self.assertIsNone(case.credential)
        self.assertEqual(len(case.rejected_issuance), 1)
        self.assertEqual(engine.decisions[-1]["kind"], "subsidy_invalid")

    def test_issuance_with_wrong_serial_marked_invalid(self):
        b = happy_path()
        b.amend("O1", "A17", "A18", "A", "A91")
        b.deliver("O1", "A18", "H1")
        b.cycle("A18", boot=2, start=99, end=141)
        b.manifest(items=("A91",))
        b.match("A91")
        b.subsidy("O1", "S-2", "A17", "A91")   # 仍拿原新机号
        engine = run_builder(b)
        self.assertIsNone(engine.cases["O1"].credential)
        self.assertTrue(engine.cases["O1"].rejected_issuance[0]["serial_mismatch"])

    def test_valid_issuance_is_usable(self):
        b = happy_path()
        b.manifest(items=("A91",))
        b.match("A91")
        b.subsidy("O1", "S-3", "A17", "A91")
        engine = run_builder(b)
        self.assertTrue(engine.cases["O1"].credential_usable())


class SinkTests(unittest.TestCase):
    def test_file_sink_records_decisions(self):
        with TemporaryDirectory() as directory:
            outbox = Path(directory) / "sent.ndjson"
            b = happy_path(serial_passes=False)
            b.temp_request("O1")
            run_builder(b, sink=FileSink(outbox))
            rows = [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(rows)
            self.assertEqual(rows[0]["device"], "desk")
            self.assertEqual(rows[0]["payload"]["kind"], "temporary_decision")

    def test_http_sink_posts_to_replay_outbox(self):
        messages = load_trace("fixtures/shift.ndjson")
        with TemporaryDirectory() as directory:
            outbox = Path(directory) / "sent.ndjson"
            with DeviceFeed(0, messages, outbox) as service:
                thread = Thread(target=service.serve_forever, args=(0.01,), daemon=True)
                thread.start()
                root = f"http://127.0.0.1:{service.server_address[1]}"
                try:
                    b = happy_path(serial_passes=False)
                    b.temp_request("O1")
                    run_builder(b, sink=HttpSink(root))
                    rows = [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual(rows[0]["payload"]["kind"], "temporary_decision")
                    # 回放服务本身仍可继续按游标读取
                    with urlopen(root + "/events?after=0&limit=2", timeout=2) as response:
                        self.assertEqual(len(json.load(response)["events"]), 2)
                finally:
                    service.shutdown()
                    thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
