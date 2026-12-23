"""只读核对三维巡游路线与当前子会话定位。"""
from math import dist
import time

from ok import BaseTask

from src.kibo import nearby_patrol, susu
from src.kibo.habitat_patrol import Survey
from src.kibo.map_service import MapService, uses_child_session
from src.kibo.mesh_sketch import drafts
from src.kibo.patrol import DATA, PROJECTIONS, REGIONS, VERSION, Hold, Route, preflight, require
from src.kibo.patrol_mesh.apc_entry import collect, snapshot
from src.kibo.patrol_mesh.apc_flight import coordinate, finite
from src.kibo.patrol_mesh.apc_hud import checked_window, sample_hud
from src.kibo.patrol_mesh.apc_local import cached, load


FOLDER = DATA / "terrain_local" / VERSION
SKETCH = "仅预检地图手绘路线"
ON_SITE = "核对子会话静止定位"
HUD = "核对动作提示"
NEARBY = "试算附近群落"
EGGS = "仅演练拾蛋"
EGG_GUIDE = "请在「捡蛋点」页选择地图，点击「演练拾蛋」。本次未启动任务，不操作游戏。"


def check_nearby(service, terrain, prepared, catalog, anchor, stopped, *, clock=time.time):
    previous = anchor
    invalid = False

    def changed():
        nonlocal previous, invalid
        if invalid or stopped():
            invalid = True
            return True
        current = snapshot(service)
        now = clock()
        invalid = not (current.valid is True and type(current.generation) is int
                       and current.generation == anchor.generation and current.region == anchor.region == terrain.region
                       and current.mounted is anchor.mounted and current.scale == anchor.scale
                       and coordinate(current.xy) and dist(current.xy, anchor.xy)*anchor.scale <= 1.5
                       and finite(current.frame, current.received, now) and 0 < current.frame <= current.received <= now
                       and 0 <= now-current.frame <= .65 and 0 <= current.frame-previous.frame <= .85
                       and (previous == current or (current.frame > previous.frame and current.received > previous.received)))
        previous = current
        return invalid

    require(not changed(), "附近试算定位已失效")
    try:
        result = nearby_patrol.diagnose(terrain, prepared, catalog, anchor.xy, changed)
    except Hold:
        require(not invalid, "附近试算期间定位或会话已变化")
        raise
    require(not changed(), "附近试算期间定位或会话已变化")
    return result.summary()


def bind_location(regions, cancelled):
    from ok.child_session.win_api import child_session_id, current_session_id

    service = MapService.running()
    require(service is not None and uses_child_session() and service._child_session is True,
            "请在原生子会话开启地图定位")
    session = child_session_id()
    require(type(session) is int and session > 0 and session != current_session_id(), "未确认当前子会话")
    generation = service.generation
    region = service.region
    require(region in regions, "请等待所选地图定位稳定")

    def stopped():
        return (cancelled() or MapService.running() is not service or service.generation != generation
                or service.region != region or service._child_session is not True or not uses_child_session()
                or child_session_id() != session)

    return service, region, stopped, session


