"""Qt 自带的几个词的中文：确认框上的「是」「否」「关闭」，输入框右键的「复制」「粘贴」，数字框右键的「加一点」「减一点」。

软件的字都是中文，可这些是 Qt 自己画的，没有中文包就写英文（12-22 全新安装试出来的：「去捡蛋」的确认框写着 Yes / No）。
另有两句是 ok-script 后台画面那一页自己没翻的：登录没成的时候要照着做，不能是英文。
"""
from __future__ import annotations

from PySide6.QtCore import QTranslator

WORDS = {
    "&Yes": "是", "Yes": "是", "&No": "否", "No": "否", "Yes to &All": "全部是", "N&o to All": "全部否", "OK": "好", "&OK": "好",
    "Cancel": "取消", "&Cancel": "取消", "Close": "关闭", "&Close": "关闭", "Save": "保存", "&Save": "保存", "Save All": "全部保存", "Discard": "不保存",
    "Don't Save": "不保存", "Apply": "应用", "Reset": "重置", "Restore Defaults": "恢复默认", "Help": "帮助", "Open": "打开", "Retry": "再试一次", "Ignore": "忽略", "Abort": "中止",
    "&Undo": "撤销", "&Redo": "重做", "Cu&t": "剪切", "&Copy": "复制", "&Paste": "粘贴", "Delete": "删除", "Select All": "全选", "Copy &Link Location": "复制链接",
    "&Select All": "全选", "&Step up": "加一点", "Step &down": "减一点",
    "Automatic sign-in failed (code {code}). Enter your Windows account password to sign in.": "自动登录没成（代码 {code}）。请填登录这台电脑用的密码，不是 PIN。账号没有密码的，先用自己的桌面跑。",
    "Enter password": "填密码",
}
PLACES = {"QPlatformTheme", "QDialogButtonBox", "QMessageBox", "QLineEdit", "QWidgetTextControl", "QAbstractSpinBox", "ChildSessionTab"}
_ours = None


class Words(QTranslator):
    def isEmpty(self) -> bool:
        return False

    def translate(self, context, source, disambiguation=None, n=-1):
        return WORDS.get(source) if context in PLACES else None          # None 是「我不管」，交给下一份；空字符串会把字抹掉


def install(app) -> None:
    global _ours
    if _ours is not None:
        app.removeTranslator(_ours)
    _ours = Words(app)
    app.installTranslator(_ours)
