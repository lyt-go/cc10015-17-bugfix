"""数据质控领域服务：管理质控流程，接受水文测量模块凭上传资格回执触发的质控任务。

站位确认被撤销（如坐标更正）后，相关任务失去站位依据：
- 已失去站位依据的任务不能继续派工（开始质控）或签发报告；
- 已开但被停的质控可退回重测，交回测量组办更正，并放行测量/上传的重办通道。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 站位确认有效状态（与 hydro_measure 保持一致）
CONFIRMED_STATION_STATUSES = ("已布设", "已作业")


class DataQcService(BaseModuleService):
    MODULE = "data_qc"
    ENTITY = "质控记录"
    OPERATION_TERM = "开始质控"
    LIST_FIELDS = ["数据来源", "质控标准", "异常值个数", "质控结论", "修正措施", "质控人", "质控日期", "备注说明"]
    REQUIRED_FIELDS = ["数据来源", "质控标准", "异常值个数"]
    STATUS_ORDER = ["待质控", "质控中", "已签发", "需重测"]
    ACTION_RULES = {"开始质控": "质控中", "签发报告": "已签发", "退回重测": "需重测"}
    NEGATIVE_ACTIONS = ["退回重测"]

    # ------------------------------------------------------------------
    # 站位依据核验
    # ------------------------------------------------------------------
    def _station_basis_valid(self, entry: dict[str, Any]) -> bool:
        """核验质控任务的站位依据是否仍然有效。

        仅水文测量触发的任务有站位依据；依据一旦失效（坐标更正撤销确认）
        即粘性失效，即使站位事后重新确认，本任务也不能继续签发，须退回重办。
        """
        if entry.get("triggered_by") != "hydro_measure":
            return True
        if not entry.get("station_basis_valid", True):
            return False
        station_id = entry.get("station_entry_id")
        station = store.find("station_deploy", int(station_id)) if station_id else None
        if station is None:
            return False
        if station.get("confirmation_revoked"):
            return False
        return station.get("status") in CONFIRMED_STATION_STATUSES

    def assignment_check(self, entry_id: int) -> dict[str, Any] | None:
        """派工查询：组长派复核前确认这次上传能否派工，以及撤销后由谁重办。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        basis_valid = self._station_basis_valid(entry)
        hydro_sourced = entry.get("triggered_by") == "hydro_measure"
        dispatchable = entry.get("status") == "待质控" and basis_valid
        if not basis_valid:
            reason = "站位确认已撤销，任务失去站位依据，不能派工或签发，需交回测量组办更正"
        elif entry.get("status") == "待质控":
            reason = "站位依据有效，可以按本次上传派工"
        else:
            reason = f"任务当前状态为{entry.get('status')}，不在待派工环节"
        return {
            "qc_id": entry_id,
            "status": entry.get("status"),
            "dispatchable": dispatchable,
            "station_basis_valid": basis_valid,
            "source_profile_id": entry.get("source_entry_id"),
            "station_entry_id": entry.get("station_entry_id"),
            "upload_receipt_id": entry.get("upload_receipt_id"),
            # 站位确认随后被撤销时，由测量组接手重办
            "redo_owner": "测量组" if hydro_sourced else None,
            "reason": reason,
        }

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 幂等检查
        idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
        if store.is_idempotent(idempotent_key):
            return None, f"动作「{action}」已执行，请勿重复操作"

        # 派工与签发前置：站位依据必须仍然有效
        if action in ("开始质控", "签发报告") and entry.get("triggered_by") == "hydro_measure":
            if not self._station_basis_valid(entry):
                return None, (
                    f"站位确认已撤销，该{self.ENTITY}已失去站位依据，"
                    f"不能{action}，需交回测量组办更正"
                )

        entry["status"] = target
        entry["pending"] = target in ("待质控", "质控中")
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS

        store.mark_idempotent(idempotent_key)

        # 退回重测时联动源数据模块：交回测量组办更正
        if action == "退回重测" and entry.get("triggered_by") == "hydro_measure":
            source_id = entry.get("source_entry_id")
            if source_id:
                hydro_entry = store.find("hydro_measure", int(source_id))
                if hydro_entry and hydro_entry.get("status") != "数据异常":
                    hydro_entry["status"] = "数据异常"
                    hydro_entry["pending"] = False
                    hydro_entry["abnormal"] = True
                    hydro_entry["qc_result"] = "需重测"
                # 放行测量组的重办通道：允许重新测量、重新上传
                store.clear_idempotent_key(f"hydro_measure:{int(source_id)}:开始测量")
                store.clear_idempotent_key(f"hydro_measure:{int(source_id)}:上传剖面")
                entry["returned_to"] = "测量组"

        return entry, f"{self.ENTITY}已{action}"
