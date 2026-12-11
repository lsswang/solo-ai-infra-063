"""矿灯与自救器领退核查台。

职责
====
* 读取考勤汇总的各采区在井人数（来自 :class:`AttendanceLedger`）；
* 维护采区额定安全人数帽，以及可能的“压低人数帽”（更严格的临时上限）；
* 维护充电架（灯架）状态：可用灯数、检修锁；
* 复核某名矿工的领灯申请，按以下优先级给出结论：

  1. 采区人数顶格（``area_full``）—— 立刻拒发；
  2. 压低人数帽后超出（``cap_exceeded``）—— 拦截；
  3. 指定灯架挂检修锁（``rack_maintenance``）—— 拦截；
  4. 灯架无灯（``rack_empty``）—— 拦截；
  5. 灯架不属于该采区（``rack_area_mismatch``）—— 拦截；
  6. 否则正常发灯（``approved``）。

  隔壁未检修且有空位的采区正常发灯：判定只看申请采区与指定灯架的实况，
  不受其他采区的检修/顶格影响。

* 已签发凭条永久留底：``Slip`` 为冻结对象，读旧版（legacy）凭条卡壳时返回
  ``legacy_unreadable`` 结论而绝不改写旧凭条；新签发凭条另存新版本。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional

from .ledger import AttendanceLedger
from .models import (
    Decision,
    DecisionCode,
    LampRack,
    Slip,
)


class LampDesk:
    """矿灯/自救器核查台。"""

    def __init__(
        self,
        ledger: Optional[AttendanceLedger] = None,
        *,
        safety_caps: Optional[Mapping[str, int]] = None,
        effective_caps: Optional[Mapping[str, int]] = None,
        racks: Optional[Iterable[LampRack]] = None,
    ) -> None:
        self.ledger = ledger if ledger is not None else AttendanceLedger()
        # 额定安全人数帽（采区 -> 上限）
        self.safety_caps: Dict[str, int] = {
            str(k): int(v) for k, v in (safety_caps or {}).items()
        }
        # 压低人数帽（更严格的临时上限；None 表示未压低）
        self.effective_caps: Dict[str, int] = {
            str(k): int(v) for k, v in (effective_caps or {}).items()
        }
        self.racks: Dict[str, LampRack] = {}
        for rack in racks or []:
            self.add_rack(rack)
        # 凭条仓库：原貌留底（只追加，不改写）
        self._slips: Dict[str, Slip] = {}
        self._slip_order: List[str] = []
        self._slip_seq = 0

    # ---------------------------------------------------------------- 配置接口
    def add_rack(self, rack: LampRack) -> None:
        self.racks[rack.rack_id] = rack

    def get_rack(self, rack_id: Optional[str]) -> Optional[LampRack]:
        if rack_id is None:
            return None
        return self.racks.get(rack_id)

    def set_safety_cap(self, area: str, cap: int) -> None:
        self.safety_caps[area] = int(cap)

    def set_effective_cap(self, area: str, cap: Optional[int]) -> None:
        """压低（或解除，传 None）某采区的人数帽。"""
        if cap is None:
            self.effective_caps.pop(area, None)
        else:
            self.effective_caps[area] = int(cap)

    def lock_rack_maintenance(self, rack_id: str, locked: bool = True) -> None:
        rack = self.racks.get(rack_id)
        if rack is None:
            raise KeyError(f"未知灯架: {rack_id}")
        rack.maintenance_locked = locked

    def set_rack_lamps(self, rack_id: str, count: int) -> None:
        rack = self.racks.get(rack_id)
        if rack is None:
            raise KeyError(f"未知灯架: {rack_id}")
        rack.lamps_available = max(0, int(count))

    # ---------------------------------------------------------------- 人数查询
    def present_in_area(self, area: str) -> int:
        return self.ledger.present_in_area(area)

    def area_cap(self, area: str) -> Optional[int]:
        """采区当前生效的人数帽：压低帽优先，否则额定帽；都无则 None。"""
        if area in self.effective_caps:
            eff = self.effective_caps[area]
            if area in self.safety_caps:
                return min(eff, self.safety_caps[area])
            return eff
        return self.safety_caps.get(area)

    def area_has_room(self, area: str) -> bool:
        """采区是否还有空位（无帽视为有无限空位）。"""
        present = self.present_in_area(area)
        cap = self.area_cap(area)
        if cap is None:
            return True
        return present < cap

    # ---------------------------------------------------------------- 复核申请
    def review_request(
        self,
        miner_id: str,
        area: str,
        lamp_rack: Optional[str],
        *,
        issue: bool = False,
        issued_at: float = 0.0,
        slip_id: Optional[str] = None,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Decision:
        """复核一名矿工的领灯申请。

        仅作复核时 ``issue=False``，返回结论但不签发凭条；``issue=True`` 且
        结论为通过时，签发一张冻结的新凭条并登记入仓。
        """
        area = str(area)
        rack_id = lamp_rack

        # 采区人数判定。
        present = self.present_in_area(area)
        safety = self.safety_caps.get(area)
        effective = self.area_cap(area)

        # 1) 采区人数触顶：在井人数已达生效上限（额定或压低后的较小者），立拒。
        if effective is not None and present >= effective:
            if safety is not None and effective == safety:
                # 顶格由额定安全人数帽触发。
                code = DecisionCode.AREA_FULL
                why = f"在井人数 {present} 已达额定安全帽 {safety}"
            else:
                code = DecisionCode.CAP_EXCEEDED
                why = f"在井人数 {present} 已达压低人数帽 {effective}"
            return self._decision(
                False, code, f"采区 {area} {why}，拒发", area, miner_id, rack_id
            )

        # 2) 尚有空额但再进一人会超出压低帽（预定边界保护）。
        if effective is not None and present + 1 > effective:
            return self._decision(
                False,
                DecisionCode.CAP_EXCEEDED,
                f"采区 {area} 压低人数帽 {effective}，在井 {present} 再进将超帽",
                area,
                miner_id,
                rack_id,
            )

        # 3) 灯架实况。
        rack = self.racks.get(rack_id) if rack_id is not None else None
        if rack_id is not None and rack is None:
            return self._decision(
                False,
                DecisionCode.RACK_UNKNOWN,
                f"未知灯架 {rack_id}，拒发",
                area,
                miner_id,
                rack_id,
            )
        if rack is not None:
            if rack.maintenance_locked:
                return self._decision(
                    False,
                    DecisionCode.RACK_MAINTENANCE,
                    f"灯架 {rack_id} 挂检修锁，拒发",
                    area,
                    miner_id,
                    rack_id,
                )
            if rack.area != area:
                return self._decision(
                    False,
                    DecisionCode.RACK_AREA_MISMATCH,
                    f"灯架 {rack_id} 属于采区 {rack.area}，与申请采区 {area} 不符",
                    area,
                    miner_id,
                    rack_id,
                )
            if rack.lamps_available <= 0:
                return self._decision(
                    False,
                    DecisionCode.RACK_EMPTY,
                    f"灯架 {rack_id} 无可用矿灯，拒发",
                    area,
                    miner_id,
                    rack_id,
                )

        # 通过。
        slip = None
        if issue:
            slip = self._issue_slip(
                miner_id, area, rack_id, issued_at, slip_id, payload
            )
            if rack is not None:
                rack.lamps_available -= 1
        return self._decision(
            True,
            DecisionCode.APPROVED,
            f"采区 {area} 有空位，灯架 {rack_id} 可发灯",
            area,
            miner_id,
            rack_id,
            slip_id=slip.slip_id if slip else None,
        )

    def _decision(
        self,
        allowed: bool,
        code: DecisionCode,
        message: str,
        area: str,
        miner_id: str,
        rack_id: Optional[str],
        *,
        slip_id: Optional[str] = None,
    ) -> Decision:
        return Decision(
            allowed=allowed,
            code=code,
            message=message,
            area=area,
            miner_id=miner_id,
            lamp_rack=rack_id,
            slip_id=slip_id,
        )

    # ---------------------------------------------------------------- 凭条
    def _issue_slip(
        self,
        miner_id: str,
        area: str,
        rack_id: Optional[str],
        issued_at: float,
        slip_id: Optional[str],
        payload: Optional[Mapping[str, Any]],
    ) -> Slip:
        self._slip_seq += 1
        sid = slip_id or f"SLIP-{self._slip_seq:06d}"
        if sid in self._slips:
            raise ValueError(f"凭条编号已存在: {sid}")
        slip = Slip(
            slip_id=sid,
            miner_id=miner_id,
            area=area,
            lamp_rack=rack_id,
            issued_at=float(issued_at),
            version="v2",
            payload=dict(payload or {}),
        )
        self._slips[sid] = slip
        self._slip_order.append(sid)
        return slip

    def get_slip(self, slip_id: str) -> Optional[Slip]:
        return self._slips.get(slip_id)

    def slips(self) -> List[Slip]:
        return [self._slips[sid] for sid in self._slip_order]

    def read_slip(self, slip_id: str) -> Dict[str, Any]:
        """读取一张凭条。

        读到旧版（版本不识别）凭条时返回 ``legacy_unreadable`` 结论，且凭条
        本身保持原貌不变；未知编号返回 ``None``。
        """
        slip = self._slips.get(slip_id)
        if slip is None:
            return {"found": False, "slip_id": slip_id, "readable": False}
        # 仅识别 v2；更老的版本（如 "v1" / 未知）视为卡壳，不改写。
        readable = slip.version == "v2"
        out: Dict[str, Any] = {
            "found": True,
            "readable": readable,
            "slip_id": slip.slip_id,
            "version": slip.version,
            "slip": slip.as_dict(),
        }
        if not readable:
            out["decision"] = Decision(
                allowed=False,
                code=DecisionCode.LEGACY_UNREADABLE,
                message=f"凭条 {slip_id} 为旧版 {slip.version}，读取卡壳，保持原貌",
                area=slip.area,
                miner_id=slip.miner_id,
                lamp_rack=slip.lamp_rack,
                slip_id=slip.slip_id,
            ).as_dict()
        return out

    def import_legacy_slip(
        self,
        slip_id: str,
        miner_id: str,
        area: str,
        lamp_rack: Optional[str],
        issued_at: float,
        version: str = "v1",
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Slip:
        """导入一张旧版凭条用于留底（不改写、不可编辑）。"""
        if slip_id in self._slips:
            raise ValueError(f"凭条编号已存在: {slip_id}")
        slip = Slip(
            slip_id=slip_id,
            miner_id=miner_id,
            area=area,
            lamp_rack=lamp_rack,
            issued_at=float(issued_at),
            version=version,
            payload=dict(payload or {}),
        )
        self._slips[slip_id] = slip
        self._slip_order.append(slip_id)
        return slip

    # ---------------------------------------------------------------- 汇总
    def area_status(self, area: str) -> Dict[str, Any]:
        return {
            "area": area,
            "present": self.present_in_area(area),
            "safety_cap": self.safety_caps.get(area),
            "effective_cap": self.area_cap(area),
            "has_room": self.area_has_room(area),
        }
