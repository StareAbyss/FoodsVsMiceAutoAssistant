"""任务事项仅按 UUID 引用已保存强化方案。"""

from PyQt6.QtCore import QSignalBlocker
from PyQt6.QtWidgets import QComboBox

from function.card_enhancer.ui.plan_store import local_plan_store


class EnhancementPlanCombo(QComboBox):
    def __init__(self, plan_uuid):
        super().__init__()
        self.refresh(plan_uuid)

    def refresh(self, plan_uuid):
        store = local_plan_store()
        try:
            store.restore_default()
            entries, errors = store.scan()
        except (OSError, ValueError) as error:
            entries, errors = [], [str(error)]
        with QSignalBlocker(self):
            self.clear()
            for path, plan in entries:
                self.addItem(path.stem, plan["meta_data"]["uuid"])
            index = self.findData(plan_uuid)
            if index < 0:
                self.addItem("所选方案不可用" if plan_uuid else "请选择强化方案", plan_uuid)
                index = self.count() - 1
            self.setCurrentIndex(index)
            self.setToolTip("\n".join(errors) or "在 FAA强卡 → 强化方案编辑器 中管理方案。")

    def showPopup(self):
        # 方案可能在另一个窗口中已改名、新建或删除，展开时只更新选项，不改变 UUID。
        self.refresh(self.currentData())
        super().showPopup()
