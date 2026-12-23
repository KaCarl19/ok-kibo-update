"""养成规划：给出现状、目标和库存，算出还差多少材料、去哪个副本刷、各刷几次、要几天。

纯计算：不碰游戏、不发按键、不联网。约定见 docs/spec/growth.md。界面和 AI 通道只要调 plan_growth。
"""
from __future__ import annotations

from .data import NoData, open_data
from .explain import to_dict, to_text
from .model import BadInput, read_request
from .schedule import make_plan


def plan_growth(raw, data=None, root=None):
    """一步到位。raw：手填内容（格式见约定）。返回能转成 JSON 的字典；ok 为 False 时 summary 说原因，problems 逐条列出填错的地方。"""
    opened = None
    try:
        data = data or (opened := open_data(root))
        plan = make_plan(read_request(raw, data), data)
        return {**to_dict(plan, data), "text": to_text(plan, data)}
    except NoData as error:
        return {"ok": False, "summary": str(error), "problems": []}
    except BadInput as error:
        return {"ok": False, "summary": f"有 {len(error.problems)} 处填得不对", "problems": error.problems}
    finally:
        if opened:
            opened.close()
