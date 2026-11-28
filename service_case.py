"""家电换新逐户办件引擎。

把便携检测盒（tester）、扫码器（scanner）、回收交收（recycler）和
确认台（desk）四个通道的现场事件，按到达游标折叠成逐户办件状态。

设计约定：
- 事件按到达顺序处理；设备自身时刻（at、interval、usable_until）在
  payload 中保留，用于接口观测适用期与运行时长判断。
- 检测盒会话号断电后可重用，运行观测以 (boot, session, serial) 认领，
  绝不只凭 session 关联。
- 接口观测属于房间且有适用期；开机与负载观测只认领到实际运行的序列号。
- 所有结论可由事件流重放得到，引擎不持久化自身状态。
"""

from dataclasses import dataclass, field
import json
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class Cycle:
    """同一开机/会话下的一段运行观测，按序列号认领。"""

    home: str
    serial: str
    boot: int
    session: int
    started_at: int | None = None
    complete_at: int | None = None
    interval: tuple[int, int] | None = None
    offline_seen: bool = False

    @property
    def run_seconds(self) -> int | None:
        if self.complete_at is None or self.interval is None:
            return None
        return self.interval[1] - self.interval[0]


@dataclass
class InterfaceObservation:
    """房间接口观测，仅在适用期内对所选机型有效。"""

    home: str
    mode: str
    at: int
    usable_until: int
    cursor: int

    def covers(self, model_spec: dict, moment: int) -> bool:
        return (self.mode == model_spec["port"]
                and self.at <= moment <= self.usable_until)


@dataclass
class Credential:
    """补贴凭据；核销后实物归属被推翻时暂缓并要求重新认证。"""

    id: str
    order: str
    new_serial: str
    old: str
    issued_cursor: int
    status: str = "issued"          # issued | held
    trace: list[dict] = field(default_factory=list)
    held_reason: str | None = None

    @property
    def usable(self) -> bool:
        return self.status == "issued"


# ---------------------------------------------------------------------------
# 办件
# ---------------------------------------------------------------------------


