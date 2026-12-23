"""计算工具的统一入口：概率、次数、天数这类数字只从这里出，模型不自己算。只算数，不产生任何键鼠输入。

登记新工具：写好函数（返回 knowledge.reply 那种四个字段的结果），在文件末尾加一条 register(Tool(...))，
再到 tools.py 的 _ROWS 里加一行（归在哪组、什么时候用），漏了测试会报。参数说明从 listing() 来。约定见 docs/spec/knowledge.md。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from src.kibo import odds
from src.kibo.channel import knowledge

MAX_PARAMS = 4           # 参数再多，普通模型就填不对了
YES, NO = ("true", "yes", "1", "是", "对"), ("false", "no", "0", "否", "不", "")
TYPES = {"string": "文字", "number": "数字", "boolean": "是或否"}


@dataclass(frozen=True)
class Param:
    name: str
    type: str                    # string、number、boolean
    about: str
    unit: str = ""
    default: object = None       # None 表示必填


@dataclass(frozen=True)
class Tool:
    name: str
    about: str                   # 一句话说明
    params: tuple
    run: Callable


TOOLS: dict[str, Tool] = {}


def register(tool):
    if tool.name in TOOLS:
        raise ValueError(f"计算工具「{tool.name}」登记过了")
    if len(tool.params) > MAX_PARAMS:
        raise ValueError(f"计算工具「{tool.name}」的参数超过 {MAX_PARAMS} 个")
    TOOLS[tool.name] = tool
    return tool


def listing():
    """全部计算工具的说明，给工具目录用。"""
    return [{"name": t.name, "about": t.about, "params": [
        {"name": p.name, "type": p.type, "about": p.about, "unit": p.unit, "required": p.default is None, "default": p.default} for p in t.params]}
        for t in TOOLS.values()]


def _read(param, value):
    """模型常把数字、是否写成文字，这里换回来；换不了就抛 ValueError。"""
    if param.type == "number":
        found = None if isinstance(value, bool) else knowledge.read_number(value, None)
        if found is None:
            raise ValueError
        return found
    if param.type == "boolean" and not isinstance(value, bool):
        word = str(value).strip().lower()
        if word not in YES + NO:
            raise ValueError
        return word in YES
    return value if param.type == "boolean" else str(value)


def call(name, /, **given):
    """按名字调一个计算工具。不认识的参数不用，但会告诉对方。工具自己的参数也可以叫 name。"""
    tool = TOOLS.get(name)
    if tool is None:
        return knowledge.reply(False, f"没有「{name}」这个计算工具。能用的有：{'、'.join(TOOLS)}。", {"status": "no_tool"})
    ready = {}
    for p in tool.params:
        value = given.get(p.name)
        if value is None:
            if p.default is None:
                return knowledge.reply(False, f"还缺 {p.name}（{p.about}{f'，单位：{p.unit}' if p.unit else ''}）。", {"status": "bad_params"})
            continue
        try:
            ready[p.name] = _read(p, value)
        except (TypeError, ValueError):
            return knowledge.reply(False, f"{p.name} 要填{TYPES[p.type]}{f'，单位：{p.unit}' if p.unit else ''}，收到的是「{value}」。", {"status": "bad_params"})
    result = tool.run(**ready)
    extra = [key for key in given if key not in {p.name for p in tool.params}]
    if extra:
        result["data"]["ignored"] = extra
    return result


register(Tool("special_odds", "算某种奇波、某个群落或某张图出特殊奇波（异色、闪光、星彩）的概率，以及大概要多久。", (
    Param("name", "string", "奇波名、群落编号（如 群落12）或地图名；不填就报全部奇波的范围", default=""),
    Param("per_hour", "number", "每小时能看或能打几只，用户说过才填，别自己估", "只/小时", 0),
    Param("seen", "number", "已经看了几只，一只特殊的都没有", "只", 0),
    Param("family", "boolean", "连同进化系一起算", default=False)), odds.special_odds))