def check_plan(config, cancelled, report, folder=FOLDER, *, task=None):
    practice = config.get(EGGS, False)
    require(type(practice) is bool, "拾蛋演练设置无效")
    if practice:
        require(not any(config.get(name) for name in (SKETCH, ON_SITE, HUD, NEARBY)),
                "拾蛋演练需单独运行，请关闭手绘和现场核对选项")
    hud = config.get(HUD) is True
    nearby = config.get(NEARBY) is True
    require(not nearby or config.get(ON_SITE) is True, "试算附近群落需同时开启子会话静止定位")
    require(not hud or (config.get(ON_SITE) is True and task is not None), "核对动作提示需同时开启子会话静止定位")
    regions = tuple(region for region, name in REGIONS.items() if config.get(name) is True)
    require(regions, "请至少选择一张地图")
    require(not cancelled(), "已停止")
    require(folder.name == VERSION and folder.is_dir(), "本机缺少对应版本的三维网格")
    require(config.get(EGGS, False) is practice, "预检模式已变化")
    if practice:
        from src.kibo.egg_collection import rehearse

        def stopped():
            selected = tuple(region for region, name in REGIONS.items() if config.get(name) is True)
            return (cancelled() or config.get(EGGS) is not True or selected != regions
                    or any(config.get(name) for name in (SKETCH, ON_SITE, HUD, NEARBY)))

        result = rehearse(folder, susu.load(), regions, stopped, report)
        require(not stopped(), "已停止或拾蛋范围已变化")
        return result.summary()
    sketches = ()
    if config.get(SKETCH) is True:
        sketches = tuple(drafts.snapshot(region) for region in regions)
        regions = tuple(item.region for item in sketches if item.points)
        require(regions, "请在所选地图上画线")
    binding = bind_location(regions, cancelled) if config.get(ON_SITE) is True else None

    def stopped():
        return ((binding[2]() if binding else cancelled())
                or any(drafts.snapshot(item.region) != item for item in sketches))

    require(not stopped(), "定位或草稿已改变")
    if sketches:
        routes = tuple(Route(item.region, REGIONS[item.region], item.region, item.points)
                       for item in sketches if item.points)
        preflight(folder, routes, stopped, lambda index, route, message: report(f"{route.name} · {message}"))
        summary = f"已核对 {len(routes)} 条手绘路线"
    else:
        survey = Survey(folder, susu.load())
        trials = survey.check(regions, stopped, lambda trial: report(f"已复核 {trial.name}"))
        main = [trial for trial in trials if not trial.alternative]
        passed = sum(not trial.reason and trial.passed == trial.attempts and trial.prefix == trial.stops
                     for trial in main)
        short = [trial for trial in trials if trial.alternative and not trial.near]
        sites = {(trial.alternative.region, uid) for trial in short for uid in trial.covered}
        near = {(trial.alternative.region, uid) for trial in trials if trial.near for uid in trial.covered}
        summary = (f"主补线完整模拟通过 {passed}/{len(main)} 条，短线 {len(short)} 条覆盖 {len(sites)} 处，"
                   f"另有近距候选 {len(near)} 处")
    require(not stopped(), "定位或草稿已改变")
    if binding:
        service, region, _, session = binding
        catalog = susu.load()
        terrain = load(folder, region, catalog)
        require(tuple(terrain.mesh.map_params) == PROJECTIONS[region], "地图比例已变化")
        if nearby:
            report("正在构建本区三维安全方格")
            prepared = nearby_patrol.prepare(terrain, cached(folder, region), catalog, stopped)
        report("正在核对子会话定位，请保持静止")
        if hud:
            from ok import og
            client = og.device_manager.child_session_client()
            window = checked_window(client, session, stopped)

            def verify_window():
                require(checked_window(client, session, stopped) == window, "静止核对期间窗口或尺寸变化")

            result, anchor = collect(service, {region: terrain}, stopped, tick=verify_window,
                                     with_fix=True, wait_mount=True)
        elif nearby:
            result, anchor = collect(service, {region: terrain}, stopped, with_fix=True)
        else:
            result = collect(service, {region: terrain}, stopped)
        require(not stopped() and result["region"] == region, "现场已变化，本次核对无效")
        space = "上方静态净空通过" if result["vertical_clear"] else result["vertical_reason"]
        summary += f"。{REGIONS[region]}连续定位 {result['continuous_frames']} 帧，{space}，尚未确认触地"
        if hud:
            def recognize(crop):
                return "".join(box.name for box in task.ocr(frame=crop, threshold=.85))

            report("正在交叉核对骑乘状态、按键和动作栏文字")
            label = sample_hud(service, anchor, client, session, window, stopped, recognize, task.sleep)
            require(not stopped(), "现场已变化，本次核对无效")
            summary += f"。动作栏核对 8 次，{label}"
        if nearby:
            if hud:
                verify_window()
                original = anchor
                _, anchor = collect(service, {region: terrain}, stopped, tick=verify_window, with_fix=True, wait_mount=True)
                require(anchor.mounted is original.mounted and dist(anchor.xy, original.xy)*anchor.scale <= 1.5,
                        "动作核对后定位已变化")
            report("正在试算附近群落，请保持静止")
            summary += "。" + check_nearby(service, terrain, prepared, catalog, anchor, stopped)
            if hud:
                verify_window()
    return summary + "。本次未飞行、扫描或战斗。"


class MeshPlanTask(BaseTask):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "三维路线预检"
        self.description = "模拟三维路线或检查手绘路线。可核对已运行的 PC 子会话定位，不移动角色。"
        self.default_config.update({name: True for name in REGIONS.values()})
        self.default_config.update({SKETCH: False, ON_SITE: False, HUD: False, NEARBY: False, EGGS: False})
        self.config_description[EGGS] = "勾选后开始按钮仅提示离线入口。请在「捡蛋点」页选择地图并演练。"
        self.config_description[NEARBY] = "需同时开启子会话静止定位。只试算 100 米内群落，复测建议不代表已核对路径。"
        self.config_description[HUD] = "需同时开启子会话静止定位。只核对动作栏提示，不能确认触地。"

    @property
    def egg_practice_hint(self):
        # 旧配置缺少开关时仍可正常预检。未加载或损坏的设置不能回落到启动游戏。
        if isinstance(self.config, dict) and self.config.get(EGGS, False) is False:
            return ""
        return EGG_GUIDE

    def run(self):
        from ok.child_session.protocol import AgentError

        def cancelled():
            return not self.enabled or self.exit_is_set()

        try:
            summary = check_plan(self.config, cancelled, self.log_info, task=self)
        except AgentError:
            summary = "子会话连接中断，已停止预检。"
        except Hold as error:
            summary = f"三维预检停止，{error}"
        except (OSError, ValueError, KeyError, IndexError, TypeError, ImportError):
            summary = "三维预检停止，请检查本机地形、路网版本及定位状态。"
        if not cancelled():
            self.log_info(summary)