class Case:
    """一次换新办件的完整现场处置状态。"""

    def __init__(self, order: dict, site: dict):
        self.id = order["id"]
        self.home = order["home"]
        self.old = order["old"]
        self.old_type = order["old_type"]
        self.model = order["model"]
        self.serials: dict[str, str] = {order["new"]: order["model"]}
        self.delivered: set[str] = set()
        self.amendments: list[dict] = []

        # 检测盒
        self.cycles: dict[tuple[int, int, str], Cycle] = {}
        self.interfaces: list[InterfaceObservation] = []
        self.offline_boots: set[int] = set()
        self.online_boots: set[int] = set()

        # 临时替代
        self.temp_request: dict | None = None
        self.temp_decision: dict | None = None
        self.temp_delivered: set[str] = set()

        # 旧机交收
        self.take_events: list[dict] = []
        self.take_authorized: set[str] = set()
        self.old_status = "registered"      # registered|taken|accepted|disputed
        self.old_evidence: list[dict] = []

        # 补贴
        self.credential: Credential | None = None
        self.rejected_issuance: list[dict] = []

        self.site = site

    # -- 基础查询 --------------------------------------------------------

    def current_model(self) -> str:
        return self.amendments[-1]["model"] if self.amendments else self.model

    def current_new_serial(self) -> str:
        return self.amendments[-1]["new_serial"] if self.amendments else next(iter(self.serials))

    def find_cycle(self, serial: str) -> Cycle | None:
        complete = [c for c in self.cycles.values()
                    if c.serial == serial and c.complete_at is not None]
        if not complete:
            return None
        return max(complete, key=lambda c: c.complete_at)

    def serial_passes(self, serial: str) -> bool:
        """该序列号是否有满足当前机型基本验收范围的完整运行观测。"""
        model = self.serials.get(serial)
        if model is None:
            return False
        cycle = self.find_cycle(serial)
        if cycle is None or cycle.run_seconds is None:
            return False
        if not self._interface_valid(model, cycle.interval[0]):
            return False
        return cycle.run_seconds >= self.site["models"][model]["min_run_s"]

    def _interface_valid(self, model: str, moment: int) -> bool:
        spec = self.site["models"][model]
        return any(obs.covers(spec, moment) for obs in self.interfaces)

    def install_eligible(self) -> bool:
        """当前新机是否达到基本验收：到户、接口适用、运行达标。"""
        serial = self.current_new_serial()
        if serial not in self.delivered:
            return False
        return self.serial_passes(serial)

    def awaiting_retest(self) -> bool:
        """断联前只有启动成功、没有持续运行，需保留到户状态并安排复测。

        同一序列号在之后的开机中补全完整运行后，复测需求即消除；会话号
        可能重用，因此这里按序列号而非会话判断。
        """
        for boot in self.offline_boots:
            if boot in self.online_boots:
                continue
            for cycle in self.cycles.values():
                if (cycle.boot == boot and cycle.started_at is not None
                        and cycle.complete_at is None
                        and self.find_cycle(cycle.serial) is None):
                    return True
        return False

    def old_window_state(self) -> str:
        """回收读头补报时窗口需要区分的三种实物状态。"""
        if self.old_status == "disputed":
            return "disputed"
        if self.old_status == "accepted":
            return "past_return_node"
        if any(ev.get("fact") == "station_scan" for ev in self.old_evidence):
            return "past_return_node"
        if self.old_status == "taken":
            return "in_transit"
        return "none"

    # -- 临时替代 --------------------------------------------------------

    def temp_safe(self) -> bool:
        """备用机资料可安全服役：申请获准、实物已交付、接口在决策时已核对。"""
        if not self.temp_granted():
            return False
        serial = self.temp_decision["serial"]
        return serial in self.temp_delivered

    def temp_active(self) -> bool:
        serial = (self.temp_decision or {}).get("serial")
        return bool(serial and serial in self.temp_delivered and self.serial_passes(serial))

    def temp_granted(self) -> bool:
        return (self.temp_decision or {}).get("outcome") == "granted"

    # -- 拆旧闸门 --------------------------------------------------------

    def take_gate_open(self) -> bool:
        """新机可装，或住户已接受可安全服役的临时替代，方可准许拆旧。

        安全性按备用机资料（型号/接口适配，决策时已校验）与交付事实判断；
        备用机自身的持续运行读回属于临时服务恢复使用，另行跟踪。
        """
        if self.install_eligible():
            return True
        return self.temp_safe()

    # -- 旧机与补贴 ------------------------------------------------------

    def old_accepted(self) -> bool:
        return self.old_status == "accepted"

    def subsidy_eligible(self) -> tuple[bool, list[str]]:
        missing: list[str] = []
        if not self.install_eligible():
            missing.append("eligible_new_install")
        if not self.old_accepted():
            missing.append("eligible_old_accepted")
        if not self._same_case_linked():
            missing.append("same_case")
        return (not missing, missing)

    def _same_case_linked(self) -> bool:
        """改单后旧件仍须与本办件、当前新机属于同一次实际处置。"""
        if not self.old_accepted():
            return False
        if self.amendments:
            return self.amendments[-1]["retains_old"] == self.old
        return True

    def credential_usable(self) -> bool:
        return self.credential is not None and self.credential.usable

    # -- 柜台住户告知 ----------------------------------------------------

    def owed_services(self) -> list[str]:
        owed: list[str] = []
        if not self.install_eligible():
            serial = self.current_new_serial()
            if serial not in self.delivered:
                owed.append("delivery_new")
            else:
                owed.append("install_retest")
        if self.temp_request is not None and not self.temp_granted():
            owed.append("temporary_decision")
        elif self.temp_granted() and not self.temp_active():
            owed.append("temporary_restore")
        if self.take_events and not self.take_authorized:
            owed.append("take_review")
        if self.old_status == "disputed":
            owed.append("old_disputed")
        elif self.old_status in ("taken",):
            owed.append("old_acceptance")
        if self.credential is not None and not self.credential.usable:
            owed.append("subsidy_recertify")
        return owed

    def waiting_for(self) -> str:
        if self.credential is not None and not self.credential.usable:
            return "old_recertification"
        if self.install_eligible() and not self.old_accepted():
            return "old_disposal"
        serial = self.current_new_serial()
        if serial not in self.delivered:
            return "delivery_new"
        if not self.install_eligible():
            return "install_retest"
        if not self.old_accepted():
            return "old_disposal"
        return "none"

    def snapshot(self) -> dict:
        return {
            "order": self.id,
            "home": self.home,
            "model": self.current_model(),
            "new_serial": self.current_new_serial(),
            "install": {
                "delivered_serials": sorted(self.delivered),
                "eligible": self.install_eligible(),
                "awaiting_retest": self.awaiting_retest(),
            },
            "temporary": {
                "requested": self.temp_request is not None,
                "granted": self.temp_granted(),
                "active": self.temp_active(),
                "serial": (self.temp_decision or {}).get("serial"),
                "blocked_reasons": (self.temp_decision or {}).get("reasons", []),
            },
            "old": {
                "serial": self.old,
                "status": self.old_status,
                "window_state": self.old_window_state(),
                "take_authorized": bool(self.take_authorized),
                "accepted": self.old_accepted(),
                "evidence": self.old_evidence,
            },
            "subsidy": {
                "credential": None if self.credential is None else {
                    "id": self.credential.id,
                    "status": self.credential.status,
                    "held_reason": self.credential.held_reason,
                    "trace": self.credential.trace,
                },
                "eligible": self.subsidy_eligible()[0],
                "rejected": self.rejected_issuance,
            },
            "owed_services": self.owed_services(),
            "waiting_for": self.waiting_for(),
        }


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------


