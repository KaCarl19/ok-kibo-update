"""简易模式把只能查看或演练的几页从左栏藏起来，进阶全部显示。只管左栏和小窗露不露，页面照常建、照常工作。"""
from __future__ import annotations

from ok.ui.qt.kit.feedback import show_toast
from shiboken6 import isValid

ADVANCED = ("DailyPatrolTab", "HabitatCycleTab", "EggsTab", "RoutePlanTab", "GatherTab", "AgentPanel", "ChildAppsTab")      # 前五页平时不登记，见 config.custom_tabs


class AdvancedPages:
    """听 Mode.changed，自己不记也不改用的是哪种模式。"""

    def __init__(self, window, mode):
        self.window, self.mode, self.toast = window, mode, None
        self.keys = [key for key, page in window._pages.items()
                     if type(page).__name__ in ADVANCED and window.navigation.has_item(key)]
        mode.changed.connect(self.switched)
        window.stack.currentChanged.connect(self.sync)
        self.sync()

    def sync(self, *_args) -> None:
        """简易里从别处（新手引导、别的页上的按钮）打开了藏着的页时，左栏先露出它，免得找不到自己在哪；走开再藏起来。"""
        here = self.window.stack.currentWidget()
        for key in self.keys:
            self.window.navigation.item(key).setVisible(self.mode.advanced or here is self.window._pages.get(key))

    def switched(self, *_args) -> None:
        host = getattr(self.window, "_kibo_pages", None)
        if self.mode.advanced:
            self.sync()
            if host is not None:
                host.restore()
            say = "已经换成进阶。多出来的页在左边，正在跑的不受影响。"
        else:
            away = host.put_away([self.window._pages[key] for key in self.keys]) if host is not None else 0
            self._leave(host)
            self.sync()
            say = "已经换成简易。" + (f"收起了 {away} 个进阶才有的小窗，换回来还在原处。" if away else "进阶里改过的设置还在用。")
        if self.toast is not None and isValid(self.toast):
            self.toast.close()                      # 来回点几下，只留最后一句
        self.toast = show_toast(self.window, say)

    def _leave(self, host) -> None:
        """主窗口正看着要藏起来的页，就换到首页。首页自己在外面的小窗里时，换到还在主窗口里的第一页。"""
        page = host.current()[0] if host is not None else self.window.stack.currentWidget()
        if page is None or page.objectName() not in self.keys:
            return
        rest = [p for key, p in self.window._pages.items() if key not in self.keys and self.window.stack.indexOf(p) >= 0]
        home = next((p for p in rest if type(p).__name__ == "HomeTab"), rest[0] if rest else None)
        if home is not None:
            self.window.switch_to(home)
