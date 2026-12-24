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
    # 后台桌面那一页是框架的，它自己写着「子会话」「代理程序」「截图方式」，用户看不懂
    "Child Session": "后台桌面", "Not started": "没开", "Starting": "正在开", "Running": "开着",
    "Runs the game in a separate Windows session, so tasks never use your mouse and keyboard. Select the ChildSession capture to use it. The session stops when ok-script exits.":
        "藏在后面的另一块桌面，游戏开在那里跑，不占你的鼠标键盘。关掉软件，它和里面的游戏会一起关。",
    "Press Start to sign in the child session.": "点「启动」就打开。",
    "Session {id}": "桌面开着", "agent: {admin}": "软件的助手在里面（{admin}）", "admin": "管理员身份", "not admin": "不是管理员身份",
    "agent: starting...": "软件的助手还没进去", "game: not started": "游戏没开", "game: {title} {width}x{height}": "游戏开着（{width}×{height}）",
    "Child sessions are off in Windows. Enable them in Settings.": "Windows 的后台桌面功能没开。点下面的「设置」，再点「启用」。",
    "Child sessions in Windows": "Windows 的后台桌面功能", "Enabled": "开着", "Off. Needs admin once.": "没开。要用管理员身份开一次。",
    "Enabling child sessions needs admin. Restart this app as admin and try again.": "要用管理员身份打开软件，才开得了这个功能。关掉软件，右键它的图标，选「以管理员身份运行」，再来一次。",
    "Child sessions enabled.": "打开了。", "Windows refused to enable child sessions.": "Windows 没让打开。先用你自己的桌面跑。",
    "Start with ok-script": "打开软件时自己打开它", "When the ChildSession capture is selected, start the child session with ok-script.": "选了在后台跑，打开软件时就把后台桌面也打开。",
    "Run the agent as admin": "助手用管理员身份", "Needed when the game runs as admin; starts elevated without a UAC prompt in the child session.": "游戏是用管理员身份开的，就要开着这个。",
    "Close in the child session": "别让这些软件跟着开", "Startup apps to close in the child session only, comma separated.": "只管后台桌面里的，用英文逗号隔开。",
    "Child session sign-in": "登录后台桌面",
    "Enter your Windows account password (not the PIN). For a Microsoft account, this is the Microsoft account password. It is saved in Windows Credential Manager.":
        "填登录这台电脑用的密码，不是 PIN。用微软账号登录的，填微软账号的密码。密码存在 Windows 自己的凭据管理器里。",
    "Not saved (automatic sign-in)": "没存，直接登录", "Forget": "忘掉", "Forget password": "忘掉密码",
    "Sign-in failed (code {code}). If your password changed, forget the saved password and connect again.": "没登录进去（代码 {code}）。密码改过的，点「忘掉密码」，再点「启动」重新填。",
    "Could not start the child-session agent: {error}": "软件的助手没能进到后台桌面里：{error}", "Could not start the session view: {error}": "后台桌面的画面没打开：{error}",
    "Stop the child session?": "关掉后台桌面？", "Closes the game in the child session. It also stops when ok-script exits.": "里面的游戏会一起关。关掉软件的时候，它也会关。",
    "Windows refused to sign out the child session.": "Windows 没让关掉后台桌面。",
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