class Engine:
    """按事件到达顺序维护全部办件。"""

    def __init__(self, site: dict, sink=None):
        self.site = site
        self.sink = sink                      # 发件出口（确认台指令）
        self.cases: dict[str, Case] = {}
        self.manifests: dict[str, dict] = {}
        self.reserve_holder: dict[str, str] = {}   # 备用机序列号 -> 办件
        self.decisions: list[dict] = []
        self.cursor = 0

    # -- 入口 ------------------------------------------------------------

    def apply(self, envelope: dict) -> dict | None:
        self.cursor = envelope["cursor"]
        device, event, payload = envelope["device"], envelope["event"], envelope["payload"]
        handler = getattr(self, f"_on_{device}_{event}", None)
        if handler is None:
            raise ValueError(f"未识别的现场事件：{device}/{event}")
        return handler(payload)

    def run(self, envelopes: list[dict]) -> list[dict]:
        produced: list[dict] = []
        for envelope in envelopes:
            decision = self.apply(envelope)
            if decision is not None:
                produced.append(decision)
        return produced

    def case_by_serial(self, serial: str) -> Case | None:
        for case in self.cases.values():
            if serial in case.serials or serial in case.temp_delivered:
                return case
        return None

    def _emit(self, kind: str, payload: dict) -> dict:
        decision = {"cursor": self.cursor, "kind": kind, **payload}
        self.decisions.append(decision)
        if self.sink is not None:
            self.sink.send({"device": "desk", "payload": decision})
        return decision

    # -- desk ------------------------------------------------------------

    def _on_desk_order(self, p: dict) -> None:
        if p["id"] in self.cases:
            raise ValueError(f"订单重复登记：{p['id']}")
        self.cases[p["id"]] = Case(p, self.site)

    def _on_desk_temporary_request(self, p: dict) -> dict:
        case = self.cases[p["order"]]
        case.temp_request = p
        reasons: list[str] = []
        reserve = self.site["reserves"].get(p["serial"])
        if not p.get("resident_accepted"):
            reasons.append("resident_declined")
        if reserve is None:
            reasons.append("reserve_unknown")
        else:
            if self.reserve_holder.get(p["serial"]) not in (None, case.id):
                reasons.append("reserve_held_by_another_case")
            if reserve["model"] not in self.site["models"]:
                reasons.append("reserve_model_unknown")
            elif self.site["models"][reserve["model"]]["port"] != self.site["homes"][case.home]:
                reasons.append("reserve_port_incompatible")
        outcome = "granted" if not reasons else "blocked"
        decision = {"order": case.id, "serial": p["serial"], "outcome": outcome, "reasons": reasons}
        case.temp_decision = decision
        if outcome == "granted":
            self.reserve_holder[p["serial"]] = case.id
            case.serials.setdefault(p["serial"], reserve["model"])
        return self._emit("temporary_decision", decision)

    def _on_desk_amend(self, p: dict) -> None:
        case = self.cases[p["order"]]
        if p["retains_old"] != case.old:
            raise ValueError("改单必须保留同一旧件，旧件归属另走回收更正")
        case.amendments.append(p)
        case.serials[p["new_serial"]] = p["model"]

    def _on_desk_subsidy_issued(self, p: dict) -> dict:
        case = self.cases[p["order"]]
        eligible, missing = case.subsidy_eligible()
        if not eligible or p["old"] != case.old or p["new_serial"] != case.current_new_serial():
            record = {"payload": p, "missing": missing,
                     "serial_mismatch": p["new_serial"] != case.current_new_serial()}
            case.rejected_issuance.append(record)
            return self._emit("subsidy_invalid",
                              {"order": case.id, "id": p["id"], "reasons": missing or ["same_case"]})
        credential = Credential(id=p["id"], order=case.id, new_serial=p["new_serial"],
                                old=p["old"], issued_cursor=self.cursor,
                                trace=[{"cursor": self.cursor, "fact": "issued", **p}])
        case.credential = credential
        return self._emit("subsidy_issued",
                          {"order": case.id, "id": p["id"], "status": "issued"})

    # -- scanner ---------------------------------------------------------

    def _on_scanner_deliver(self, p: dict) -> None:
        case = self.cases[p["order"]]
        if p["home"] != case.home:
            raise ValueError("送货地点与办件地点不符")
        case.delivered.add(p["serial"])

    def _on_scanner_temporary_delivered(self, p: dict) -> None:
        case = self.cases[p["order"]]
        case.temp_delivered.add(p["serial"])
        case.serials.setdefault(p["serial"], self.site["reserves"][p["serial"]]["model"])

    # -- tester ----------------------------------------------------------

    def _on_tester_interface(self, p: dict) -> None:
        case = next((c for c in self.cases.values() if c.home == p["home"]), None)
        if case is None:
            raise ValueError(f"接口观测找不到地点：{p['home']}")
        case.interfaces.append(InterfaceObservation(
            home=p["home"], mode=p["mode"], at=p["at"],
            usable_until=p["usable_until"], cursor=self.cursor))

    def _on_tester_cycle(self, p: dict) -> None:
        case = self.case_by_serial(p["serial"])
        if case is None:
            raise ValueError(f"运行观测找不到序列号所属办件：{p['serial']}")
        key = (p["boot"], p["session"], p["serial"])
        cycle = case.cycles.get(key)
        if cycle is None:
            cycle = Cycle(home=p["home"], serial=p["serial"], boot=p["boot"], session=p["session"])
            case.cycles[key] = cycle
        if p["stage"] == "started":
            cycle.started_at = p["interval"][0]
        elif p["stage"] == "complete":
            cycle.complete_at = p["interval"][1]
            cycle.interval = (p["interval"][0], p["interval"][1])
        else:
            raise ValueError(f"未知运行阶段：{p['stage']}")

    def _on_tester_offline(self, p: dict) -> None:
        for case in self.cases.values():
            if any(c.boot == p["boot"] for c in case.cycles.values()):
                case.offline_boots.add(p["boot"])

    def _on_tester_online(self, p: dict) -> None:
        for case in self.cases.values():
            if any(c.boot == p["boot"] for c in case.cycles.values()):
                case.online_boots.add(p["boot"])

    # -- recycler --------------------------------------------------------

    def _on_recycler_taken(self, p: dict) -> dict:
        case = self.cases[p["order"]]
        case.take_events.append(p)
        if case.take_gate_open():
            case.take_authorized.add(p["old"])
            case.old_status = "taken"
            case.old_evidence.append({"cursor": self.cursor, "fact": "taken", **p})
            return self._emit("take_authorized",
                              {"order": case.id, "old": p["old"], "manifest": p.get("manifest")})
        return self._emit("take_blocked",
                          {"order": case.id, "old": p["old"],
                           "reasons": ["new_not_installable", "no_temporary_service"]})

    def _on_recycler_manifest(self, p: dict) -> None:
        # 运输箱扫码只登记路线，不把有效处置认到某一户
        self.manifests[p["id"]] = {"items": list(p["items"]), "at": p["at"],
                                   "scans": [], "matches": {}}

    def _on_recycler_manifest_scan(self, p: dict) -> None:
        manifest = self.manifests[p["id"]]
        manifest["scans"].append({"station": p["station"], "at": p["at"]})
        # 运输箱到站扫码：旧机已过可退节点，但仍不等于单件有效处置
        for serial in manifest["items"]:
            case = self._case_of_old(serial)
            if case is not None:
                case.old_evidence.append(
                    {"cursor": self.cursor, "fact": "station_scan",
                     "item": serial, "manifest": p["id"], "station": p["station"], "at": p["at"]})

    def _on_recycler_item_match(self, p: dict) -> None:
        manifest = self.manifests[p["id"]]
        if p["item"] not in manifest["items"]:
            raise ValueError("实物不在运输箱清单内")
        manifest["matches"][p["item"]] = {"station": p["station"], "at": p["at"]}
        self._accept_old(p["item"], p["id"], p["station"], p["at"], "item_match")

    def _on_recycler_correction(self, p: dict) -> dict:
        manifest = self.manifests[p["id"]]
        station = p["station"]
        prior, actual = p["prior"], p["actual"]
        if actual not in manifest["items"]:
            raise ValueError("更正实物不在运输箱清单内")
        manifest["matches"][actual] = {"station": station, "at": p["at"], "via": "correction"}
        prior_case = self._case_of_old(prior)
        if prior_case is not None:
            prior_case.old_status = "disputed"
            prior_case.old_evidence.append(
                {"cursor": self.cursor, "fact": "correction_disputed", **p})
            if prior_case.credential is not None and prior_case.credential.usable:
                prior_case.credential.status = "held"
                prior_case.credential.held_reason = "old_item_reassigned"
                prior_case.credential.trace.append(
                    {"cursor": self.cursor, "fact": "held", **p})
        self._accept_old(actual, p["id"], station, p["at"], "correction")
        return self._emit("correction_routed",
                          {"manifest": p["id"], "prior": prior, "actual": actual,
                           "held_order": None if prior_case is None else prior_case.id})

    def _accept_old(self, serial: str, manifest_id: str, station: str, at: int, via: str) -> None:
        case = self._case_of_old(serial)
        if case is None:
            return
        if self.old_type_accepted(case, station):
            case.old_status = "accepted"
        case.old_evidence.append(
            {"cursor": self.cursor, "fact": "accepted" if case.old_status == "accepted" else "station_type_mismatch",
             "item": serial, "manifest": manifest_id, "station": station, "at": at, "via": via})

    def old_type_accepted(self, case: Case, station: str) -> bool:
        return case.old_type in self.site["stations"][station]["accept"]

    def _case_of_old(self, serial: str) -> Case | None:
        return next((c for c in self.cases.values() if c.old == serial), None)

    # -- 输出 ------------------------------------------------------------

    def snapshots(self) -> list[dict]:
        return [case.snapshot() for _, case in sorted(self.cases.items())]

    def resident_desk(self) -> list[dict]:
        return [{
            "order": case.id,
            "home": case.home,
            "waiting_for": case.waiting_for(),
            "waiting_label": WAITING_LABELS[case.waiting_for()],
            "owed_services": case.owed_services(),
            "owed_labels": [OWED_LABELS[key] for key in case.owed_services()],
            "credential_ready": case.credential_usable(),
            "credential_id": None if case.credential is None else case.credential.id,
        } for case in sorted(self.cases.values(), key=lambda c: c.id)]


