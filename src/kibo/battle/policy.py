"""战斗策略参数：先打谁、什么时候换人、撤退线、星决技留不留。只是一组数，不读画面也不按键。

开打之前定好，战斗里由 controller.py 照着执行，不等 AI 回话。界面和 AI 都走 change()：
填错了会一次说清所有问题和能填什么，不会悄悄改成别的值。约定见 docs/spec/battle.md。
"""
from __future__ import annotations

from dataclasses import dataclass, fields, replace

# 名字 → (说明, 能填什么)。能填什么：bool 是开关，一组字是选项，两个数是范围（两头都算，整数项只收整数）。
RULES = {
    "target": ("先打谁", ("当前", "血少的", "首领", "小怪")),
    "ultimate": ("星决技怎么用", ("好了就放", "留给破绽", "不放")),
    "counter": ("要不要反制", bool),
    "dodge": ("要不要闪避", bool),
    "evade_with_skill": ("躲攻击时先用出手带无敌的技能", bool),
    "swap": ("要不要主动换人", bool),
    "swap_every_s": ("两次主动换人至少隔几秒", (1, 60)),
    "swap_hp": ("主控血量低于百分之几就换血多的上", (0, 90)),
    "retreat_hp": ("撤退线：还能打的人血量都低于百分之几就撤", (0, 90)),
    "stop_downs": ("倒下几个人就撤", (1, 3)),
    "max_s": ("一场最多打几秒，超过就撤", (10, 1800)),
    "counter_lead_ms": ("反制在命中前多少毫秒按下", (50, 450)),
    "dodge_lead_ms": ("闪避在命中前多少毫秒按下", (30, 280)),
    "lag_ms": ("从截图到键真正按下平均要多少毫秒", (0, 600)),
}


@dataclass(frozen=True, slots=True)
class Policy:
    target: str = "当前"
    ultimate: str = "好了就放"
    counter: bool = True
    dodge: bool = True
    evade_with_skill: bool = True
    swap: bool = True
    swap_every_s: float = 8         # 换人点数 8 秒回一点（全局战斗配置）
    swap_hp: int = 45
    retreat_hp: int = 25
    stop_downs: int = 2
    max_s: float = 180
    counter_lead_ms: int = 250      # 反制按下后 0 到 0.5 秒有效，取正中间
    dodge_lead_ms: int = 150        # 完美闪避只认命中前 0.3 秒，取正中间
    lag_ms: int = 200               # 截图到读完约 60 毫秒，加按键 80 到 200 毫秒

    def __post_init__(self):
        if wrong := [text for f in fields(self) if (text := _problem(f.name, getattr(self, f.name)))]:
            raise ValueError("；".join(wrong))


def _allowed(rule):
    if rule is bool:
        return "是或否"
    return "、".join(rule) if isinstance(rule[0], str) else f"{rule[0]} 到 {rule[1]}"


def _problem(name, value):
    label, rule = RULES[name]
    if rule is bool:
        good = isinstance(value, bool)
    elif isinstance(rule[0], str):
        good = isinstance(value, str) and value in rule
    else:
        whole = not name.endswith("_s")     # 只有秒数可以带小数
        good = type(value) in ((int,) if whole else (int, float)) and rule[0] <= value <= rule[1]
    return "" if good else f"「{label}」要填{_allowed(rule)}，收到的是 {value!r}"


PRESETS = {"稳妥": Policy(), "进取": Policy(swap_hp=25, retreat_hp=10, stop_downs=3)}


def preset(name):
    if name not in PRESETS:
        raise ValueError(f"只有这几档：{'、'.join(PRESETS)}")
    return PRESETS[name]


def change(values, base=None):
    """在 base（默认稳妥档）上改几项，另出一份。有一项不合法就整份不收，并列出全部问题。"""
    if not isinstance(values, dict):
        raise ValueError("策略要按「名字: 值」来填")
    wrong = [f"没有「{name}」这一项，能改的是：{'、'.join(RULES)}" for name in values if name not in RULES]
    wrong += [text for name, value in values.items() if name in RULES and (text := _problem(name, value))]
    if wrong:
        raise ValueError("；".join(wrong))
    return replace(base or Policy(), **values)


def describe():
    """给界面和 AI 看的参数表。"""
    default = Policy()
    return [{"name": name, "label": label, "allowed": _allowed(rule), "default": getattr(default, name)}
            for name, (label, rule) in RULES.items()]