WAITING_LABELS = {
    "none": "现场已闭环，无待办",
    "delivery_new": "等待新机到户",
    "install_retest": "等待安装复测",
    "old_disposal": "等待原机处置",
    "old_recertification": "等待旧机归属重新认证",
}

OWED_LABELS = {
    "delivery_new": "新机送货未完成",
    "install_retest": "安装验收/复测未完成",
    "temporary_decision": "临时替代申请待答复",
    "temporary_restore": "临时替代恢复使用未完成",
    "take_review": "拆旧交收待闸门复核",
    "old_acceptance": "旧机站点实物核对未完成",
    "old_disputed": "旧机实物归属有争议，待重新核对",
    "subsidy_recertify": "补贴凭据待重新认证",
}


# ---------------------------------------------------------------------------
# 回放与发件
# ---------------------------------------------------------------------------


class FileSink:
    """把确认台指令追加到本地 NDJSON 发件文件。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def send(self, message: dict) -> None:
        with self.path.open("a", encoding="utf-8") as record:
            record.write(json.dumps(message, ensure_ascii=False) + "\n")


class HttpSink:
    """通过回放服务 POST /outbox 发出确认台指令。"""

    def __init__(self, base_url: str, timeout: float = 3.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def send(self, message: dict) -> None:
        request = Request(self.base_url + "/outbox", method="POST",
                          data=json.dumps(message, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                if response.status != 202:
                    raise RuntimeError(f"发件失败，HTTP {response.status}")
        except URLError as exc:
            raise RuntimeError(f"无法连接回放服务：{exc}") from exc


def load_site(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_trace(path: str | Path) -> list[dict]:
    envelopes = []
    with Path(path).open(encoding="utf-8") as source:
        for line in source:
            line = line.strip()
            if line:
                envelopes.append(json.loads(line))
    return envelopes


def replay(site: dict, trace: list[dict], sink=None) -> Engine:
    engine = Engine(site, sink=sink)
    engine.run(trace)
    return engine


def main():
    import argparse

    parser = argparse.ArgumentParser(description="家电换新逐户办件回放与柜台告知")
    parser.add_argument("--site", default="fixtures/site.json")
    parser.add_argument("--trace", default="fixtures/shift.ndjson")
    parser.add_argument("--outbox", default="sent.ndjson", help="本地发件文件")
    parser.add_argument("--feed", help="回放服务地址，如 http://127.0.0.1:9060；给出后指令走 HTTP")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("replay", help="回放班次并输出逐户办件快照")
    sub.add_parser("desk", help="输出住户柜台告知（欠项、凭据、等待原因）")
    sub.add_parser("decisions", help="输出确认台产生的全部指令")
    sub.add_parser("sync", help="回放并把确认台指令发到发件出口")
    args = parser.parse_args()

    site = load_site(args.site)
    trace = load_trace(args.trace)

    if args.action == "sync":
        sink = HttpSink(args.feed) if args.feed else FileSink(args.outbox)
        engine = replay(site, trace, sink=sink)
        print(json.dumps({"decisions": len(engine.decisions),
                          "target": args.feed or str(sink.path)},
                         ensure_ascii=False, indent=2))
        return

    engine = replay(site, trace)
    if args.action == "replay":
        print(json.dumps(engine.snapshots(), ensure_ascii=False, indent=2))
    elif args.action == "desk":
        print(json.dumps(engine.resident_desk(), ensure_ascii=False, indent=2))
    elif args.action == "decisions":
        print(json.dumps(engine.decisions, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
