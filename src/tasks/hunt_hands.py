"""反复打一种奇波：群落循环（src/kibo/hunt_loop.py）要的眼睛和手，接在自动跑图任务上。约定见 docs/spec/hunt.md。

按键只走任务已有的出口：飞、落、上下坐骑是跑图那一套，打是战斗的快手，调档是作业的手。这里不导入输入库，也不直接叫输入助手。
流程一拍一拍地走；飞一趟、换一次档却是一口气做完才回来，那几分钟里由 _watching 替它看着：用户叫停、路上冒出特殊奇波，当场打断。
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from functools import lru_cache, partial, wraps
from math import dist
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from ok.task.exceptions import CaptureBusyException, CaptureException, FinishedException, TaskDisabledException, WaitFailedException

from apmap.bsm.kibo_screen import FOCAL, RIM_MIN
from src.kibo import account, camera_check, capture_plan, catch_skips, consent, far_sight, foot_lane, game_settings, hunt_plan, leg_times, outfit, servers, skim
from src.kibo.battle import data as battle_data
from src.kibo.battle import play, roster
from src.kibo.battle.heads import Heads, Names, alike
from src.kibo.battle.arms import Arms
from src.kibo.battle.blows import Blows
from src.kibo.battle.hud import ELEMENTS, BattleHud, look as look_over
from src.kibo.battle.team import WEIGHTS
from src.kibo.camera_agent import ChildInputError, his_keys, his_turn
from src.kibo.channel import tier, work
from src.kibo.channel.pages import recognise
from src.kibo.channel.scenes import TIER_NAMES, WORLD
from src.kibo.game_launcher import LaunchPaused, try_again
from src.kibo import ai_control, game_locale, scan_range, server_trial
from src.kibo.hunt_loop import NEAR_M as BY_ONE_M
from src.kibo.hunt_loop import BEYOND, BROKEN, CHASED, DEN, FIRM, HANDS, HIT, LEVEL_SAYS, NOBODY, SOME, UNSURE, HuntLoop, Limits, Look, Result, Rules, Store
from src.kibo.kibo_marks import CROSSED, CROSSED_M, FLOATS, METRED, RIM_M, SIDE_M, SIGHT_M
from src.kibo.records import BEIJING
from src.kibo.route import MotionDirection, Waypoint, angle_diff, bearing
from src.kibo.run_summary import BackfillEnd
from src.kibo.species_index import SPECIES
from src.kibo.spot_approach import Approach
from src.tasks import deaf_hands
from src.tasks.AIControlTask import RISK, _Hands, look_at

logger = logging.getLogger(__name__)
ORDER, STATE, REACH = work.USER / "hunt_order.json", work.USER / "hunt_state.json", work.USER / "hunt_reach.json"
RANGED = True                            # 队里有够得着远处的，够不着的时候换她上来打天上的（主人 2026-12-28）。谁够得着，边打边试，两下打中就记住。只打看清过名牌、九米以内的：再远头上不写 SPECIAL。填假就是老样子，等它降下来
AUTO, HERE = 0, -1                       # 单子上「谁上场打」不写几号位的两种：自动挑练度最高的；到了那里谁在场谁打
FAR_HEROES = frozenset((101003, 103002, 107001, 107002, 108002, 108003, 112002))        # 普攻够得着远处的：寒悠悠、红宝石、西芙莉雅、米砂、璐璐卡、米蒂、艾妮丝。客户端里她们普攻锁敌 25 米，别人 10 到 15 米（skillsub_logic.lockRange，资源版本 35614636）。新出的角色不在里面，就只按练度挑
HIGH_LEAST = .3                          # 先调高了的那一档，画面上最好的一张不到这么多，就一张不投，调回打的那一档再抓。打的那一档照旧（capture_plan.Rules.least，一成）。首席 2026-12-25 定
GUNNERS = frozenset((101007,))            # 拿的是弓、火枪（hero.weaponType 7、8），普攻锁敌没有 25 米那么远的：芃芃。姬瑟贝露（112001）也算这一类，可她抡的是大家伙，12-29 实机要贴到跟前才打得着，去掉了
CLOSE = .9                               # 练度差不到一成的，当差不多
HUNTING = "first_r2", "打群落"            # 第一次用要点头，记在 consent 里的编号
DRESSING = "first_r2", "换编队"           # 开跑前替他换编队、跑完换回去，另外点一次头
PICKING = "first_r2", "换小队"            # 先从他编好的几队里挑一队。问换编队的时候说过「不碰别的队」，所以又是一条
FIRST = ("软件会自己飞到你选的奇波那里，把普通的打掉，等它们重生再打，一直等到出现特殊奇波（异色、闪光、星彩）。\n\n"
         "它会先把大世界等级调到单子上选的那一级（不改就是最低的，打得最快）；出了特殊奇波，先调到能选的最高档再抓（单子上可以关掉）；结束时调回原来的。打怪不能撤回。\n\n"
         "看到特殊奇波马上停手，绝不去打它，停在旁边叫你来。你另外看过用卡的清单、点了同意，它才会自己用星结卡抓。\n\n"
         "长时间挂着有封号风险。随时能点「停止」：它先离开战斗，把等级调回去再停，十几秒到一两分钟。等不及就再点一下「马上放手」；"
         "那样的话，等级要你自己在大地图左上角调回来。")
REGIONS = hunt_plan.MAPS
ANYWAY = {"sweep": "不扫了，直接刷", "leftover": "照样开始", "newday": "接着刷", "vanished": "知道了，接着刷"}      # 单子上写了 anyway 的，这几句照这样答
SCREENS = {**dict.fromkeys((*WORLD, "battle", "boss_battle"), "world"), "defeated": "down",
           **dict.fromkeys(("offline", "launcher", "title", "login", "update"), "lost"),
           **dict.fromkeys(("popup", "notice", "reward", "monthly_card", "home_exit", "home_enter", "dialogue"), "popup")}
# 一场没打成的缘故，接在「先跳过」后面。downs、retreat 是队伍打不下去了，由流程停下来请用户补血
OVER = {"none": "走近了又不见了", "stuck": "走不过去", "unsure": "小地图一直看不清", "miss": "打了一阵没掉血", "health": "看不清队伍的血量",
        "blind": "看不到战斗画面", "boss": "碰上首领了", "strong": "等级比队伍高太多", "timeout": "打了太久", "hidden": "一直在挨打，看不到是谁",
        "high": "它们飞得太高，近战够不着", "mixed": "和别的奇波挤在一起，怕打错", "busy": "跟前老有新的冒出来，一直没法动手", "unread": "有奇波，可是认不清是不是要打的，没敢打"}
TAKEN_BACK = "你收回了「反复打奇波」的同意"
FOREIGN_NAMES = "奇波的名字是日文的，一下都没打：名字读不懂，就少一道认特殊奇波的。汉化要连奇波的名字一起翻过来，才能反复打奇波。跑图、捡蛋、捡宝箱不受影响。旁边有玩家的，走到没人的地方再试一次"
LOST_NAMES = "好几只奇波的名字看不懂，没有打它们，先停下了：多半是汉化没翻到，名字读不懂，就少一道认特殊奇波的。汉化要把奇波的名字都翻过来，才能反复打奇波。跑图、捡蛋、捡宝箱不受影响。旁边有玩家的，走到没人的地方再试一次"
ODD_MOST, DIM_MOST = 3, 5   # 读懂过名字以后，又有这么多只的名字是日文的、接连这么多只说不准是什么字，就停
DRESS_BACK = "你收回了「换编队」的同意"
DRESS_WHOSE = "游戏重新登进去过，还没认准是不是原来那个号"
NO_FLY, TOWN = "那里在不能飞的地方，不落。", "那里在城里，不落。"           # TOWN：只是在城区，离首领、岩壁、空气墙都不近。人停在外面投得到（route_catch）
KIBO_OUT, PAUSED = "自己的奇波收不回来，或者看不清收好了没有", "你按了暂停"
RUN_S, RUN_MPS = 25., 6.                  # 跑开最多跑几秒、每秒最多几米
STRUCK = "路上挨打了"                    # 走着、召着坐骑的时候挨打：这件事先放下，由流程还手（hunt_loop.HIT）
STOPS = PAUSED, "你按了停止", "路上看到了特殊奇波", "正在收尾", STRUCK           # 自己掉头的，不是没飞成
AGAIN, STOLEN = 5, "别的程序老是跑到游戏前面，没做成"           # 自己的桌面：一件事因为他切走，最多从头再做几回
AWAY_LONG = "你切出去满 3 分钟了"         # 和跑图一样长：看门狗满 3 分钟停整趟
TROUBLE = (RuntimeError, ValueError, OSError, LookupError, CaptureException, CaptureBusyException, WaitFailedException, ChildInputError, cv2.error)
HELD_S = 10.                             # 用自己的桌面：他一直按着 Alt、Ctrl、Win 的，最多等他松这么久
ENOUGH = TaskDisabledException, FinishedException, LaunchPaused, BackfillEnd        # 任务停了、要人登录、付费画面、风险勾取消：不能再动手了

# 下面这些是猜的，第一次实机照记录改
GUARD_M, FELL_S = 1., 1.5      # 挨打还手，一回最多打几分钟（流程的 GUARD_S 先到）；下坐骑、落地这么久以内掉的血，不算让谁咬的
FEEL_S, SURE_LOOKS_S = .3, 3.  # 跑着的时候隔这么久看一眼血；飞不起来、像是在打的，最多再看这么久是不是挨打了
RUN_BITES, SHY_BITES = 1, 3    # 跑开的时候挨了几口就不跑了：普通的追着，回头打；旁边有特殊奇波的，多跑一会儿，再不行传送走
HAZY_S = 300.                   # 没看清的那只，从看到到叫他最多隔这么久还照当时的地方标
JUST_S, HEAD_M = 3., 12.        # 头上那行字是这么久以内看到的，它就在人旁边；照人站的地方标它，差不了这么多米
SAFE_M, CLEAR_OF_M = 20., 40.  # 停在传送点这么近、离它们站的地方这么远，就算安全
BESIDE_M = 30.          # 站在地上、离最近的站位这么近，就算已经在旁边，不用再飞
PORTS = "森彩灵蝶",      # 首领图标也当传送点用的：落点在它的领地外面，主人 2026-12-26 自己这么走。洞里的那个（怯影之翼）归 caves.py
WIDE_M = 40.            # 只叫用户来抓的，特殊奇波旁边 25 米内没有平地，就放远到这里再找
CLOSE_M = 20.           # 离特殊奇波要更近：21 米以外看不清它旁边有没有挨着普通的，不投（capture_hands.py）
LEASH_M = 50.           # 追着打，离最近的站位这么远就不追了
STROLL_NEAR_M = 42.     # 一边打一边走过去的，最远从这么远开始：要比 LEASH_M 近一截
FOLLOW_M = 15.          # 跟着飞得太高的走、闪着跑，最多离最近的站位这么远
DARK_S = 1.5            # 战斗界面不见了这么久，才去认是哪一屏
FAR_S = 1.              # 画面上的标记这么久没查过，就算看不清
SEEN_S, SEEN_M = 60., 150.      # 这么久以内、这么近看准过的标记，就是眼前这只。150 米和跑图记特殊奇波时一样
SAME_M = 40.            # 两个标记离这么近就是同一只，定位线程自己也这么算
LEFT_S, KNOWN_S = 10., 5.       # 说过先不管一只以后又看到一只：最多再看这么久；认得出自己在哪以后连着看满后面这么久，才说得清是不是它
LEFT_M, SEEN_GAP_S = 30., 6.    # 人离它（或者离他答话时站的地方）这么近才认；两眼隔了这么久，中间多半开过大地图，从头看
BLINK_S, POINT_S = 3., 30.      # 说好先不管的那只，照方向认：定位断了这么久以内，拿断之前站的地方算；要交给他的那只，这么久以内看到的都指着一处，才说它就在那里
ALONE_S = 60.           # 小地图上的图标一灭两到四秒（2026-12-31 实机），打着的时候也不画，头顶的标记却在：这么久以内定位线程看到的都指着说好先不管的那只，米数又对得上，这个标记就还是它的
UNREAD_M = 100. - SIDE_M        # 小的标记读不出米数，多半是一百米外写着三位数：只对得上离人这么远以外的
SIDE_LOOK, SIDE_FLY_M, SIDE_S = True, 70., 12.         # 停下以后、叫他以前，只在小地图边上露过方向的：往旁边横着飞这么远再回来，看它到底远不远（_sidelong）；方向用这么久以内看到的。填假就是老样子，直接回去看、叫他
SIDE_MORE_M, SIDE_MORE_S = 55., 3.      # 飞完一段还说不准、这几秒里图标还在边上的，顺着同一边再飞这么远：一百五到两百米的，七十米证明不了
SIDE_TRIES = 2                  # 从来没见过远的（far_sight.met）、扫描范围也没调大过的：一趟里头这么多回照飞，都没飞出个远的来，这一趟就不再飞。改版以前边上那只都在一百米以内，飞了白花半分钟
SIDE_WAITS = 10                 # 飞以前等它露面，最多看这么多眼，半秒一眼
VIEW_OLD_S, SPUN_S, SPUN_DEG = .45, 1.5, 15.    # 镜头朝哪边是定位线程量的：那张画面比现在早这么久以上，或者这么久以内两次量的差出这么多度（镜头正在转），就当不知道浮标朝哪边
PAIR_DEG = 12.                  # 画面上的浮标和小地图边上的图标，方向差到这么多度以内才当是同一只
FAR_SAY_S = 60.                 # 为了离得远放过一只，隔这么久才再记一行
WINDS = "北", "东北", "东", "东南", "南", "西南", "西", "西北"
HOVER_M, REACH_M, OFF_M = 5., 3., 2.5       # 挪到落点上空时离地这么高、偏这么远以内；离地这么高就下坐骑
SUNK_M = 20.            # 说碰到过一次、账上也到底了的，再往下按这么多米，一定踩到地了
NEAR_M = 12.            # 停下来的地方离落点这么近，就看看能不能就地落
SPARE_M, HIGH_M, TALL_M = 3., 40., 3.       # 一口气起飞：比算出来的多升一点，免得差半米又起飞一次；最多升这么高（原来是 22：以为再高的会边飞边升，20261231_122121 去 93 那一程升到 22 米停了，放平镜头，又站着起飞两回升到 41 米才走，四秒多）；头顶这么高以上有东西才算挡着
STEPS, LOST, CALM_S, CLIMBS, CLIMB_M = 24, 8, .7, 3, 6.     # 最多挪几步；几次认不出位置就算了；挪完等多久；前面有东西挡着，最多升几次、一次几米
TURN_S = .2             # 原地转镜头人不动，只等画面跟上
AIM_S, WALKED_M, STRODE_S = 8., 3., .8         # 小地图箭头是人脸朝哪边，往前走了这么久、走出去这么远，才和镜头一致；停下来以后，记下的方向加上自己转过的，这么久以内作数
SETTLE_S, LATE_S = .3, 6.       # 下了坐骑每隔这么久看一次站稳没有；定位那边改口「没骑着」最多晚这么久，这一阵按已经下来算
ASIDE_M, MOVED_M, ASIDE_S, NO_RIDE_M = 5., 2., 1.4, 5.          # 召不出坐骑：挪开这么远、真动了这么多才算、按着走多久；上回在这么近的地方没召出来，这回先挪再召
TRAIL_S, TRAIL_M, FREE_MPS = 2., 2.5, 2.5         # 照走过的路认镜头朝哪边：看最近这么久，要走出去这么远；和记着的对不上时，还要走得这么快才信它：贴着石头滑过去的方向是歪的，也慢（记录里放开走一秒四米上下，滑着走一两米）
SAME_WAY = 5.        # 小地图箭头两眼差不到这么多度，就是没动过
SHAKE_M = .5         # 站着不动，认出来的位置自己也会晃这么远
ASTRAY, FLIPPED = 60., 135.     # 和记着的方向差这么多度，就照走过的路改；和小地图箭头要差这么多才改：人滑着走最多偏九十度，差得更多的是箭头认反了（28 趟记录里往前走着、箭头认得出的 495 眼，认反的 5 眼都差 160 度以上，滑着走、镜头正在转的不到 135 度）
SQUARE = True           # 往后退过、横着走过、转过大弯，人脸就不朝着镜头那边：再往前走满 STRODE_S 以前，小地图箭头不能当镜头方向。填假就是老样子（12-27 第 4 场：退了一步，问前面走不走得过去，问的是背后）
SCOUT_S = 6.             # 飞过来至少这么久，小地图一路看着没有特殊奇波，落地就不用再等两秒（play.SCOUT）
FIRST_UP = True         # 还骑着、正要往下落的时候，就先按单子上那一位的号：落地就是她，不用站着等两秒再换。骑着换人不甩那一招。填假就是老样子
NEAR_SIDE = True        # 落点挑在来的这一侧：飞过来身子朝着它们，下坐骑镜头甩回背后，正好看得见。填假就是老样子：只看哪里平
SOON = True             # 停稳了就走下一步，不每回都等满 CALM_S、SETTLE_S；降到了直接下坐骑，不再停一下、看一眼。填假就是老样子
SCAN_LAST_M = 48.                         # 飞着的时候四秒换一次人（换人就是扫一圈）：离落点这么近以内，就换成要上场的那一位，之后不再换
DROP_FAR_M, SWAP_S = 16., .8               # 离最近一只这么远以内，离挑好的落点再远也能跳：落了地跑两步就到；刚按过换人的，隔这么久再按下坐骑，挨得太近游戏收不到，要在半空挂四秒才补按（12-29 实机，八处都是）
CATCH_M, HALT_S = 1.5, .7                 # 正上方这么一圈里有比人高的东西，落下来会让它接住；正下方行、再往前滑就不行的，先停稳，最多等这么久
HOP_S, PICK_UP_S = 3., 1.                 # 朝落点再飞一小段：最多按这么久；坐骑从停着到飞起来要这么久（12-29 实机：按 1.6 秒只走了五米）
DROP, DROP_M, DROP_NEAR_M, DRIFT_M = True, 14., 3., 5.       # 飞到跟前就在半空下坐骑、直接落下去：没有摔落伤害，主人自己也这么下（按 T 到头一刀一秒上下）。离挑好的落点这么远以内；离最近一只再近也要有这么远；松开前进还会往前滑这么远。DROP 填假就是老样子：停稳、压到地、再下
HOPS, HOP_M, HOP_MPS = 2, 45., 8.5         # 停早了、底下有树：朝落点再飞一小段，最多这么多回；离得再远就照老样子挪；按着前进一秒飞几米
ON_FOOT = True          # 几十米以内绕几步跑得过去的，跑过去，不上坐骑（起落一趟七八秒）；山洞里的点首领图标传送进去，再跑过去：从口上飞进去的常常认不出位置。填假就是老样子
SKIM_DASH_S = 6.5              # 骑着隔这么久冲一下
SKIM_AGAIN_S = .6              # 没召出来，再往前跑这么久试第二回
SKIM_LEAD_M, SKIM_ASIDE_S = 7., .7          # 骑着的时候朝线上前面这么远的地方去；顶住了往旁边让这么久
CUT_OFF_M = 5.                                      # 往刷新点走以前问碰撞网格：最近也只能走到离它这么多米以外的，算走不到
GLARE_TURNS, GLARE_S = (70., 80.), .5               # 认不出是什么画面的时候，先转这么多度、停这么久再看一眼；填 () 就是老样子，直接开关菜单
PORT_RIDE, PORT_SPARE_S = True, 4.                  # 传送到最近的传送点，再从那里跑过去、贴着地骑过去（_port_in）；False 是老样子，只有首领图标的才这么走。估出来比飞慢不到这么多秒的也这么走：飞的那一程常常比估的慢
SKIM_NEAR_M = 24.          # 贴着地骑过去（kibo.skim，开关是 skim.ON）：离得比这远、hunt_plan.SKIM_M 以内、低处过得去的。边跑边召坐骑，不升高、不放平镜头，到了半空跳下来
SKIM_OVER_M, SKIM_HIGH_M, SKIM_PRESS_S = 1.4, 5., .7       # 脚底比路上至少要的再高这么多就行；高出这么多才往下降；升降一回最多按这么久，按着的时候不转弯
SKIM_PASS_M, SKIM_GLIDE_M, SKIM_JAMS, SKIM_DASH_M = 4.5, 3.5, 4, 45.       # 拐弯的点离这么近就算过了；松开前进还往前滑这么远；让东西挡住了升一截再过，最多几回；离这么远以上的冲一下
SKIM_SUMMON_MPS, SKIM_ASK_S = 8.9, .25              # 坐骑出来以后空格还按着，一秒升几米；没看出骑上了没有，隔这么久再看一眼
AROUND_M, FALLEN_S = 45., 540.   # 打的时候，直着走不到、绕这么多米以内走得到的站位也去看；挨着的那一群的，在这边打倒过的，这么久以内到了那一群不再找（十分钟重生）
BY_M, CORNER_M, EYE_M = 8., 35., 2.6          # 打倒谁的时候离刷新点这么近，那个点就算看过；没看过的离这么近才走过去看；镜头比脚底高几米
BAIT_M = 4.                     # 打着的时候，往前这么几米就进了洞里首领的圈的，不往那边走
FIND_TRIES = 5                  # 要去下一处、认不出自己在哪的，最多等这么几眼
LOOK_M = 2.5                    # 打着的时候照碰撞网格绕着走，朝前面这么远的地方迈
PASS_M, CLOSE_IN_M = 2.5, 6.    # 跑着：拐弯的点离这么近就算过了；离要打的那只这么近就停，后面归开打那一套
JAM_S, JAMS, LOST_S = 1.4, 3, 1.5          # 这么久没往前挪就是让什么卡住了：跳一下，再不行往旁边闪；一共几回不行就算了，照旧飞。认不出位置这么久就站住
NEXT_DOOR_M = 40.       # 单子上别的群离这一群这么近的，它们那边的也追着打
KEEP_OUT, CALL_S, CALL_AGAIN_S = True, 3., 1.2        # 带着的是星云伊欧的，一直召在外面（主人 2026-12-30：「群落循环保持奇波，星云伊欧是召唤出来的状态」「每次没有骑乘的时候查看奇波有没有召唤出来」）。没骑着的时候隔这么久看一眼；刚按过、没在外面的隔短一点。KEEP_OUT 填假就是老样子：来路没看清的先收好再打
ALONG, ALONG_S, NO_PET = True, 60., 3      # 打的时候把自己的奇波带在身边（主人自己就这么打，12-26 录像：群落226 三只飞着的七秒全倒）：它会自己打，天上飞的也够得着。像有特殊奇波马上收回来。隔这么久看一眼还在不在；连着几回召不出来，这一趟就不召了。ALONG 填假就是老样子：上坐骑前收好、不带着打
LIFT_DEG = 14.          # 去打一群的，下了坐骑就把镜头抬高这么多度：平常低着十二度看，飞得高的、站在坡上的都在画面上边外面（12-29 实机第 9 场，两只就在头顶，看都没看见就走了）。模拟里漏的少了八成。填 0 就是老样子
EYE_MORE_S = 5.          # 传送过来只走了几步，小地图没看够 SCOUT_S 秒的：站着再看最多这么久，看清了就带着自己的奇波打。填 0 就是老样子，先把奇波收好、自己打
EYE_BLUR_S = 1.5         # 站着补看的时候，糊一下（战斗说不准、小地图、标记、认不出位置）不满这么久的不从头数，那一会儿不算看过；和流程的 Limits.blur 同一个数。填 0 就是老样子：糊一眼就从头数
WAITED_S = SCOUT_S       # 等满重生以后，站着看满这么久才算看清。没有模拟撑腰，先不缩短：小地图图标比奇波晚几秒才亮，没人量过
SEEN_CLEAR_S, SEEN_CLEAR_M = 120., 90.          # 飞过来的路上看清了没有特殊奇波，这么久以内、离那里这么近的几处，跑过去也算看清了：小地图上百米外的图标都看得到
WALLED = 6              # 站的地方两米半一圈十六个方向，有这么多个挡着，坐骑多半召不出来（12-23 到 12-29 的记录：没成的 17 回里 11 回是，成的 224 回里 30 来回是）：先挪开再召。填 99 就是老样子
TURN_FIRST = True       # 召坐骑以前先把镜头转向要去的那边。填假就是老样子：骑上去以后再转
SOON_S, APART_S, STILL_M = .1, .25, .6         # 隔这么久看一眼停稳没有；隔开 APART_S 以上的两次定位差不到 STILL_M 米，算停稳了：定位自己一跳就半米多，刹车半秒以内就停得住
LAST_ON_S = 120.        # 这么久以内认出过人在哪张图上，就当还在那张图上：换图要传送，路上一定又会认出来
UNSURE_Z = "自己有多高说不准，没有停在半空"
UNSURE_M = 4.           # 推算的高度误差比这大，就一直按到碰着地
LIMITS = Limits(beat=.05, watch=45.)        # 打的时候两段之间几乎不停：停着的那一会儿既不出手也不躲。走到站位、转一圈、认名字，要半分钟
MANY = 3000             # 图存到这么多张（约一百兆），以后十张只留一张


def beside_the_point(act):
    """记东西、存图、写卡片这类旁枝：做不成只写进日志，接着做正事，返回 None。同一种毛病只写一次完整的，一秒几十眼，不能把日志冲掉。
    任务停了、号被退出来这些（ENOUGH）不是旁枝，照样往外抛。"""
    told = set()

    @wraps(act)
    def tried(*args, **kwargs):
        try:
            return act(*args, **kwargs)
        except ENOUGH:
            raise
        except Exception as error:
            if (key := (id(args[0]) if args else 0, repr(error))) not in told:
                told.add(key)
                logger.warning("打群落的 %s 没做成，不耽误，接着往下做", act.__name__, exc_info=True)
    return tried


# ---- 单子 ----

@dataclass(frozen=True)
class Order:
    """这一趟打什么、在哪打、打多久、出了特殊奇波怎么办。界面、AI 通道、调试都写成同一个文件。"""
    region: str
    lines: tuple                    # 一系一系的 hunt_plan.Line：用户选的名字、要打的编号
    sites: tuple = ()               # 只去这几群，写「群落12」；空的由软件挑最划算的
    most: int = hunt_plan.MOST      # 最多几处轮着去。不写就放到顶，去几处由「一圈十分钟以内」那条管（hunt_plan.LAP_S）
    low: int | None = None          # 刷的时候用第几档，写了就照它，不往上调（没解锁的用能选的最高档，流程管）；None 是能选的最低档，为了进化形态、为了划算可以高一档
    high: int | None = None         # 出了特殊奇波以后调到第几档；None 是能选的最高档
    hours: float = 2.
    special: str = "remind"         # remind 只提醒；capture 自己抓，要有 ticket
    after: str = "continue"         # 处理完一只以后：stop 停，continue 接着刷
    anyway: bool = False            # 今天没扫过图、还有没抓的，也照样开始，不再问
    ticket: str = ""                # 自己抓要的凭证：本人在界面上看过用卡的清单、点了同意才有，只能用一次（capture_plan.agree）
    raise_first: bool = True        # 出了特殊奇波先调高再抓；假的就在打的那一档抓（docs/spec/capture.md）
    tiers: bool = True              # 要不要调大世界等级。新号地图左上角还没有那个按钮的写假：不读也不调
    who: int = AUTO                 # 几号位上场打，1 到 3；AUTO 从队里挑练度最高的；HERE 是到了那里谁在场就谁打
    past: bool | None = None        # 这张图的主线（hunt_plan.LOCKED）做完了没有：做完了，只在那以后才有奇波的地方也去。None 是没说，照选的是哪几种自己看
    dress: bool = False             # 开跑前换编队：带上星云伊欧，主控换成练度高的远程角色；跑完换回去（outfit.py）。单子没写的不换，另外点过头（DRESSING）才换

    squads: bool = False            # 换编队以前，先从他编好的几队里挑最合适的一队；打完换回原来那队。跟着 dress 走，也要另外点过头（PICKING）
    waits: bool = False             # 挂机单子上选了「停下来等我」：碰到特殊奇波一直等他，不照「十分钟没人答」往下走（hunt_loop.Rules.waits）

    @property
    def kinds(self):
        """要打的全部编号。"""
        return tuple(code for line in self.lines for code in line.codes)

    def text(self):
        names, then = "、".join(line.full for line in self.lines), "自己抓" if self.special == "capture" else "叫你来"
        names += "，谁在场谁打" if self.who == HERE else f"，{self.who} 号位上场" if self.who else ""
        if not self.tiers:
            return (f"打{names}，在{REGIONS[self.region]}{'的' + '、'.join(self.sites) if self.sites else ''}，不动大世界等级，出了特殊奇波{then}，"
                    f"最多 {self.hours:g} 小时，处理完一只以后{'停下' if self.after == 'stop' else '接着打'}")
        low, high = (f"「{TIER_NAMES[n - 1]}」" if n else other for n, other in ((self.low and hunt_plan.step(self.region, self.low), "能选的最低档"), (self.high, "能选的最高档")))
        return (f"打{names}，在{REGIONS[self.region]}{'的' + '、'.join(self.sites) if self.sites else ''}，打的时候世界等级用{low}，出了特殊奇波{f'先调到{high}再' if self.raise_first else '不调高，'}{then}，"
                f"最多 {self.hours:g} 小时，处理完一只以后{'停下' if self.after == 'stop' else '接着打'}")


def places(kinds, family=False, *, region=None, low=None, sites=(), tiers=True, past=None):
    """填单子的时候当场问：选的这几种，每张图上各有几处能去。kinds、family 和下面几样的写法都和 write_order 一样，sites 只管 region 那张图；low 两张图都管：换一张图，他选的第几级跟着走。
    past：哪几张图的主线（hunt_plan.LOCKED）做完了 {图的代号: 真假}，没写的那张照选的是哪几种自己看；给一个真假的只管 region 那张图。
    region 那张图照一张单子合着看；别的图要另开一单，一系一系单独看。
    返回 {Line: {图的代号: (几处, {去不了的缘故: 几处})}}，一系的用 hunt_plan.told() 说成一句话。没有资料的图不在里面。
    只照资料数：落点平不平、在不在首领领地里，要开跑看了地形才知道，真去的可能少几处。"""
    return _places(hunt_plan.pick(kinds, family), _code_of(region), low, sites, tiers, past if isinstance(past, dict) else {_code_of(region): past})


def _places(lines, region, low, sites, tiers, past={}):
    rates, top, out = hunt_plan.load_rates(), cap(), {line: {} for line in lines}
    for name in REGIONS if rates else ():
        if book := hunt_plan.load(name):
            own = dict(tier=_lowest(low, tiers, name), sites=sites if name == region else ())
            for some in [lines] if name == region else [(line,) for line in lines]:
                for line, found in hunt_plan.places(some, _merged(book.spots, some), rates, max_level=top, gates=book.gates, climb=tiers and low is None, past=past.get(name), **own).items():
                    out[line][name] = found
    return out


def _lowest(low, tiers, region):
    """刷的时候最低到第几档。不动档位的号就在最低那一档，单子上写了别的也不算。写了第几档的，就在那一档，不为谁往高调。"""
    return hunt_plan.step(region, low) if low and tiers else 1


def _merged(spots, lines):
    """单子上有的那些，近的并成一处。旁边别的种类先拿掉再并：并进来的话，好好的一处会跟着它变成去不了。"""
    return hunt_plan.merge([s for s in spots if any(line.at(s) for line in lines)])


def _code_of(region):
    return {name: code for code, name in REGIONS.items()}.get(region, region)


def write_order(kinds, region, *, family=False, sites=(), **more):
    """写下单子，返回 Order。kinds 一种一种地列：[("苗鸡", True), ("嘟噜", False)]，名字或编号，后面是要不要连同进化形态；只写名字的照 family。
    region 写图名或代号。哪里不对、这几种在这张图上一处都没有、处数少得放不下，都抛 ValueError 说清楚，不写。"""
    order = _checked(dict(region=(region := _code_of(region)), lines=hunt_plan.pick(kinds, family), sites=tuple(sites), **more))
    found = {line: maps for line, maps in _places(order.lines, region, order.low, order.sites, order.tiers, {region: order.past}).items() if region in maps}       # 没有资料的先不拦，开跑的时候会说
    if found and not (going := [line for line, maps in found.items() if maps[region][0]]):
        raise ValueError(hunt_plan.nowhere(found))
    if found:
        hunt_plan.check_room(going, order.most)
    work.keep(ORDER, {"made": MADE, **asdict(order)})
    return order


MADE = 2            # 单子的写法。以前的没有这一项，里面写着「不先调高」，可那时候界面上没得选，不是他的意思


def read_order():
    """这一趟的单子。没有、写坏了都抛 ValueError，写明缘故。"""
    try:
        row = json.loads(ORDER.read_text(encoding="utf-8"))
        if row.pop("made", 1) < MADE:
            row.pop("raise_first", None)
        lines = hunt_plan.group(row.pop("kinds")) if "kinds" in row else tuple(       # 以前的单子只有一串编号
            hunt_plan.Line(one["name"], tuple(one["codes"]), one["family"]) for one in row["lines"])
        return _checked({**row, "lines": lines, "sites": tuple(row["sites"])})
    except FileNotFoundError:
        raise ValueError("还没有单子：先选好打哪种奇波、在哪张图、打多久。") from None
    except (OSError, TypeError, AttributeError, LookupError, json.JSONDecodeError):
        logger.warning("打群落的单子读不出来", exc_info=True)
        raise ValueError("单子读不出来，请重新选一遍。") from None


def read_again():
    """照上回那一张再打一次。上回自己抓的（挂机单子上点过头的），凭证早用掉了，又没有重新看过清单：这回只提醒，别的照旧，改好了写回去。
    挂机单子上写着一直等他的（waits）也去掉：这回是他自己点的，照平常那样十分钟没人答就往下走。"""
    order = read_order()
    if order.waits is True:
        order = replace(order, waits=False)
        work.keep(ORDER, {"made": MADE, **asdict(order)})
    if order.special != "capture":
        return order
    try:
        capture_plan.peek(order.ticket)
    except capture_plan.Refused:
        order = replace(order, special="remind", ticket="")
        work.keep(ORDER, {"made": MADE, **asdict(order)})
    return order


def _as_reminder(task, order, refusal):
    """自己抓的凭证不能用了。是挂机单子给的（他中途点了「先别抓了」、到时候了），改成只提醒，照样打：他要的是别用卡，不是别打。当面看清单点头的那一种返回 None。"""
    if not capture_plan.on_list(order.ticket):
        return None
    task.log_info(f"打群落：碰到特殊奇波只记位置，不去抓。{refusal}")
    return replace(order, special="remind", ticket="")


def _checked(row):
    """不对就抛 ValueError，写着哪里不对。先看写的是不是那种东西，再看数对不对。"""
    if strange := row.keys() - Order.__dataclass_fields__.keys():
        raise ValueError(f"单子上不认识「{'、'.join(sorted(map(str, strange)))}」这一项")
    order = Order(**row)
    level, number, words = (lambda v: v is None or type(v) is int), (lambda v: type(v) in (int, float)), (lambda v: all(isinstance(x, str) for x in v))
    for name, fits, why in (("low", level, "世界等级要写第几档"), ("high", level, "世界等级要写第几档"), ("hours", number, "最多打多久，要写几小时"),
                            ("most", lambda v: type(v) is int, "轮着去几处，要写个数"),
                            ("lines", lambda v: all(words((one.name, *one.codes)) and one.codes for one in v), "打哪几种，要写奇波的名字"),
                            ("sites", words, "只去哪几群，要写成「群落12」这样"), ("ticket", lambda v: isinstance(v, str), "用卡的凭证要写成字"),
                            ("raise_first", lambda v: type(v) is bool, "先不先调高，要写要或者不要"),
                            ("past", lambda v: v is None or type(v) is bool, "主线做没做完，要写做完了或者没做完"),
                            ("waits", lambda v: type(v) is bool, "碰到特殊奇波等不等他来，要写等或者不等"),
                            ("dress", lambda v: type(v) is bool, "开跑前换不换编队，要写要或者不要"),
                            ("squads", lambda v: type(v) is bool, "要不要先从编好的几队里挑一队，要写要或者不要"),
                            ("who", lambda v: type(v) is int and HERE <= v <= 3, "谁上场打，只能写 1、2、3 号位，0 自动挑练度最高的，-1 谁在场谁打")):
        if not fits(getattr(order, name)):
            raise ValueError(why)
    for bad, why in ((not order.lines, "还没选打哪种奇波"), (order.region not in REGIONS, f"「{order.region}」去不了，只能是{'、'.join(REGIONS.values())}"),
                     *((n is not None and n not in range(1, len(TIER_NAMES) + 1), f"没有第 {n} 档") for n in (order.low, order.high)),
                     (order.low and order.high and order.high < order.low, "抓的时候的世界等级不能比打的时候还低"),
                     (not 0 < order.hours <= 24, "最多打多久，要在 24 小时以内"), (order.most not in range(1, 25), "轮着去几处，要在 1 到 24 之间"),
                     (order.special not in ("remind", "capture"), "出了特殊奇波，要么提醒你，要么软件自己抓"),
                     (order.special == "capture" and not order.ticket, "要软件自己抓，得先看过用卡的清单、点了同意"),
                     (order.after not in ("stop", "continue"), "处理完一只以后要么停下，要么接着打"),
                     *((not re.fullmatch(r"群落\d+", site), f"「{site}」不是群落编号，要写成「群落12」这样") for site in order.sites)):
        if bad:
            raise ValueError(why)
    return order


def begin(task):
    """开跑之前查两样：点过头、有单子。后台桌面、自己的桌面都能打。返回单子；缺一样就说清楚，返回 None，任务什么都不做。"""
    why, order = "", None
    if not consent.given(*HUNTING):
        why = "让软件自己打群落，第一次要你点头，这次没有开始。"
    else:
        try:
            order = read_order()
            if order.dress and (order.who == HERE or not consent.given(*DRESSING)):
                order = replace(order, dress=False)          # 没点过头的、谁在场谁打的，不动他的编队，别的照打
            if order.squads and not (order.dress and consent.given(*PICKING)):
                order = replace(order, squads=False)
            if order.special == "capture":          # 只看不取：开跑之前会问两遍，凭证只能用一次
                try:
                    capture_plan.peek(order.ticket)
                except capture_plan.Refused as refusal:
                    if (order := _as_reminder(task, order, refusal)) is None:
                        raise
        except (ValueError, capture_plan.Refused) as error:
            order, why = None, f"没有开始打群落。{error}"
    if why:
        task.log_info(why, notify=True)
    return order


# ---- 计划 ----

@dataclass(frozen=True)
class Land:
    """这张图上往哪落：地形、哪里不许去、所有奇波的站位。"""
    data: object
    shut: object = None
    crowd: tuple = ()
    others: tuple = ()              # 单子上没有的那些站在哪：(横, 竖, 那一群里有哪几种)
    usual: tuple = ()               # 其中平常都在的（不用做任务、不分昼夜、不是首领）：(横, 竖, 这个站位平均几只)
    ports: tuple = ()               # 真能传过去的点，世界米；空是不知道，照地形资料里的落点
    ground: object = None           # ExactGround，算要爬多高；没有就当平地
    times: object = None            # leg_times.Book：每一程真花了几秒，记在这里；空是不记


def _bosses(task, region, data):
    """首领的领地：(横, 竖, 半径)，世界米。"""
    from src.kibo import boss_territory
    from src.tasks.KiboRouteTask import TERRITORY_FILE
    table = boss_territory.load(TERRITORY_FILE)
    return [(*data.world(*xy), boss_territory.radius(table, region, xy)) for xy in task._boss_points(region)]


def _ports(region, world):
    """真能传过去的点，世界米：传送点，和主人也这么点的那几个首领图标。"""
    from src.kibo import susu, teleport
    return tuple(world(*at) for at in (*teleport.transfers(susu.load(), region), *(port.land for port in teleport.BOSS_PORTS.get(region, ()) if port.name in PORTS)))


def no_landing(task, region, data, spare=0., dens=False):
    """哪里不许落。返回 where(横, 竖)，世界米：为什么不许，能落的是空串。首领领地外面再多留 spare 米。几样都占的，城区排最后才说：只有它是可以商量的。
    dens：飞得进去的洞里也能落，只要离洞里的首领够远。"""
    from src.kibo import no_go
    from src.kibo.boundary import inside
    areas, bosses = {}, _bosses(task, region, data)         # 弗利斯城里多人模式不让骑坐骑：看清是单人模式以后才开，所以照当时的问

    def where(x, z):
        at = data.pixel(x, z)
        if dens and (cave := hunt_plan.den_of(data, x, z)) is not None:
            return "" if cave.off_boss(*at) else "那里离洞里的首领太近，没有去。"
        if (solo := no_go.solo()) not in areas:
            areas[solo] = no_go.zones(region, data.scale, True)
        held = [zone.town for zone in areas[solo] if zone.contains(at)]
        return ("那里在地图边界外面，过不去。" if not inside(region, *at, data.scale) else "那里被空气墙围着，飞不进去。" if no_go.walled_off(region, *at) else
                NO_FLY if not all(held) else
                "那里在首领的地盘里，过去会把首领惹过来，没有去。" if any(dist((x, z), boss[:2]) <= boss[2] + spare for boss in bosses) else TOWN if held else "")
    return where


class Site:
    """一张图上哪几处落得下去：资料、站位、首领领地、禁飞区、挑落点，都和开跑时（plan_for）用同一套，单子那一页说的几处才和开跑时一样。
    挑过的记着。地形不留在手上，要挑新的才去拿（game_data 记着，和跑图共用一份）：占着文件，坏了的数据包就换不了。
    要读盘、要算，只在后台线程里用；挑过的再问不读盘。没有资料、没有地形抛 LookupError。"""

    def __init__(self, region):
        from src.kibo import game_data, snap
        from src.tasks.KiboRouteTask import KiboRouteTask
        book, data = hunt_plan.load(region), game_data.load(region)
        if book is None or data is None:
            raise LookupError(f"没有{REGIONS[region]}的{'奇波资料' if book is None else '地形'}")
        asked, light = SimpleNamespace(), replace(data, ground=None, surface=None, flags=None, solids=None)        # light：只拿来换算坐标
        asked._boss_points = partial(KiboRouteTask._boss_points, asked)
        self.region, self.spots, self.made = region, hunt_plan.with_stands(book.spots, snap.table_for(region), data), {}
        self.bosses, self.shut = _bosses(asked, region, light), no_landing(asked, region, light, dens=True)
        self.crowd = tuple(at for s in self.spots for at in s.stands or ((s.x, s.z, None),))
        self.ports = _ports(region, light.world)

    def fit(self, spots):
        """并好的这几处，各自挑好落点。地形这会儿拿不到的，那几处原样还回来。"""
        from src.kibo import game_data
        key = lambda spot: (spot.key, spot.stands)
        fresh = [spot for spot in spots if key(spot) not in self.made]
        data = game_data.load(self.region) if fresh else None
        for spot in fresh if data is not None else ():
            one, = hunt_plan.with_ground([spot], data, shut=self.shut, others=self.crowd, ports=self.ports, near=hunt_plan.BESIDE_M)
            self.made[key(spot)] = dict(land=one.land, rough=one.rough, cave=one.cave, station=one.station, den=one.den)
            time.sleep(.001)                        # 一整张图要挑几百处，让界面线程有空画
        return [replace(spot, **self.made.get(key(spot), {})) for spot in spots]


def site_of(region, mark=()):
    """这张图看过地形的 Site，一次打开软件只造一回。mark 是资料的样子，换了就重造；首领领地学到新的也重造。"""
    from src.tasks.KiboRouteTask import TERRITORY_FILE
    try:
        learned = TERRITORY_FILE.stat().st_mtime_ns
    except OSError:
        learned = 0
    return _site(region, mark, learned)


@lru_cache(maxsize=4)
def _site(region, mark, learned):
    return Site(region)


def plan_for(task, order, nav, state):
    """单子 → (计划, 这张图上往哪落)。缺资料、一处都不能去时抛 ValueError。"""
    from src.kibo import snap
    region = order.region
    source, book, rates = getattr(nav, "exact_source", None), hunt_plan.load(region), hunt_plan.load_rates()
    ground = source(region) if source else None         # 没开贴地飞行的时候连问法都没有
    if ground is None:
        raise ValueError(f"没有{REGIONS[region]}的地形资料，或者没打开贴地飞行，不敢落到它们旁边。")
    if book is None:
        raise ValueError(f"本机没有{REGIONS[region]}的奇波资料，不知道去哪打。")
    if rates is None:
        raise ValueError("本机没有特殊奇波的概率资料，算不出打哪里划算。")
    data = ground.data
    bosses, shut = _bosses(task, region, data), no_landing(task, region, data, dens=True)
    level = team_level() if order.low is None else None        # 用户自己选了档位的，不为多出几只往高调
    whole = hunt_plan.with_stands(book.spots, snap.table_for(region), data)
    where = [(at, _codes(s) - set(order.kinds)) for s in whole for at in s.stands or ((s.x, s.z, None),)]
    crowd, others = tuple(at for at, _ in where), tuple((*at[:2], codes) for at, codes in where if codes)
    past = hunt_plan.past(whole, order.lines, order.sites) if order.past is None else order.past         # 做完了主线的，那些地方别的奇波平时也站着
    usual = tuple((*at[:2], s.count / max(1, len(s.stands))) for s in whole if s.kind == "群落" and (past or not s.quest) and not s.appear and _codes(s) - set(order.kinds)
                  for at in s.stands or ((s.x, s.z, None),))
    mine = _merged(whole, order.lines)
    skip = [s for s in mine if order.sites and s.site not in order.sites or hunt_plan.never(s, past)]           # 不去的不用算落点，留着是为了说清楚为什么
    ports = _ports(region, data.world)
    spots = hunt_plan.with_ground([s for s in mine if s not in skip], data, shut=shut, others=crowd, ports=ports, ground=ground, strangers=others, near=hunt_plan.BESIDE_M) + skip
    times = leg_times.Book(region)
    real = times.known()
    spots = [replace(s, timed=tuple((a, seconds) for (a, b), seconds in real.items() if b == s.key)) for s in spots] if real else spots
    here = state()
    want = hunt_plan.Want(order.kinds, tier=_lowest(order.low, order.tiers, region), max_level=cap(), lines=order.lines, sites=order.sites, past=past)
    start = data.world(here.x, here.y) if here.located and here.region == region else None
    plan = hunt_plan.build(spots, want, rates, region=region, start=start, keep_out=bosses, avoid=shut, most=order.most, gates=book.gates, climb=order.tiers and order.low is None,
                           easy=level, swept=_swept_today(), pure=not order.sites, elsewhere=_places(order.lines, region, order.low, order.sites, order.tiers, {region: past}))
    return replace(plan.whole(), others=others), Land(data, shut, crowd, others, usual, ports, ground, times)


def _codes(spot):
    return {code for code, _ in spot.members}


def _others(order, plan):
    """这几处混着的、单子上没有的奇波叫什么。"""
    return sorted({SPECIES[code][0] for s in plan.spots for code in _codes(s) - set(order.kinds) if code in SPECIES})


def _behind(plan):
    """有几处是做完主线才有奇波的。软件看不出他做没做完，先说在前头：没做完的到了那里是空的。没有这种的是空串。"""
    n = sum(spot.quest for spot in plan.spots)
    return f"其中 {n} 处要做完主线「{hunt_plan.LOCKED[plan.region]}」才有奇波，没做完的话那里是空的。" if n else ""


def _late_forms(order, plan):
    """有的进化形态要到高一点的档才出现。为它们调高了的，说清楚整张单子为什么不在最低那一档刷；没调高的，说清楚这次碰不上谁。"""
    book, gone, out = hunt_plan.load(order.region), {code for line, _ in plan.absent for code in line.codes}, []

    def helps(code):                                    # 调上去就去得了它那里；只在夜里出现的、太强的，调上去也没用
        line = hunt_plan.Line("", (code,))
        return order.tiers and _places((line,), order.region, None, order.sites, True, {order.region: order.past})[line].get(order.region, (0,))[0] > 0
    for first in sorted(set(book.gates.values())) if book else ():
        name, names = TIER_NAMES[first - 1], lambda codes: "、".join(SPECIES[code][0] for code in codes if book.gates.get(code) == first and code not in gone and code in SPECIES)
        if first == plan.min_tier > (order.low or 1):
            out.append(f"{names(plan.want.codes)}要到「{name}」才出现，所以这一单打的时候世界等级不会比这一档低。")
        if late := names(plan.want.late):
            able = names(filter(helps, plan.want.late))
            out.append(f"{late}要到「{name}」才出现，这次打的时候世界等级比它低，碰不上。" + f"想碰上{able}，就把打的时候的世界等级选成「{name}」。" * bool(able))
    return out


def _swept_today():
    """今天凌晨 4 点以后，两张图是不是都从头到尾扫过了。和首页「今天跑完过的图」同一个算法。"""
    from src.kibo.run_index import RunIndex, day_of
    today = day_of(datetime.now(BEIJING))
    return set(REGIONS) <= {region for run in RunIndex().recent(50) if run.whole and (run.day, run.ended, run.first) == (today, "done", 1)
                            for region in run.regions}


def team_level():
    """队伍大约几级：名单里没写谁在队里，拿等级最高的三个估。不够三个就不知道，不拿它和敌人比。"""
    from src.kibo.battle import data as battle, roster
    levels = sorted((one.level for one in roster.load(battle.load()).characters if one.level), reverse=True)
    return levels[2] if len(levels) > 2 else None


def strongest(members, owned, facts):
    """队里三个人谁上：(几号位, 是谁、为什么)。比不出来是 (0, 缘故)。members 是一到三号位 [(编号, 名字, 几级)]，owned 是名单 {编号: OwnedCharacter}。
    比的是等级给的攻击，乘上普攻等级、装备强化各多打多少（和配队同一套数）；有人没填的那一样，三个人都不比。练度差不多的，够得着远处的优先。"""
    if lost := [name for id, name, _ in members if id not in owned]:
        return 0, f"上回看角色的时候还没有{'、'.join(lost)}"
    rows, levels = [owned[id] for id, *_ in members], [level or owned[id].level for id, _, level in members]
    if None in levels:
        return 0, "没看清她们各是几级"
    marks, told = [facts.attack(level) for level in levels], [[f"{level} 级"] for level in levels]
    for step, first, got, words in ((WEIGHTS["技能每级"], 1, [one.skills.get("普攻") for one in rows], "普攻 {} 级"), (WEIGHTS["装备每级"], 0, [one.gear for one in rows], "装备 +{}")):
        if None not in got:
            marks = [mark * (1 + step * (n - first)) for mark, n in zip(marks, got)]
            told = [[*some, words.format(n)] for some, n in zip(told, got)]
    top = max(range(len(marks)), key=lambda i: marks[i])
    best = max(range(len(marks)), key=lambda i: (members[i][0] in FAR_HEROES and marks[i] >= CLOSE * marks[top], marks[i], -i))
    why = "队里她练度最高" if marks[best] == marks[top] else f"练度和{members[top][1]}差不多，又够得着远处"
    return best + 1, f"{best + 1} 号位的{members[best][1]}（{'、'.join(told[best])}），{why}"


def cap():
    """最高打多少级的。不知道队伍几级，就不按等级挑。"""
    level = team_level()
    return None if level is None else level + play.TOO_HIGH - 1


def loop_for(task, order, plan, port):
    """接好的流程。上次没跑完的进度、没调回去的档位都接着算。"""
    abroad = bool(server_trial.foreign(task))           # 外服看不了角色，多半不知道队伍几级；不动世界等级的，上回欠着的也不替他去翻地图
    rules = Rules(risk_ok=task.config.get(RISK) is True, explained=True, swept=_swept_today(), on_special=order.special, after=order.after,
                  tiers=order.tiers, low=order.low, high=order.high, hours=order.hours, raise_first=order.raise_first, wary=abroad and getattr(port, "level", None) is None, hands_off=abroad, waits=order.waits)
    port.loop = HuntLoop(plan, port, rules, saved=Store(STATE).load(), limits=LIMITS)
    return port.loop


# ---- 任务线程上那一圈 ----

def run(task, order, nav, state, fly, *, restore_only=False):
    """照单子打，到时间、用户叫停、做不下去了才回来。返回半路停下的缘故，好好结束的是空串。界面、调试从 task.hunt 拿流程：
    question 在等用户答什么、reply() 答、stop() 收好尾再停、pause()、resume()、status() 进度。"""
    task._transfer_failures = 0                         # 上一趟传送失败的次数别算到这一趟头上
    if server_trial.foreign(task):                      # 外服只打普通的：编队、用卡那几页的字没核过，出了特殊奇波停下叫他来
        if order.special == "capture":
            task.log_info("外服还不会替你抓特殊奇波，出了会停下来叫你。", notify=True)
        order = replace(order, special="remind", dress=False, squads=False)
    for _ in range(8):
        if (here := state()).located and here.mounted is not None:
            break
        task.sleep(.4)                              # 刚开始那几拍还认不出位置，也看不出骑没骑
    try:
        plan, land = plan_for(task, order, nav, state)
        try:
            purse = capture_plan.Purse(order.ticket, lambda: capture_plan.rules(task.config)) if order.special == "capture" else None
        except capture_plan.Refused as refusal:
            if (fewer := _as_reminder(task, order, refusal)) is None:
                raise
            order, purse = fewer, None
    except (ValueError, capture_plan.Refused) as error:
        task.log_info(str(error), notify=True)
        return str(error)
    record, shown = Record(task._recorder.folder), -math.inf
    going = plan.without(plan.later)
    record.say(f"单子：{order.text()}。{len(going.spots)} 处：" + "；".join(f"{s.site}「{s.name}」{s.count:g} 只" for s in going.spots) + f"。{going.lap_text()}")
    if plan.absent:
        elsewhere = any(n for _, found in plan.absent for n, _ in found.values())
        record.say(why := f"这次不打{hunt_plan.said(dict(plan.absent))}。" + "一趟只打一张图，别的图上有的要另开一单。" * elsewhere)
        task.log_info(f"打群落：{why}", notify=True)
    task.log_info(f"打群落：{going.lap_text()}")
    for why in filter(None, (_behind(going), *_late_forms(order, plan))):
        record.say(why)
        task.log_info(f"打群落：{why}")
    if others := _others(order, going):
        record.say(why := f"这几处还混着{'、'.join(others)}，挡在跟前的才顺手打。见到特殊的，不管是哪一种都停手。")
        task.log_info(f"打群落：{why}")
    port = HuntPort(task, nav, state, fly, plan, land, order=order, record=record, told=_told(), sights=_sights(), level=team_level(), purse=purse, arms=Arms(REACH) if RANGED else None, far=_far())
    from src.kibo import farm_tally
    port.farm_run = task._recorder.folder and Path(task._recorder.folder).name
    tool = farm_tally.tool_order(order, getattr(task, "farm_order", None))
    task.farm_order = None
    port.farm_test = tool or any(getattr(task._recorder, key, False) is True for key in ("test", "anyway", "simulated"))
    record.row(farm_live=True, anyway=tool, test=port.farm_test)
    from src.kibo.map_service import MapService
    with MapService.icons_only():
        task.hunt = loop = loop_for(task, order, plan, port)
        loop.restore_only = restore_only
        try:
            if not (here.located and here.region == order.region) and (why := port.cross()):
                record.say(why := f"没能去到{REGIONS[order.region]}：{why}")
                task.log_info(why, notify=True)
                return why
            rounds, aimed, kills = loop.run["rounds"], None, None
            while True:
                if kills is None and server_trial.foreign(task):
                    kills = loop.meter.kills            # 外服先试的那一圈从几只数起：上回没打完接着来的，以前的不算
                if (wait := loop.step()) is None:
                    break
                task._stall.beat()
                if said := vars(task).get("_foreign_names"):          # 奇波的名字是日文的：一下都没打，走平常的收尾，世界等级先调回去
                    loop.call_off(said)
                if aimed != (aimed := port.aimed()):
                    record.row(level=aimed)
                leaving = server_trial.ending(task, servers.HUNT)          # 外服：他收回了点头，下面照样停，只把世界等级调回去
                if why := server_trial.why(task, servers.HUNT):       # 开头没认出来、半路才认出是外服：读等级、开打都过不去，别再飞了
                    raise BackfillEnd(why)
                server_trial.keep_text(task, servers.HUNT)
                if loop.run["rounds"] > rounds:
                    rounds = loop.run["rounds"]
                    port.lap_done(rounds)
                    if server_trial.using(task, server_trial.real(task), servers.HUNT):
                        if kills is not None and loop.meter.kills > kills:
                            server_trial.whole(task, servers.HUNT)          # 一只都没打着的不算试过一圈
                        loop.call_off("先试的 1 圈打完了")          # 走平常的收尾，世界等级先调回去。这时候还不能叫 rest：一叫，后面的键就都不许按了
                if leaving or not consent.given(*HUNTING):
                    if loop.question is not None and loop.question.key == "keep":       # 收尾时问的「调不调回去」：收回了同意，就不再等他答，也不再替他动
                        loop.let_go(TAKEN_BACK)
                    elif not loop.held:
                        loop.stop(TAKEN_BACK)
                if loop.phase == "paused" and not _paused(task) and not vars(task).get("_foreign_names"):
                    task.pause()                        # 流程自己停下等人的，任务也跟着暂停：界面上的「继续」就能接着来
                if _paused(task):
                    _wait(task, loop)
                task.sleep(wait)
                if time.monotonic() - shown >= 5.:
                    shown = time.monotonic()
                    port.progress()
            if server_trial.using(task, server_trial.real(task), servers.HUNT) and (said := server_trial.rest(task, servers.HUNT)):          # 外服先试的：都收好了，请他去说做对了没有
                record.say(said)
                task.log_info(said, notify=True)
        except ENOUGH as error:
            port.enough(error)
            loop.step()
        except Exception as error:                      # 流程自己的错它自己接得住，这是外面这一圈断的。扔给框架的话，玩家看到的是一句英文，不知道还有一只特殊奇波在等他（2026-12-24）
            loop.crash(error)
            return f"{BROKEN}，停下了"
        finally:
            try:
                port.close()
            except Exception:                           # 助手断了，键松没松说不准，助手自己隔一会儿没消息也会松。后面的还得收拾完
                logger.exception("打群落收场的时候，快手没收好")
            record.close()
            task.hunt = None
            task._run_summary.maps.clear()              # 路上看到的已经记进记录簿了；留着的话，收尾会当成跑图没跑完来说
    if port.fatal is not None and not isinstance(port.fatal, BackfillEnd):
        raise port.fatal
    return str(port.fatal or "")


def _paused(task):
    """用户按了暂停。首页停的是任务，旧界面运行栏停的是整个软件。
    自己的桌面上窗口最小化、有一截出了屏幕，框架也会停掉整个软件（_frame_paused 记着是它停的）：那是切走，不是他按的。"""
    ours = vars(task).get("_child") is None and vars(task).get("_frame_paused") is not None
    return task.executor.blocked_by_pause() and not ours or task.paused


def _away(task) -> bool:
    """用自己的桌面、已经接管过，这会儿游戏不在最前面，或者窗口有一截出了屏幕、软件被框架停着。"""
    return vars(task).get("_child") is None and vars(task).get("_took_over") is True and (
        not task._game_front() or vars(task).get("_frame_paused") is not None and task.executor.paused is True)


def _wait(task, loop):
    """暂停着：松手等人。界面上点了「继续」就接着来，从 task.hunt 继续、叫停的也听。"""
    loop.pause()
    if loop.phase == "clean":                       # 收尾要开大地图，等继续了再做。快手记着是暂停停的，不收起来就再也不动了
        loop.port.release()
        loop._drop()                                # 交代了还没做的那件一起放下，继续以后重新交代，不当成做过、没做成
    else:
        loop.step()
    while _paused(task) and loop.waiting and not loop.mind():          # 停着也看一眼角色：软件自己停下来的又挨打了，放开暂停去还手、走开，办完了流程又停下来
        task._stall.beat()
        task.sleep(.3)
    if _paused(task):
        task.unpause()
    loop.resume()                                   # 先放开：接下来要看人在哪，他还在别的窗口里的，从这里起照常最多等 3 分钟
    loop.port.afresh()


def _told():
    """返回一个问法：定位线程这会儿是不是在提醒附近有特殊奇波。打的时候每一帧都要问，所以只看一个数，不等它的锁（它存盘的时候会拿着）。"""
    from src.kibo.map_service import MapService
    service = MapService.instance()
    return service.beside


def _sights():
    """返回一个问法：定位线程这几拍在小地图上看到的特殊奇波，一拍一行：(多久以前, 看准了位置的几只, 只看到方向的几只)。格式见 MapService.kibo_sights。"""
    from src.kibo.map_service import MapService
    service = MapService.instance()
    return lambda: [(service.clock() - at, sure, edges) for at, sure, edges in tuple(service.kibo_sights)]


def _far():
    """定位线程那一份「哪几只离得很远」（far_sight.FarSight）。"""
    from src.kibo.map_service import MapService
    return MapService.instance().far


class Record(play.Diary):
    """这一趟的记录，放在跑图记录的文件夹里：hunt.md 给人看，hunt.jsonl 找毛病用，图和跑图的图放在一起，跟着它们一起清。"""
    stem = "hunt"

    def __init__(self, folder, clock=time.perf_counter):
        self.clock, self.began, self.last, self.shot_at, self.pictures = clock, clock(), None, -math.inf, 0
        self._begin(Path(folder), f"{self.stem}.jsonl", f"frames/{self.stem}_")

    def t(self):
        return round(self.clock() - self.began, 2)

    @beside_the_point
    def row(self, **fields):
        super().row(**{"t": self.t(), **fields})

    @beside_the_point
    def picture(self, frame, t):
        self.pictures += 1
        if self.pictures <= MANY or self.pictures % 10 == 0:
            super().picture(frame, t)

    @beside_the_point
    def say(self, text):
        self.row(say=text)
        self._put(partial(self._tell, f"{datetime.now(BEIJING):%H:%M:%S} {text}\n"))

    def _tell(self, line):
        with (self.folder / f"{self.stem}.md").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line)

    @beside_the_point
    def look(self, phase, look, frame):
        """每一眼看到什么，变了才写；图也是，最多两秒一张，一直没变的十秒一张。"""
        t = self.t()
        row = dict(phase=phase, scene=look.scene, special=[look.minimap, look.guide, look.head], edge=look.edge, fighting=look.fighting,
                   targets=look.targets, hp=None if look.hp is None else round(look.hp, 1), why=look.why)
        if look.hit:                                         # 凭什么说挨打了。没有的不写，免得每行都多一截
            row["hit"] = look.hit
        if changed := row != self.last:
            self.last = row
            self.row(t=t, look=row, place=look.place)
        if frame is not None and t - self.shot_at >= (2. if changed else 10.):
            self.shot_at = t
            self.picture(frame, t)


class _Page:
    """一场打斗写进这一趟的记录：时刻换成这一趟的，带上是第几场。"""

    def __init__(self, record, began, number):
        self.record, self.began, self.number, self.folder = record, began, number, record.folder

    def row(self, t=0., **fields):
        self.record.row(t=round(self.began + t, 3), fight=self.number, **fields)

    def picture(self, frame, t):
        self.record.shot_at = self.began + t        # 打的时候一秒一张都从这里来，外面那一眼不用再存
        self.record.picture(frame, self.began + t)

    def clip(self, *what):
        self.record.clip(*what)


# ---- 眼睛 ----

class Senses:
    """从画面上认东西的几样。测试里换成假的。"""
    watch, reader = play.Lookout, BattleHud

    def mounted(self, frame):
        """骑着、没骑；不像在大世界里是 None。"""
        import src.kibo.map_service  # noqa: F401  它会把 bsm 的位置加进搜索路径
        from bsm.mount import detect_mount_state
        state = detect_mount_state(frame)
        return None if state is None else bool(state.mounted)

    def scene(self, hands, frame):
        """认整屏的字，看是哪一屏。正在换的画面多看几眼。"""
        for _ in range(4):
            with hands.lent():
                name = recognise(look_at(hands.task, frame, hands.task._boxes(frame, fresh=True))).scene
            if name not in ("unknown", "loading"):
                break
            hands.sleep(.5)
            newer = hands.picture()
            frame = frame if newer is None else newer           # 静止的画面没有新的
        return SCREENS.get(name, "other")


class RouteHands(_Hands):
    """作业的手，用在跑图任务上：调档、关窗口。跑图时 AI 通道在后台桌面里是只读的，每一下借它的出口用一次，用完原样还回去。"""
    # job 平常空着：外服只有反复打奇波自己的端口才写上，路上去抓、清掉缠上来的、捡宝箱借的这双手，在外服一下都不按

    def __init__(self, task, record):
        self.task, self.frame, self.fresh, self.shots = task, None, False, SimpleNamespace(add=lambda note, frame: None)
        self.errand, self.record = SimpleNamespace(name="hunt", title="反复打一种奇波", said="", halt=False), record
        self.own = vars(task).get("_child") is None                 # 游戏开在用户自己的桌面上
        self.renew()

    def renew(self):
        """从这里重新算起：前面切走过几回，已经等过他、也重新看过了。"""
        self.aways = vars(self.task).get("_aways", 0)

    def strayed(self) -> bool:
        """自己的桌面上，从上次 renew() 到现在他切走过，不管回没回来：手上看到的都不作数。"""
        return self.own and vars(self.task).get("_took_over") is True and (vars(self.task).get("_aways", 0) != self.aways or not self.task._game_front())

    @contextmanager
    def lent(self):
        task, lent = self.task, dict(_ai_child=self.task._child, _child_readonly=False, allow_paid=False, held=set(), cache=None, **({"_job": self.job} if self.job else {}))
        kept = {name: vars(task)[name] for name in lent if name in vars(task)}
        vars(task).update(lent)
        try:
            yield
        finally:
            for name in lent:
                vars(task).pop(name, None)
            vars(task).update(kept)

    def _do(self, op, **args):
        with self.lent():
            try:
                return super()._do(op, **args)
            except work.Halted as halt:                 # 外服看到要花钱的字：手已经松了，整趟到此为止，后面一下都不按，Esc 也不按
                if isinstance(halt.__cause__, ai_control.Paying):
                    raise BackfillEnd(str(halt.__cause__)) from halt
                raise

    def look(self):
        with self.lent():
            return super().look()

    def quick(self, keys=None, **more):
        """他在游戏里把普攻、反制、闪避互相调换过的，照他的按。只信这一趟开跑前核对时读到的：以前存下来的，他可能已经改回去了。"""
        if keys is None and "table" not in more:
            keys = game_settings.fight_keys(vars(self.task).get("_settings_now") or {})
        with self.lent():
            return super().quick(keys, **more)

    def release(self):
        with self.lent():
            super().release()

    def open(self):
        """有个页面关不掉、一直进不了大世界：停下等人，不是整趟结束。任务停了、勾取消了的，任务自己下一拍就会停。
        游戏开在他自己的桌面上的，软件不替他走回去（那条路全靠后台桌面里的助手），说清停在哪一页、请他做什么。"""
        if self.own:
            from src.tasks.KiboRouteTask import KiboRouteTask
            raise work.Halted(KiboRouteTask._parked(self.task, self.frame))
        try:
            self.task._restore_game()
        except LaunchPaused as error:
            raise work.Halted(try_again(error)) from error

    def _mind(self):
        super()._mind()
        if _paused(self.task):
            raise work.Halted("你按了暂停")
        if self.strayed():
            raise work.Away(work.AWAY)


# ---- 端口 ----

class HuntPort:
    """hunt_loop.Port 的每一样，写在 docs/spec/hunt.md 的表里。看不清的一律填「?」或 None，绝不能填成没有。"""
    ring = hunt_plan.BESIDE_M, hunt_plan.LAND_FAR_M              # 落在离它们多近到多远
    plain, sparing = None, True                                  # 用户的设置（每次现问）；要不要给低的那一档留一张卡，见 _card_rules
    heals = True                                                 # 会传送到传送点回血、会自己点「复苏」（hunt_loop.ALONE）
    guards = True                                                # 说得出自己挨没挨打，也会还手（hunt_loop.FIGHT_BACK）
    hot_at, headed, hazy, opened = -math.inf, (-math.inf, None), (-math.inf, None), -math.inf          # hazy：最近一回头上像写着那行字、没看清，当时人在哪。别的 见 __init__。跑图路上去抓的那个端口不走 __init__
    judged = None, False                                         # 没有新画面的时候认过的那一张，是不是全队倒下的那一屏
    blows, fending, anchor, was = None, False, None, ""          # 挨打的凭据；手上这一场是不是在还手；还手的时候只在哪里附近打；上一眼流程在哪一步
    makes_up = True                                              # 这一圈里没打够的几处，转完以前再去一回（hunt_loop.MAKE_UP）

    @property
    def soon(self):
        """来的路上小地图一路看清了没有特殊奇波、眼前的落地时就在：不用再干等两秒才开打（play.Play._eased 同一条规矩）。"""
        fight = self.fight
        return fight is not None and bool(fight.scouted and fight._eased(fight.seen_t))          # 不看 peace：它只在 scout() 里面那一下是真，流程来问的时候早放下了

    scouted = False                                              # 飞过来的一路上小地图都看着，这一群旁边没有特殊奇波（play.SCOUT）
    who, to_fight = 0, False                                     # 几号位上场打；这一程是不是去打一群的：去抓特殊奇波的端口（route_catch）没有这两样，照这里的，骑着不换人
    lied = None                                                  # 小地图箭头被走过的路推翻的时候指着几度。没推翻过、又信得过了是 None
    # 下面几样 __init__ 里另有说明。写在这里，是因为路上去抓、清掉缠上来的那两种端口（RoutePort、ClearPort）不走那个 __init__
    along, along_at, no_pet = False, -math.inf, 0
    nebula, called_at, peeks, bonds = None, -math.inf, 0, ()                # 上场的那位带着的是不是星云伊欧，不知道是 None；打着的时候最近一回看它在不在外面；还能为这个看几回编队页；编队页上三位各带着谁
    up, swapped_at, raised = (0, -math.inf), -math.inf, False
    cleared, parted = (-math.inf, None), (None, -math.inf)
    fallen, whose, patch, stood, quiet_at, quiet_seen, eyed_s, eyed_out, waited, spotted = (), (), None, None, None, -math.inf, 0., False, False, None
    drops = None                                                 # 左边今天还出不出「尤尼」（play.Drops）。只有打群落的一整趟共用一份；空着的每一场自己一份，从来不当成拿满了
    trail = ()                                                   # 一直往前走着的这一小段路，人都在哪：(时刻, 在哪, 镜头转过几度)。转过大弯、横着走过就从头记
    last_on = "", -math.inf                                      # 最近一次认出人在哪张图上、什么时候
    dens = True                                                  # 去不去飞得进去的山洞里
    no_ride = None                                               # 这一趟在哪几处没召出坐骑。空着的（跑图路上去抓的那个端口）召不出来不挪，照跑图的老办法
    sights = None                                                # 定位线程这几拍看到了什么（_sights）。空着的不认「说好先不管的那只」，看到了一律停
    far = None                                                   # 哪几只证明过离得很远（far_sight.FarSight）。空着的不分远近，看到了一律停：跑图路上去抓的、捡东西挨打还手的都是
    blink = -math.inf, None                                      # 最近一次认出人在哪：(什么时候, 在哪)
    far_read, far_noted, far_told = 0, -math.inf, 0              # 远处那几只的记录抄到第几条了；几时记过「离得远，放过」；跟他说过几只
    gaze, side_missed = None, 0                                  # 最近一次量到的镜头：(哪一刻的画面, 朝哪边（度）, 那时候稳不稳)；这一趟往旁边飞了几回、没飞出个远的来

    def __init__(self, task, nav, state, fly, plan, land, *, order, record, told=lambda: False, sights=None, level=None, hands=None, wings=None,
                 senses=None, marks=None, clock=time.perf_counter, purse=None, arms=None, far=None):
        from src.kibo.kibo_marks import KiboMarks
        self.task, self.nav, self.state, self.fly, self.plan, self.land, self.data = task, nav, state, fly, plan, land, land.data
        self.order, self.record, self.level, self.clock, self.purse = order, record, level, clock, self._lend(purse)
        self.heard, self.sights, self.told = told, sights, self._notice
        self.far, self.far_read = far, far.count if far is not None else 0           # 开跑以前证明过的不抄进这一趟
        self.blink, self.left_seen, self.left_said = (-math.inf, None), 0, 0           # 最近一次认出人在哪：(什么时候, 在哪)；认出过是说好先不管的那只的时候一共有几只、说过的时候有几只
        self.hands, self.senses, self.marks = hands or RouteHands(task, record), senses or Senses(), marks or KiboMarks.shared()
        self.hands.job = servers.HUNT
        self.odd_names = 0                              # 还没读懂过一个名字的时候，名牌上读到几回日文（_name_text）
        self.odd_plates = self.dim_plates = 0           # 读懂过以后，又有几只的名字是日文的；接连几只说不准是什么字（_strange_name）
        self.wings, self.arms = wings or self._wings, arms          # 队里谁够得着远处，一趟一份
        if isinstance(getattr(nav, "direction", None), MotionDirection):
            nav.direction.keen = True               # 飞的时候镜头朝哪边也看小地图那块扇形。别的功能还是老样子
        self.loop = self.job = self.fatal = None
        self.drops = play.Drops()               # 左边今天还出不出「尤尼」：拿满了就不出了，打倒几只只照血条数
        self.zero = time.time() - clock()       # 流程要的是能换算成日期的秒数，又不能跟着系统改时间跳
        self.along, self.along_at, self.no_pet = False, -math.inf, 0             # 自己的奇波跟在身边没有、什么时候看的；连着几回召不出来
        self.up, self.swapped_at = (0, -math.inf), -math.inf        # 几号位在场、什么时候知道的（time.monotonic）；最近一回骑着换人是什么时候
        self.raised = False                                         # 镜头抬高了没有：下坐骑以后抬一回，骑上去就放平了
        self.cleared = -math.inf, None                              # 最近一回飞过来、一路看清了没有特殊奇波：什么时候、落在哪
        self.parted = None, -math.inf                               # 上一场收手的时候镜头朝哪边、什么时候
        self.quick = self.fight = None                              # 快手和这一场，只在要打的时候有
        self.quiet_at = None                                        # 从什么时候起一直没看到特殊奇波
        self.no_skim = ""                                           # 上一回为什么没贴着地骑，记一笔
        self.stop_key = None                                        # 上一处走成了的是哪一处：接着去下一处的，记得下从哪来
        self.patch = None                                           # 这一场周围那一片的碰撞网格，打着的时候走路照它绕
        self._know(order.kinds)
        self.number = self.room = 0                                 # 第几场；这一处有几个刷新点，数到打倒几只不会比它多（够数以后又找到的另算）
        self.seen_t = self.ui_at = self.got_at = -math.inf
        self.eyes, self.sentry = self.senses.reader(), self._watch(keep=False)
        self.known = {mark["id"] for mark in self._today() or ()}   # 开刷之前就标过的
        self.hinted = set()                                         # 打的时候弹过提示的是哪几种话，一趟一种只弹一次
        self.said, self.passed = [], []                             # 告诉过流程的特殊奇波都在哪；为它掉过一次头的，飞着的时候不再拦
        self.edge, self.fresh, self.edge_at, self.waiting = 0, None, -math.inf, False
        self.hint = play.NONE                                       # 没在打的时候，上一眼说有没有特殊奇波
        self.asked_by, self.stand, self.excused = None, None, set()             # 见 _told_him、_left_says
        self.knew = math.inf, -math.inf                             # 又看到说过先不管的那只：从几时起一直认得出自己在哪，最近一眼是几时
        self.apart = False                                          # 这一回只能停在特殊奇波几十米外
        self.off_at = self.blow_at = -math.inf                      # 上一次自己下坐骑、挥最后一刀是几时
        self.idle_at = -math.inf                                    # 软件自己最后一次松手是几时：那以前的输入是我们自己的
        self.aim = self.stood = None                                # 还没转过的时候镜头朝哪边；落地时人在哪
        self.who, self.picks = max(0, order.who), 2 * (order.who == AUTO)           # 几号位上场打，0 是谁在场谁打；自动挑的还能看几回编队页，挑好了就不再看
        self.undressed = 2 * (order.dress and order.who != HERE and server_trial.real(task) not in servers.NAMES)       # 编队还没换好的，还能试几回。点了「谁在场谁打」的不换；外服那几页的字没核对过，也不换
        self.unrobed = ""                                           # 收尾时编队没换回去，是为什么
        self.nebula, self.called_at, self.peeks = None, -math.inf, 2 * (order.who > 0)          # 点名几号位上的不用挑人，可也要知道她带着谁
        if server_trial.real(task) in servers.NAMES:        # 外服的编队页也没核过，打不开：别去试。谁在场谁打，点名了几号位的照旧
            self.picks = self.peeks = 0
        self.no_ride, self.blows = [], Blows()
        self.hot_at, self.headed = -math.inf, (-math.inf, None)      # 最近一眼看到自己在挨打、或者有谁顶着血条贴在跟前；最近一回看到头上那行字、当时人在哪（_mark_here）
        self.opened = self.marks.clock()                            # 几时开的工：照头上的字标的，这以后标的才是这一趟碰上的
        self.fallen, self.whose = [], ()                             # 在挨着的那一群跟前打倒的：(什么时候, 那一群的键)；这一场的刷新点依次是哪一群的
        self.aim_at = -math.inf                                     # 上面那个方向是什么时候记的

    def _know(self, kinds=()):
        """认名牌、圆标、高低要的资料。kinds 是单子上的编号，空的就是没有单子，谁都一样。"""
        every = {row[0] for row in SPECIES.values()}
        self.names, facts = Names({SPECIES[code][0] for code in kinds if code in SPECIES}, every), battle_data.load()
        about = {name: facts.custom_stage([(name, 1)]).enemies[0] for name in every} if facts else {}
        self.badges = {name: {ELEMENTS.index(one) for one in row.elements} for name, row in about.items()}         # 每一种血条上是什么圆标
        self.anyone = Names(every, every, anyone=True, first=self.names.wanted, big=[name for name, row in about.items() if row.rank != "小怪"])
        sizes = capture_plan.load()
        self.tall = {code: row[0] for code, row in sizes.bodies.items()} if sizes else {}         # 奇波编号 → 名牌比身子正中高几米

    # ---- 流程要的 ----

    def now(self):
        return self.clock() + self.zero

    def look(self):
        try:
            try:
                return self._look()
            except work.Away:                       # 他切走了：等他回来。这一眼什么都不算看清，流程下一眼重新来
                self._front_again()
                return self._blur()
        except ENOUGH as error:
            self.enough(error)
            return self._blur()
        except work.Halted:                         # 认字的时候被叫停了，任务自己马上会停
            return self._blur()

    def peek(self):
        """停着等用户的时候看一眼：只看，不碰键鼠，那一问也照样挂着。任务、整个软件暂停着的时候自己去取画面会一直卡到继续，停止都听不见，所以只看定位那条线手里的（_spy）。"""
        if _away(self.task):                        # 他正在别的窗口里：要画面就得等他，不看
            return None
        if _paused(self.task):
            return self._spy()
        self._renew()
        try:
            look = self._glance()[0]
            return (self._mark_here(look) or look) if look.found else look
        except ENOUGH as error:
            self.enough(error)
            return self._blur()
        except work.Halted:
            return self._blur()

    def _spy(self):
        """任务停着的时候看一眼血：画面借定位那条线手里最后一张，没有就不看。只说挨没挨打，别的一样都不当看清。"""
        from src.kibo.map_service import latest
        if not self._fends or (frame := latest(1.5)) is None:
            return None
        t = self.clock()
        if self.senses.mounted(frame) is not False:
            return self._blur()
        reading, foes = self._read(frame, t)
        return replace(self._blur(), fighting=reading.in_battle, hp=self._health(reading), **self._feel(t, reading, foes))

    # ---- 挨打就还手 ----

    @property
    def _fends(self):
        return self.blows is not None and getattr(self.loop, "guards", False) is True

    def _feel(self, t, reading, foes, alerts=lambda: ()):
        """这一眼看下来自己挨打没有，填进 Look 的几样。用的都是已经读好的数；跟前真有一条血条的，才多看一眼脚下、头上亮没亮预警。"""
        if not self._fends:
            return {}
        bars = [play.where(foe)[1] for foe in foes or ()]
        hit = self.blows.take(t, reading.active, reading.hp or (), engaged=getattr(self.eyes, "engaged", None), bars=bars, alert=bool(max(bars, default=0.) >= play.NEAR and (reading.alerts or alerts())),
                              at=self._at() if bars else None, falling=t - self.off_at < FELL_S)
        self.hot_at = self.clock() if hit or max(bars, default=0.) >= play.NEAR else self.hot_at
        return dict(hit=hit, wary=self.blows.wary, drain=self.blows.drain(t) / 100.)

    def _felt(self):
        """跑着、召不出坐骑的时候看一眼血：挨打了返回真。"""
        if not self._fends or (frame := self.task._new_frame(.05)) is None:
            return False
        t = self.clock()
        reading, foes = self._read(frame, t)
        return bool(self._feel(t, reading, foes)["hit"])

    def _doze(self, wings, seconds, look):
        """歇这么久。look：这一下顺手看一眼血，看花的工夫算在歇的里头，不多等。挨打了返回真。"""
        began = self.clock()
        hit = look and self._felt()
        if (left := seconds - (self.clock() - began)) > 0.:
            wings.sleep(left)
        return hit

    def _sure_hit(self):
        """飞不起来、人站在地上：是不是正挨着打。眼前看不出在打的，看一眼就算了。"""
        until = self.clock() + SURE_LOOKS_S
        while self._fends and self._afoot() and not (_paused(self.task) or self.loop.held):
            if self._felt():
                return True
            if self.eyes.hud is None or self.clock() > until or not (self.blows.wary or self.eyes.hud.foes or getattr(self.eyes, "engaged", None)):
                return False
            self.wings().sleep(.2)
        return False

    def whereabouts(self):
        return self._at()

    def safe(self):
        """停在这里没有谁追得着：骑着坐骑，或者站在传送点旁边、离单子上那几处都远。认不出自己在哪的不算。"""
        if self.state().mounted is True and not self._afoot() and self.wings().riding() is not False:
            return True
        here = self._at()
        port = here and self._nearest_port(here)
        return bool(port) and dist(here, port) <= SAFE_M and min((dist(here, at[:2]) for spot in self.plan.spots for at in self._stands(spot)), default=math.inf) > CLEAR_OF_M

    def his_turn(self):
        """停着手等他的时候，他是不是正自己操作着。自己的桌面上，我们自己按的键也算进 Windows 的「最近一次输入」：只认松手以后的。"""
        own = vars(self.task).get("_child") is None
        return his_turn(own, min(10., max(0., self.clock() - self.idle_at - .3)) if own else 10.)

    def attended(self, within):
        """最近这么多秒，他是不是在看着：我们的窗口在最前面，又碰过鼠标、键盘、手柄。
        自己的桌面上不看哪个窗口在最前面，软件松手以后这台电脑上碰过就算：他就坐在跟前，宁可多等他，不替他答。"""
        own = vars(self.task).get("_child") is None
        return his_turn(own, min(within, max(0., self.clock() - self.idle_at - .3)) if own else within)

    def rile(self):
        if self.fight is not None:
            self.fight.rile()

    def _guard_up(self):
        """拿起快手，打正咬着人的：只打顶着血条的，没招惹过的不去惹；单子上的、单子外的、精英都打。特殊奇波的几道检查一样不少（play.Play）。拿不起来返回为什么。"""
        if why := self._grab():
            return why
        here = self._here()
        self.number, self.name, self.room, self.whose, self.patch, self.fending = self.number + 1, "挨打还手", MANY, (), None, True
        self.anchor = None if here is None else ((*here, None),)
        if self.aim is None and self.clock() - self.off_at < AIM_S:
            self.aim, self.aim_at = self.state().heading, self.clock()
        self._square_up(minutes=GUARD_M, roused=True, grand=True, clear=None if here is None else self._clear)
        return ""

    @beside_the_point
    def _mark_here(self, look):
        """打起来以后小地图图标、画面标记都不亮，只剩头上那行字，定位线程标不出来：照人站的地方标上，和跑图标点是同一份，之后图标亮了再改准。返回填上了位置的这一眼。
        只认刚看到的那行字（JUST_S）：放哨说过「有」以后一直说有，人跑出去几十米了，不能在那里又标一颗。没看清楚的（faint）不标，也不说在哪。"""
        watch, now = self.fight.lookout if self.fight is not None else self.sentry, self.clock()
        just = self._fends and (words := getattr(watch, "words", None)) and now - words[-1] <= JUST_S and self._at()
        if look.faint and just:
            self.hazy = now, just                   # 真要为它叫他的时候才标（_told_him）
        if not self._fends or look.faint:
            return look
        if just:
            self._mark_head(just)
        if look.place is not None or now - self.headed[0] > LEFT_S:
            return look
        at, told = self.headed[1], [mark for mark in self._today() if not self._heard(mark)]
        near = min(told, key=lambda mark: dist(at, (mark["x"], mark["z"])), default=None)          # 它本来就标过的：说的是那一条，人是让它引过来的
        if near is not None and dist(at, (near["x"], near["z"])) <= SAME_M:
            return replace(look, place=(near["x"], near["z"]), old=near["id"] in self.known)
        return replace(look, place=at, rough=True)

    def _mark_head(self, at):
        """at 是看到那行字的时候人在哪。正处理着的那只就在这一带的，不再标。标记算「照画面推的」：地图上有星、写明可能差几米，近处看准以前不去对刷新点。"""
        from src.kibo.kibo_marks import SCREEN_SEEN
        mine, (when, was) = self.loop.run["special"], self.headed
        known = mine and mine["place"] and (mine.get("rough") or not mine.get("guess")) and dist(at, mine["place"]) <= 2 * BY_ONE_M
        again = was is not None and self.clock() - when <= SEEN_S and dist(at, was) <= SAME_M
        self.headed = self.clock(), was if again else at
        if known or again or not hasattr(self.marks, "observe"):
            return
        self.marks.observe(self.plan.region, *self.data.pixel(*at), True, source=SCREEN_SEEN, radius=HEAD_M)
        self.edge_at = -math.inf
        self.record.row(marked=[round(v, 1) for v in at])

    @beside_the_point
    def _mark_run(self, began, start):
        """跑开的路上看清过那行字：跑是一口气跑完的，照那一刻人大概跑到哪标，不照跑到头的地方。"""
        words, here, now = getattr(self.fight.lookout, "words", None), self._at(), self.clock()
        if not words or self.fight.faint or here is None or start is None:
            return
        share = min(1., max(0., (words[-1] - began) / max(.1, now - began)))
        self._mark_head(tuple(a + (b - a) * share for a, b in zip(start, here)))

    def rested(self) -> float:
        """用自己的桌面：停着等他切回来，一共等了几秒。流程照它把钟往后拨（HuntLoop._rest）。后台桌面没有这回事。"""
        return vars(self.task).get("_refresh_paused", 0.) if vars(self.task).get("_child") is None else 0.

    def _renew(self):
        getattr(self.hands, "renew", lambda: None)()

    def _front_again(self):
        """他切走了，或者切走过又回来：手收起来，等游戏回到最前面，先前看到的都不算数。满 3 分钟没回来的，看门狗整趟停，从这里抛出去。"""
        self._put_down()
        self.task._require_front()
        self.task.sleep(.3)                         # 刚切回来，松开 Alt、画面缓过来都要一会儿
        until = self.clock() + HELD_S
        while vars(self.task).get("_child") is None and his_keys() and self.clock() < until:
            self.task.sleep(.1)
        self._renew()
        self.aim, self.last_on = None, ("", -math.inf)          # 他可能自己传到别的图去了
        self.sentry = self._watch(keep=False)

    def enough(self, error):
        """不能再动手了，连收尾都不做：下一步当场放手，把话说清楚。"""
        self.fatal = self.fatal or error
        why = str(error)
        if self.task.config.get(RISK) is not True:
            why = "你取消了「我已了解键鼠模拟的封号风险」"
        elif self.task._stall.fired:
            why = AWAY_LONG if _away(self.task) else "很久没有进展，软件自己停下了"
        elif not self.task.enabled:                 # 停了以后先冒出来的是哪种异常说不准，看任务还开着没有
            self.loop.stop()                        # 是用户要停的，这一趟就算完了，不留进度
            why = "你点了停止"
        self.loop.let_go(why or "软件停下了")

    def afresh(self):
        """用户可能动过手（暂停过、在等他回答）：骑着的话，高度账和人对不上了，下一程先传送、落地重新定。人在哪张图上也不能照先前的算。"""
        self.off_at, self.last_on = -math.inf, ("", -math.inf)
        if self.state().mounted is not False:
            self.task._backfill_relocate = True

    def _look(self):
        keen = self.loop.phase in ("watch", "fight", "guard") or self.quick is not None and self.loop.phase in ("leave", "clean")
        if self.was in ("fight", "guard") and self.loop.phase != self.was and self.blows is not None:          # 前面挨的都算在那一场里
            self.blows.calm(self.clock())
        self.was = self.loop.phase
        if self.quick is not None and self.fending != (self.loop.phase == "guard") and self.loop.phase in ("watch", "fight", "guard"):          # 还手和打这一处是两种打法，各拿各的
            self._put_down()
        if self.waiting and self.loop.question is None:          # 那一问还挂着、半路去还了个手的，不算他答过了
            self.waiting = False
            self._answered()
            self._card("等你回答", "")
            self.afresh()
            if self.loop.run["left"]:               # 刚说了先不管的，先前看到它的那几眼不作数了
                self.sentry = self._watch(keep=False)
        mine = self.loop.run["special"]
        if mine and mine["place"] and not mine.get("guess") and not self._heard(dict(zip("xz", mine["place"]))):
            self.said.append(tuple(mine["place"]))      # 流程接手了才算说过：正忙着别的、还在等回答时看到的，不能就这么漏掉
        if not keen:
            self._put_down()
        if self.loop.phase == "rest":               # 在原地等重生：等下冒出来的都是新的，来路看清了的那句话不作数。最可能出特殊奇波的正是这一批
            self.scouted, self.cleared, self.waited = False, (-math.inf, None), True
        elif self.loop.phase == "watch" and self.quick is None and self.scouted and not self.waited and 0. <= (late := self.now() - self.loop.run["due"].get(self.loop.spot.key, -math.inf)) < WAITED_S:          # 刚过重生的点就飞到了：路上看小地图那会儿这一批还没出来，「来路看清了」说的不是它们。和站着等到点的一样，看到过点满六秒
            self.scouted, self.cleared = False, (-math.inf, None)          # 先放下：看到一半他切走了、出了岔子的，回来不能还当看清了
            self.scouted = self._eye_up(max(.5, WAITED_S - late), WAITED_S - late + 2.)
            self.cleared = (self.clock(), self._here()) if self.scouted else self.cleared
        elif self.waited:
            self.waited = False
            if self.loop.phase == "watch" and self.quick is None and EYE_MORE_S and ALONG and self.no_pet < NO_PET:          # 等完了：从这时起站着再看满六秒，没有特殊奇波才带着自己的奇波打。反正到早了；不带的话，飞得高的够不着就放过了（20261230_013127 第 28、29 场）
                self.scouted = self._eye_up(WAITED_S, WAITED_S + 2.)
                self.cleared = (self.clock(), self._here()) if self.scouted else self.cleared
        if self.spotted is not None:                # 刚才站着看的时候像是有一只：就拿那一眼当这一眼交给流程，不然一拿起快手又从头看，标记灭了就没人知道
            (look, frame), self.spotted, self.scouted, self.cleared = self.spotted, None, False, (-math.inf, None)
            look = replace(look, frame=self.clock() + self.zero)
        else:
            look, frame = self._close_up() if keen else self._glance()
            if not keen and look.found and self.loop.run["left"] and not self.loop.run["special"]:
                look, frame = self._left_again(look, frame)
        if self.left_seen > self.left_said:
            self.left_said = self.left_seen
            self.notify("小地图边上那只是刚才说先不管的那只，接着打")
        if look.found:
            look = self._mark_here(look) or look
            self._note_special()
        if self.far is not None:
            self._far_news()
        self.record.look(self.loop.phase, look, frame)
        self._stood_clear(look)
        if self.loop.phase == "rest" and look.clear and not self.loop.held and self.clock() - self.along_at >= CALL_S and self.state().mounted is False and self._loyal():          # 站着等重生的时候也看一眼它在不在外面
            self._pet_ready()
        return look

    def _stood_clear(self, look):
        """还没飞过、还没打过，站着一眼一眼看，小地图六秒没有特殊奇波：和飞过来一路看清了一样算（_seen_on_foot）。头一处走过去就到的，以前当没看清，先收好奇波、等两秒、锁着石头后面那只不敢打（20261229_175359）。"""
        quiet, now = not (look.minimap or look.guide or look.head or look.found) and look.minimap is not None, self.clock()
        near, self.quiet_seen = now - self.quiet_seen <= 2.5, now          # 两眼隔得久（中间开了大地图）的从头数
        self.quiet_at = (self.quiet_at if near and self.quiet_at else now) if quiet else None
        if self.number == 0 and quiet and self.loop.phase != "rest" and self.clock() - self.quiet_at >= SCOUT_S and (here := self._here()) is not None:
            self.cleared = self.clock(), here

    def strike(self):
        if self.fight is not None:                  # 黑了一阵刚收起快手、战斗界面又回来了的那一眼，手里没有东西
            self.fight.strike()

    def cease(self):
        self.job = None
        if self.fight is not None:
            self.fight.cease()

    def release(self):
        self.cease()
        self._put_down()
        self.task._hold_forward(False)
        self.idle_at = self.clock()

    def start(self, name, **args):
        self.job = name, args

    def poll(self):
        """一口气做完。飞一趟要几分钟，流程就在这里等着。"""
        if self.job is None:
            return Result(False, note="没有在做的事")
        (name, args), self.job = self.job, None
        return self._run(name, **args)

    def notify(self, text):
        self.record.say(text)
        loud = self.loop.run["special"] or self.loop.held or self.loop.phase == "done" or text.startswith((LEVEL_SAYS, NOBODY))     # 跳过一处、调好了档，只写进日志
        self._log(f"打群落：{text}", bool(loud))

    @beside_the_point
    def _log(self, text, notify):
        self.task.log_info(text, notify=notify)

    @beside_the_point
    def _hint(self, key, text):
        """打的时候要让用户知道的一句。down 单子上写的那一位倒下了，weak 血太少，absent 叫了没上来，doubt 没敢换：每一处都记，提示一种只弹头一次；slow 打得太慢：一趟只说一次；who 自动挑了谁、为什么，roster 还没看过角色。"""
        if (again := key in self.hinted) and key == "slow":
            return
        if key == "slow" and self.loop.above:
            text += "或者把世界等级选低一点。"
        self.hinted.add(key)
        self.record.say(text)
        self._log(f"打群落：{text}", not again)

    @beside_the_point
    def _card(self, key, text):
        self.task.info_set(key, text)

    @beside_the_point
    def progress(self):
        self.task.info_set("进度", self.loop.status())

    @beside_the_point
    def lap_done(self, rounds):
        self.record.say(f"转完 {rounds} 圈。{self.loop.lap_text()}。{self.loop.status()}")

    @beside_the_point
    def _told_him(self):
        """问到这一只了，就算说过了：他答完「抓到了」，标记还新着，不能又当成刚冒出来的再问一遍、多数一只。
        还说不出它在哪的，看眼前是不是正好只有一个新标记：是就先把真位置告诉流程，照那里封，再记成说过；有两个的分不清是哪只，都留着。
        asked_by 记下问的时候：先不管的有几只、人站在哪、它自己那条还没认准的标记（位置说得出来的不记）。他答了先不管，照这几样认它。"""
        self.asked_by = None
        if (mine := self.loop.run["special"]) is None:
            return
        if self._fends and mine.get("faint") and self.clock() - self.hazy[0] <= HAZY_S and hasattr(self.marks, "observe"):          # 一直没看清，还是得叫他来看：标成「可能还有一只」
            from src.kibo.kibo_marks import SCREEN_ONLY
            self.marks.observe(self.plan.region, *self.data.pixel(*self.hazy[1]), True, source=SCREEN_ONLY, radius=HEAD_M)
            self.hazy = -math.inf, None
        now, here = self.marks.clock(), self._at()
        moved = bool(here and mine["place"] and dist(here, mine["place"]) > 2 * BY_ONE_M)          # 挨着打，传送走了才问的：眼前的标记和它没关系，人站的地方（离它 BY_ONE_M 米以上）也不算在它旁边
        others = {} if moved else self._others() or {}      # 位置说不出来的那只，眼前正好只有一条没认准的标记，才算是它的：有两条的分不清，宁可多问一次
        self.asked_by = len(self.loop.run["left"]), next(iter(others)) if len(others) == 1 and (not mine["place"] or mine.get("guess")) else None, None if (dist(here, mine["place"]) > BY_ONE_M if here and mine["place"] else mine.get("shaken")) else here
        if mine["place"] and not mine.get("guess"):
            self.said.append(tuple(mine["place"]))
            return
        about = tuple(mine["place"]) if moved else here
        near = [(mark["x"], mark["z"]) for mark in self._new() if now - mark["last"] <= SEEN_S and about is not None and dist(about, (mark["x"], mark["z"])) <= (2 * BY_ONE_M if moved else SEEN_M)]
        if len(near) == 1:
            self.loop.placed(near[0])
            self.said += near
        elif not near and mine.get("rough"):
            self.said.append(tuple(mine["place"]))

    def ask(self, question):
        self._put_down()
        self.idle_at = self.clock()
        if self.order.anyway and question.key in ANYWAY and self.loop.reply(ANYWAY[question.key], question.key):
            self.record.say(f"{question.text}照单子上写的：{ANYWAY[question.key]}")
            return
        text = f"{question.text}（{' / '.join(question.options)}）"
        self.waiting = True
        self._told_him()
        self.record.say(f"等用户回答：{text}")
        self._card("等你回答", text)
        self._log(f"打群落：{text}", True)

    def save(self, doc):
        Store(STATE).save(doc)

    def close(self):
        self._put_down()
        self._card("等你回答", "")

    def cross(self):
        """人在另一张图：世界等级是各图各调的，得先过去再读。到了、路上看到了特殊奇波、用户叫停，都返回空串，由流程接着办。"""
        for _ in range(2):
            why = self._fly(self.plan.spots[0].where, f"先去{REGIONS[self.plan.region]}")
            if why in ("", PAUSED) or self.loop.held or self._near(self._new()) is not None:
                return ""
        return why

    # ---- 要花时间的事 ----

    def _run(self, name, **args):
        began, t = self.clock(), self.record.t()
        try:
            result = self._till_done(name, args)
        except ENOUGH as error:
            self.enough(error)
            result = Result(False, note=str(error))
        except work.Halted as halt:
            result = Result(False, note=str(halt))
        except TROUBLE as error:
            logger.warning("打群落的「%s」没做成", name, exc_info=True)
            result = Result(False, note=str(error) if any("一" <= ch <= "鿿" for ch in str(error)) else "中途出了点岔子")          # 识字库报的是英文，用户看不懂
        self.record.row(t=t, job=name, **{k: v for k, v in args.items() if v}, ok=result.ok, value=result.value, note=result.note,
                        seconds=round(self.clock() - began, 1))
        return result

    def _till_done(self, name, args):
        """做一件。自己的桌面上做到一半他切走了：等他回来，这一件从头做。调等级先读再调，从头做也不会多调。"""
        back = False                                # 上一回断在半路，说不准停在哪一页
        for left in reversed(range(1 + AGAIN)):
            try:
                if back and name not in ("read_tier", "set_tier", "revive"):          # 前两样自己会从手上这一页接着走；倒下了的，只有「复苏」能点
                    self._to_world()
                return getattr(self, "_" + name)(**args)
            except work.Away:
                self._front_again()
                if _paused(self.task) or self.loop.held and self.loop.phase != "clean":         # 收尾就是因为叫了停，那几件还要做完
                    return Result(False, note=PAUSED)
                back = True
        return Result(False, note=STOLEN)

    def _read_tier(self):
        if (got := self._drive(tier.ReadTier)).ok:
            self._keep_tier(got.value)
        return got

    @beside_the_point
    def _keep_tier(self, seen):
        """这张图现在第几档、能选哪几档，记一笔：填单子的那一页照它说「最高能选到哪」。没看清能选哪几档的，以前看清的留着。"""
        level, can = seen
        work.note_tier(REGIONS[self.plan.region], level, can)

    def aimed(self):
        """选了第几级、真在第几级打、能选哪几档，写进记录：以后量得出每一级一只要打多久。还没定的是 None；不动等级的、没看到等级的也是：流程拿第 1 档充数，真在第几级不知道。"""
        return dict(chosen=self.order.low, used=self.loop.low, unlocked=[*self.loop._options]) if self.loop.low and self.loop.rules.tiers else None

    def _first_try(self):
        """外服先试的那一圈：头一回要换世界等级、要开打以前，先记成用掉了，软件这时候关掉也不会多出一圈。只看等级的不算。
        记不下来的返回为什么，那就不动手。国服的、他说过做对了的，什么都不记。"""
        lang = server_trial.real(self.task)
        if lang not in servers.NAMES or server_trial.using(self.task, lang, servers.HUNT):
            return ""
        try:
            server_trial.begin(self.task, lang, servers.HUNT)
        except OSError:
            return "先试的这一圈没记下来，没有动手：看看硬盘满没满"
        server_trial.settle(self.task, True)
        return ""

    def _set_tier(self, **to):
        if why := self._first_try():
            return Result(False, note=why)
        return self._drive(partial(tier.SetTier, to["tier"]))

    def _drive(self, job):
        """开大地图读档位、换档位。先把快手收起来、站住。"""
        from src.tasks.KiboRouteTask import KiboRouteTask
        self._put_down()
        self.quiet_at, self.cleared = None, (-math.inf, None)         # 调完等级，冒出来的是另一批
        self.task._hold_forward(False)
        outer = getattr(vars(self.task).get("_standing"), "key", "")
        outer = "" if outer == "busy" else outer    # 那是看门狗说上一步太久，不是在等的，不用还
        KiboRouteTask._stand(self.task, "tier")     # 十几秒，看门狗那条线会替它说话：说清楚在做这个
        try:
            for again in (False, True):
                one = job(self.plan.region, consent=True, standing=self._standing(), log=lambda row: self.record.row(**row), langs=(servers.CN, *servers.HUNTED))
                done = work.drive(self.hands, one)
                if done.ok or again or not one.shut_out or not deaf_hands.knock(self.task, self.state):          # 按键一下都不理的，整趟在那里面停
                    break                               # 又按得开的，大地图正开着，从那里接着看
        finally:
            KiboRouteTask._stand(self.task, outer)
        return Result(done.ok, done.value, done.note or done.message)

    def _standing(self):
        """人是不是就站在要调等级的那张图上：现在认得出，或者两分钟内认出过、后来没认出在别的图上。都不是的，先站着等三秒。
        刚关掉大地图，小地图要几秒才认得出：以前只看那一眼，紧接着再开、图名又被首领的头像压住的，就什么都不敢动（20261225_194221 收尾，两回开着地图白等 8 秒）。"""
        for wait in (0., *(.5,) * 6):
            if wait:
                self.hands.sleep(wait)
            if self._at() is not None or self.last_on[0] == self.plan.region and self.clock() - self.last_on[1] <= LAST_ON_S:
                return True
        return False

    def _go(self, place, spot=""):
        """去一群旁边，或者一只特殊奇波旁边：飞过去、落下来、下坐骑、站稳。已经站在旁边就不飞。
        去特殊奇波旁边的，自己的奇波收好；去打一群的照 _pet_ready：一律先收，带着打的那只一落地就让它收走了，接着再按召出，游戏又不理（20261229_154854）。"""
        if spot:
            self._dress()
            self._pick()
        began, before, self.stop_key, waited = self.clock(), self.stop_key, None, self.rested()
        self.eyed_out = False
        why = "" if spot else self._sidelong(place)
        why = why or self._beside(place, spot)
        if spot and not why:                        # 走成了一程：记下花了几秒，下回排路线用
            self.stop_key = spot
            if before and self.land.times is not None:
                self.land.times.add(before, spot, self.clock() - began - (self.rested() - waited))          # 他切走、停着等的不算
        self._renew()                               # 飞的那一程自己等过他了，不再当成又切走一回
        if spot and not why and not self.scouted and not self.eyed_out and self.spotted is None and self.loop.run["due"].get(spot, 0.) <= self.now():          # 头一处就在旁边、跑几步就到的，路上没看够：站着看满再打，路上看过的几秒减掉。还要等重生的，等完了再看（_look）；传送过来已经站过一遍没看成的，不再站第二遍
            self.scouted = self._eye_up(max(1., SCOUT_S - self.eyed_s) if EYE_BLUR_S else SCOUT_S, SCOUT_S + 2.)
            self.cleared = (self.clock(), self._here()) if self.scouted else self.cleared
        why = why or ("" if (self._pet_ready() if spot else self._kibo_in()) else KIBO_OUT)
        if spot and not why:                        # 出发的时候骑着的，落了地再看：在空中打不开编队页
            self._pick()
        return Result(not why, HIT if why == STRUCK else DEN if why and self._no_way(place) else "far" if self.apart and not why else None, why)

    def _no_way(self, place):
        """那里在山洞里，这一趟接连几回都没飞成，不再去了。"""
        from src.tasks import cave_hands
        return (cave := self._den(place)) is not None and bool(cave_hands.given_up(self.task, cave))

    def _dress(self):
        """开跑前替他换编队（outfit.Wardrobe.dress），一趟一回。没换成的说一声为什么，照他现在的队伍打；挑好的那一位一整趟都用她。"""
        if not self.undressed:
            return
        if not consent.given(*DRESSING):            # 开跑以后才收回的
            self.undressed = 0
            return
        if self.number == 0 and self.state().mounted is True and self.off_at == -math.inf:
            self._hop_off(self.wings(), ())         # 骑着的打不开编队页。没下来就等到了头一处再换
        if not self._afoot():
            return
        began, self.undressed, who = self.clock(), self.undressed - 1, account.proven()
        facts = battle_data.load()
        owned = {one.id: one for one in roster.load(facts).characters} if facts else {}
        self._card("正在做", "看看编队，换上打得远的")
        self._put_down()
        self.task._hold_forward(False)
        got, why, robe = None, "", self._wardrobe(partial(self._dress_on, who, self._go_on))
        try:
            if not who:                             # 只当还是上次那个号的，记记录可以将就，动编队不行
                raise outfit.Astray("这一回没认出是哪个游戏号")
            if not self._kibo_in():                 # 自己的奇波先收回来，亲眼看到收好了：换了一只，原来那只还在外面的话说不清
                raise outfit.Astray("自己的奇波收不回来")
            got = robe.dress(owned, facts, FAR_HEROES | GUNNERS, fixed=self.order.who - 1 if self.order.who > 0 else None,
                             squads=self.order.squads and consent.given(*PICKING))
        except ENOUGH:                              # 号被挤下来、任务停了：账已经记着，一下都不再点
            raise
        except work.Away:
            self.undressed += 1                     # 换到一半他切走了：回来先照账换回去，再从头换
            raise
        except work.Halted as halt:
            if _paused(self.task) or self.loop.held:
                self.undressed += 1
                if not _paused(self.task) and not self.loop.hasty:          # 他点了停止：退出编队，好接着收尾
                    robe.go_on = self._let_finish
                    with suppress(outfit.Astray, work.Halted):
                        robe.leave()
                raise
            why = str(halt).rstrip("。")
        except Exception as error:
            if not isinstance(error, outfit.Astray):
                logger.warning("换编队出错了", exc_info=True)
            why = str(error).rstrip("。") or "软件出了错"
        finally:
            self.off_at += self.clock() - began     # 开着那一页的时候人没动
            self.along, self.along_at, self.no_pet = False, -math.inf, 0           # 换没换成都重新看它在不在外面
        robe.go_on = self._go_on                    # 剩下的只是退出来，不用再问同意
        if got is None:
            self.unrobed = why
            if not consent.given(*DRESSING):        # 做到一半收回的：不再换，也不替他换回去，账留着，结束那句里说
                self.undressed = 0
        self._shut_pages(robe)
        if got is None:
            self.record.say(f"换编队：{why}")
            if not self.undressed:
                self._hint("dress", f"编队没换成（{why}），照现在的队伍打。")
            return
        self.undressed, self.nebula = 0, got.get("nebula")
        if self.order.who == AUTO:
            self.who, self.picks = got["slot"], 0
        if self.arms is not None:
            self.arms.know({k: one["id"] in FAR_HEROES | GUNNERS for k, one in enumerate(got["team"], 1) if one})
        name = got["team"][got["slot"] - 1]["name"]
        self._hint("dress", f"这一趟用 {got['slot']} 号位的{name}打。" + ("换好了：" + "；".join(got["changed"]) + "。打完替你换回去。" if got["changed"] else "她已经带着星云伊欧，编队没动。"))

    def _wardrobe(self, go_on=lambda: None):
        from src.kibo.growth import read
        return outfit.Wardrobe(self.hands, read._local(), say=lambda text: self._card("正在做", text), who=account.proven() or account.at().tag, go_on=go_on)

    def _dress_on(self, who, go_on):
        """换编队、换回去的每一下以前都问一次：收回了同意的、开着那一页的时候掉线重新登进去的，马上停手。who 是动手的时候认准的那个号。"""
        go_on()
        if not consent.given(*DRESSING):
            raise work.Halted(DRESS_BACK)
        if account.proven() != who:
            raise work.Halted(DRESS_WHOSE)
        if (watch := vars(self.task).get("_stall")) is not None:          # 看四队要一两分钟，中间一句话都不说：不报平安，看门狗满三分钟就把整趟停了
            watch.beat()

    def _let_finish(self):
        """收尾时一步一问：点过一回停止的照样做完；又点了一回、按了暂停、手用不了了，就停。"""
        if _paused(self.task) or self.loop.hasty:
            raise work.Halted(PAUSED if _paused(self.task) else "你按了停止")

    def _shut_pages(self, robe):
        """关掉编队，回到能走动的画面。关不掉的往外抛 Halted，请他来看一眼。"""
        shut = lambda: work.go(robe.hands, (*WORLD, "battle", "boss_battle"))
        try:
            robe.leave()
        except outfit.Astray as error:
            logger.info("没退回编队的总览：%s", error)
        try:
            shut()
        except (*ENOUGH, work.Away):
            raise
        except work.Halted as halt:
            logger.info("编队页关了一回没认出来：%s", halt)
            self.hands.sleep(1.)
            shut()

    def owes(self):
        """收尾时要不要把编队换回去：这张单子要换编队、点过头，是哪个号认得准（半路掉线重进过的，要重新认准），而且账上真的欠着。"""
        if not self.order.dress or not consent.given(*DRESSING) or not account.proven():
            return False
        try:
            return bool(self._wardrobe().owed()[0])
        except outfit.Astray as error:
            logger.info("编队的账：%s", error)
            return False

    def _undress(self):
        """收尾：编队换回开跑前的样子。换不回去的说为什么，账留着，下一趟再还。"""
        if not self.owes():
            return Result(True)
        robe, self.unrobed = self._wardrobe(partial(self._dress_on, account.proven(), self._let_finish)), "停在半路了"
        self._put_down()
        self.task._hold_forward(False)
        why = self._hop_off(self.wings(), (), self._let_finish) if self.state().mounted is True and self.off_at == -math.inf else ""
        if why := why or ("" if self._kibo_in() else "自己的奇波收不回来"):
            self.unrobed = why
            return Result(False, note=why)
        try:
            said = robe.undress()
        except (outfit.Astray, work.Halted) as error:
            if not isinstance(error, outfit.Astray) and str(error) not in (DRESS_BACK, DRESS_WHOSE):
                raise
            self.unrobed, robe.go_on = str(error).rstrip("。"), self._let_finish          # 换到一半他收回了同意、重新登进去过的：只退出来，账留着
            self._shut_pages(robe)
            return Result(False, note=self.unrobed)
        robe.go_on = self._let_finish
        self._shut_pages(robe)
        self.unrobed = ""
        self.record.say(said)
        self._log(f"打群落：{said}", False)
        return Result(True)

    def owed(self):
        """结束时那句话后面要不要接一句：编队还欠着没换回去，原来是什么样。没欠的是空串。"""
        try:
            was, _ = self._wardrobe().owed()
        except Exception as error:
            return f"{str(error).rstrip('。')}。" if isinstance(error, outfit.Astray) else ""
        if not was:
            return ""
        how = "下次开跑先替你换回去" if self.order.dress and consent.given(*DRESSING) else "想让软件换回去，打开「开跑前替我换编队」再打一回"
        return f"编队没换回去{f'（{self.unrobed}）' if self.unrobed else ''}，开跑前是：{was}。{how}，等不及就自己换一下。"

    def _pick(self):
        """单子写着自动的：站在地上时看一眼编队页，从队里三个人里挑一个，一整趟都用她。认不准就谁在场谁打，不瞎换。"""
        if not self.picks and self.peeks and self.nebula is None and self.who and self._afoot():          # 人是他点的，或者换编队没换成：只看她带着谁
            self.peeks -= 1
            self._bonded(self._members()[0])
            return
        if not self.picks or not self._afoot():
            return
        facts = battle_data.load()
        owned = {one.id: one for one in roster.load(facts).characters} if facts else {}
        if not owned:
            self.picks = 0
            if facts:
                self._hint("roster", "谁上场打：还没看过你的角色，这一趟谁在场谁打。先看一遍角色和背包，软件就能挑最强的上。")
            return
        began, self.picks = self.clock(), self.picks - 1
        try:
            members, why = self._members()
        except work.Away:
            self.picks += 1                         # 看到一半他切走了，也不算看过
            raise
        except work.Halted:
            self.picks += _paused(self.task)        # 看到一半暂停的，不算看过
            raise
        finally:
            self.off_at += self.clock() - began     # 开着那一页的时候人没动、镜头没转：刚落地记的那几样照样作数
        if members and self.arms is not None:
            self.arms.know({k: id in FAR_HEROES | GUNNERS for k, (id, *_) in enumerate(members, 1)})
        slot, said = strongest(members, owned, facts) if members else (0, why)
        if members or not self.picks:
            self.picks, self.who = 0, slot
            self._bonded(members)
            self._hint("who", f"谁上场打：这一趟用 {said}。" if slot else f"谁上场打：{said}，挑不出来，这一趟谁在场谁打。")
        else:
            self.record.say(f"没认清队里是谁：{said}")

    def _bonded(self, members):
        """上场的那位带着的是不是星云伊欧。看的是刚才那一眼编队页（_members）记下的。"""
        if members and 0 < self.who <= len(self.bonds):
            self.nebula = outfit.is_nebula(self.bonds[self.who - 1])
            self.record.row(nebula=self.nebula, seat=self.who)          # 12-31 查「近战够不着」，不知道软件认没认出来，翻了半天

    def _members(self):
        """编队页上一到三号位各是谁：([(编号, 名字, 几级)], 没认清的缘故)。三个都认得、连着两眼一样才算。看完关掉那一页，关不掉的往外抛 Halted。
        开着那一页时被打了，关掉以后就是战斗画面：也算关掉了，认清的三个人照用。"""
        from src.kibo.growth import read
        if (know := read._local()).data is None:
            return (), "这台电脑上没有认名字用的资料"
        self._put_down()
        self.task._hold_forward(False)
        last, why, found = None, "", ()
        try:
            work.go(self.hands, "team")
            for _ in range(6):
                page = read.read_team(self.hands.picture(), self.hands.boxes, know)
                now, why = [one["hero"] and one["hero"]["id"] for one in page["members"]], "，".join(page["why"].values())
                if len(now) == 3 and now == last:
                    if all(now):                    # 读页面那边的编号是文字，名单里的是数字（20261225_164844：三个都在名单里，却说没有）
                        found = tuple((int(one["hero"]["id"]), one["hero"]["name"], one["hero"]["level"]) for one in page["members"])
                    self.bonds = [(one["kibo"] or {}).get("name") for one in page["members"]]
                    self.picks = 0                  # 看清了，再看也一样：主角改过名字，认不出来
                    break
                last = now
                self.hands.sleep(.3)
        except (*ENOUGH, work.Away):
            raise
        except Exception as error:                  # 只是挑个人，看不成就照旧打
            logger.info("编队页没看成", exc_info=True)
            why = str(error).rstrip("。") if isinstance(error, work.Halted) else ""
        shut = lambda: work.go(self.hands, (*WORLD, "battle", "boss_battle"))
        try:
            shut()
        except (*ENOUGH, work.Away):
            raise
        except work.Halted as halt:                 # 关是关了，那一眼正好没认出来：再看一回。以前认清的三个人就这么丢了（20261225_155555）
            logger.info("编队页关了一回没认出来：%s", halt)
            self.hands.sleep(1.)
            shut()
        return found, why or "编队页没看清"

    def _beside(self, place, spot):
        """到了旁边返回空串，没到返回为什么。旁边没有平地、只能停在远处的，记在 apart。"""
        self._put_down()
        self.apart, self.no_skim, self.eyed_s = False, "", 0.          # 上一处路上看的那几秒，不带过来
        group = next((s for s in self.plan.spots if s.key == spot), None)
        self.to_fight = group is not None
        stands = self._stands(group) if group else ((*place[:2], None),)
        standing = group is not None and ON_FOOT and self.off_at > -math.inf          # 下了坐骑以后没再骑过：定位那边还说骑着、说不准，也当站着
        here = self._at() if standing else self._here()
        for _ in range(FIND_TRIES if standing else 0):          # 刚打完、刚转过镜头，定位断了一眼：等它认出来。以前当场改成飞，十五米远的一处飞了十七秒，四十米的飞了三十二秒（20261229_171455 第 3、22 场）
            if here is not None:
                break
            self.wings().sleep(SETTLE_S)
            here = self._at()
        rode = False
        if group is not None and here is not None and not self._strolls(here, stands) and (low := self._skim_way(here, stands)):
            self.eyed_s, began = 0., self.clock()
            why, rode = self._skim(here, low), True
            self.record.row(skim=round(float(low[1][-1]), 1), points=len(low[0]), took=round(self.clock() - began, 1), note=why)
            if why in STOPS:
                return why
            here = self._here()
            if not why:
                self._seen_on_foot(here, self.eyed_s)
                return ""
            stands = self._stands(group)
        if group is not None and here is not None and not vars(self.task).get("_backfill_relocate") and not self._strolls(here, stands) and (way := self._on_foot(here, stands)):
            self.eyed_s, began = 0., self.clock()
            why = self._run_to(way)
            self.record.row(ran=round(foot_lane.length(here, way), 1), points=len(way), took=round(self.clock() - began, 1), note=why)
            if why in STOPS:
                return why
            here = self._here()
            if not why:
                self._seen_on_foot(here, self.eyed_s)
                return ""
        if group is not None:
            self.record.row(no_skim="认不出自己在哪" if here is None else self.no_skim or "离得近")
        if group is not None and (by := self._port_in(here, stands, PORT_RIDE and not rode)) is not None:
            self.eyed_s = 0.                        # 开地图、加载的那十几秒不算在看。要先清再走：以前写在一行里，走那几步看的全让它清掉了，传送过来的从来没算看清过
            why = self._from_port(by, stands)
            if why in STOPS:
                return why
            if not why:
                need = max(1., SCOUT_S - self.eyed_s)
                self.scouted = self._bare_of_specials() and (self.eyed_s >= SCOUT_S or self._eye_up(need, max(EYE_MORE_S, need + EYE_BLUR_S) if EYE_BLUR_S else EYE_MORE_S))
                self.eyed_out = bool(EYE_BLUR_S and EYE_MORE_S) and not self.scouted          # 站过一遍没看成：_go 里别从头再站八秒（20261230_071853，去 323 四回都多站了十秒）
                self.cleared = (self.clock(), self._here()) if self.scouted else self.cleared
                return ""
            here = self._here()
        if here is not None and (self._strolls(here, stands) if group else min(dist(here, at[:2]) for at in stands) <= CLOSE_M):
            if group is not None:
                self._seen_on_foot(here)
            return ""
        if group is None:
            place, _ = hunt_plan.landing(self.data, stands, shut=self.land.shut, others=self.land.crowd, roof=self._roof(stands[0]))
            if place is None and self.order.special != "capture":        # 只是停在旁边叫人来，不用走到它跟前：远一点也比把人丢在几百米外强。自己抓的要走过去，照旧交给用户
                place, _ = hunt_plan.landing(self.data, stands, shut=self.land.shut, others=self.land.crowd, far=WIDE_M, walk=False)
                self.apart = place is not None and dist(place, stands[0][:2]) > hunt_plan.LAND_FAR_M
            if place is None:
                return "它旁边没有能落脚的平地，请你自己过去"
        elif NEAR_SIDE:
            place = self._near_side(place, stands)
        self.sentry, began = self._watch(keep=False), self.clock()
        why = self._fly(place, "第 {}/{} 处「{}」".format(*self.loop.at, group.name) if group else "特殊奇波旁边")
        why = why or self._land(place, stands)
        self.scouted = not why and group is not None and self.clock() - began >= SCOUT_S and self._bare_of_specials()
        if self.scouted:
            self.cleared = self.clock(), self._at() or tuple(place[:2])
        return why

    def _eye_up(self, need, most):
        """传送过来、走了几步就到了的，等完重生的，小地图还没看够：站着一眼一眼看，接连 need 秒都看清了没有特殊奇波，返回真；最多看 most 秒。
        放哨的三样信号每一眼都看：有一只的，那一眼留给流程（spotted），在打架、不在大世界的，当场算没看清，一眼都不宽限。
        糊了、不知道自己在哪的，不满 EYE_BLUR_S 的不从头数，那一会儿不算看过；满了的、剩下的工夫已经看不满的，当场走：以前糊一眼就从头数，又一定站到头，13 回没看成，每回白站八秒（20261230_071853）。两眼隔得久的照旧从头数。
        每回结束记一行 eyed：成没成、几秒、断在哪一样。
        以前都当成没看清，先把自己的奇波收好再打；人够不着天上的，山洞里头四处，蝙蝠飞得高一点就放过了，三分钟只打了五只，带上以后那一处九秒打完（20261230_010312 第 8–12 场）。"""
        began = clear_at = self.clock()
        until, last, seen, was, broke, why = began + most, None, 0., False, {}, ""
        while EYE_MORE_S and ALONG and self.no_pet < NO_PET and self._bare_of_specials() and not (_paused(self.task) or self.loop.held):
            (look, frame), now = self._glance(), self.clock()
            if look.found:
                self.spotted = look, frame
            if why := "像有一只" if look.found else "挨打了" if look.hit else "在打架" if look.fighting else "不在大世界" if look.scene != "world" else "跟前有血条" if look.targets else "":
                break
            hazy = "战斗说不准" if look.fighting is None else "小地图" if look.minimap else "画面上的标记" if look.guide or look.head else "小地图边上" if not look.clear else "认不出位置" if self._at() is None else ""          # 不知道自己在哪的，小地图上有没有也说不准
            if last is not None and now - last > 1.:          # 两眼隔得太久，中间没人看着
                seen, was, need, clear_at = 0., False, SCOUT_S, now
            seen += now - last if was and not hazy else 0.
            last, was, clear_at = now, not hazy, clear_at if hazy else now
            if hazy:
                broke[hazy] = True
            if not hazy and seen >= need - 1e-6:
                self.record.row(eyed=True, took=round(now - began, 1), broke="、".join(broke))
                return True
            if hazy and now - clear_at >= EYE_BLUR_S:          # 糊得久了
                if EYE_BLUR_S:
                    break
                seen, need = 0., SCOUT_S    # 老样子：糊过一眼，路上看的也不作数了，从头看满
            if now >= until or EYE_BLUR_S and now + need - seen > until + .1:          # 剩下的工夫看不满了
                break
            self.wings().sleep(.1)
        if EYE_MORE_S and ALONG and last is not None:
            self.record.row(eyed=False, took=round(self.clock() - began, 1), broke=why or "、".join(broke) or "来不及看满")
        return False

    def _seen_on_foot(self, here, took=0.):
        """没飞、跑过来的：刚才飞过来的那一程离这里不远、一路看清了没有特殊奇波，这里就也算看清了。
        贴着地骑、跑了 took 秒的，够久了和飞过来的一样算：小地图一样一路看着。以前骑一百多米过来的当成没看过，落地又从头等两秒，后面几处全跟着等（20261229_194224 第 3–6 场）。"""
        if took >= SCOUT_S and here is not None and self._bare_of_specials():
            self.cleared = self.clock(), here
        when, where = self.cleared
        self.scouted = here is not None and where is not None and self.clock() - when < SEEN_CLEAR_S and dist(here, where) < SEEN_CLEAR_M and self._bare_of_specials()

    def _bare_of_specials(self):
        """这一阵小地图上一只特殊奇波都没有：看准了位置的没有，只在边上看到方向的（离人 43 到 100 米）也没有。"""
        if self._near(self._today() or ()) is not None:
            return False
        now = self.marks.clock()
        return not any(now - mark["last"] <= SEEN_S and not self._is_far(mark) for mark in self.marks.marks(self.plan.region, include_suspect=True) or ())          # 证明在很远的那只，不耽误带着自己的奇波打

    def _on_foot(self, here, stands):
        """从 here 绕几步跑到最近的一只那里依次经过哪几个点；太远、跑不过去、要飞进洞的是空的。"""
        goal = min((tuple(at[:2]) for at in stands), key=lambda at: dist(here, at))
        den = self._den(goal) if ON_FOOT else None
        most = hunt_plan.RUN_FAR_M if den is None else hunt_plan.DEN_FAR_M
        if not ON_FOOT or dist(here, goal) > most or den is not None and self._den(here) is not den:
            return ()
        return foot_lane.lane(self.data, here, goal, shut=None if den is not None else self.land.shut, avoid=() if den is None else hunt_plan.den_off(self.data, den), most=most)

    def _port_in(self, here, stands, ride=False):
        """先传送、落了地跑过去就行的（ride：贴着地骑过去也行，平常的传送点也看），返回那个传送点，不值得的是 None。洞里的：直着走不到、也绕不过去，就点首领图标进去。"""
        goal = min((tuple(at[:2]) for at in stands), key=lambda at: 0. if here is None else dist(here, at))
        den, tried = self._den(goal), vars(self.task).setdefault("_cave_no_port", set())
        if not ON_FOOT:
            return None
        if den is not None:
            if den.boss_port is None or {den.name, den.boss_port.name} & tried or here is not None and self._den(here) is den and self._strolls(here, stands):
                return None
            return SimpleNamespace(point=den.boss_port, waypoint=Waypoint(*den.boss_port.land), scan=False)
        by = self._boss_port(goal)
        if by is None and ride and (at := self._nearest_port(goal)) is not None:          # 平常的传送点：不给 waypoint，由 _transfer 照坐标认
            by = SimpleNamespace(point=SimpleNamespace(name=f"{at[0]:.0f},{at[1]:.0f}", land=self.data.pixel(*at)), waypoint=None, scan=False)
        if by is None or by.point.name in tried:
            return None
        land, pace = tuple(self.data.world(*by.point.land)), self.plan.pace
        if way := self._on_foot(land, stands):
            run = foot_lane.length(land, way) / hunt_plan.DASH_MPS + hunt_plan.TURN_S
        elif ride and (low := self._skim_way(land, stands)):              # 跑不到的，贴着地骑得到也行：飞一程要升到半空再降下来，慢十几秒（20261229_183808 去 319 飞了五十秒，传送加骑过去估三十一秒）
            run = hunt_plan.SKIM_S + float(low[1][-1]) / hunt_plan.SKIM_MPS
        else:
            return None
        climb = lambda at: hunt_plan.climb(self.land.ground, at, goal) if self.land.ground else 0.
        fly = math.inf if here is None or not self._direct(goal) else pace.hop_s + dist(here, goal) / pace.fly_mps + climb(here)
        if by.waypoint is None:                 # 要是本来也是先传送到这里再飞的，比的是落地以后那一段
            fly = min(fly, pace.station_s + pace.hop_s + dist(land, goal) / pace.fly_mps + climb(land))
        return by if pace.station_s + run < fly + PORT_SPARE_S * (by.waypoint is None) else None

    def _from_port(self, by, stands):
        """传送到 by，站着，跑到最近的一只那里。没成返回为什么：传送不过去的这一趟不再试，跑不过去的照旧飞。"""
        from src.kibo.route import Route
        from src.tasks.KiboRouteTask import SwitchedAway
        task, began = self.task, self.clock()
        self._put_down()
        task.info_set("进度", "第 {}/{} 处「{}」，传送过去再跑几步".format(*self.loop.at, self.loop.spot.name))
        task._swift_port = True                     # 传送那几段写死的等待，看到了就往下走（KiboRouteTask._panel_closes、_leaves_here）
        try:
            with self._watching() as cut:
                route = Route("打群落", self.plan.region, [Waypoint(*by.point.land, scan=False)], replay=True)
                task._transfer(route, self.state, force=True, **({} if getattr(by, "waypoint", by) is None else {"station": by}))
            task._finish_transfer_timing(self.state)
        except LaunchPaused:
            raise
        except (RuntimeError, *TROUBLE) as error:
            if cut:
                return cut[0]
            if _paused(task) or self.loop.held:             # 他按了暂停、停止：别接着去飞
                return PAUSED if _paused(task) else "你按了停止"
            if not isinstance(error, SwitchedAway):         # 他切走了的，不是这个传送点不行
                vars(task).setdefault("_cave_no_port", set()).add(by.point.name)
            return str(error) or "没能传送过去"
        finally:
            vars(task).pop("_swift_port", None)
        if _paused(task) or self.loop.held:                 # 传送到一半按了暂停、停止：落了地一下都不再按
            return PAUSED if _paused(task) else "你按了停止"
        if self.wings().riding() is True and (why := self._hop_off(self.wings(), ())):          # 传送以前骑着的，传送完还骑着（20261229_165959：对着眼前干等四十五秒，后面几处全跟着没打）
            return why
        self.off_at, self.raised = self.clock(), False                  # 落了地，站着；传送一回，镜头又是平常那么低
        if FIRST_UP and self.who and self.along and self._on_field() != self.who:         # 站着换人会甩一招：只在一路看清了没有特殊奇波、带着自己的奇波的时候
            self.task._tap(play.key_for(f"swap{self.who}"), .08)
            self.up, self.swapped_at = (self.who, time.monotonic()), self.clock()          # 传送以前可能正轮着别人扫图：趁跑过去就换好。以前到了跟前才换，站着三秒多（20261229_173646 第 2 场）
        here = self._here()
        way = here and self._on_foot(here, stands)
        low = None if way or here is None or not PORT_RIDE else self._skim_way(here, stands)
        self.record.row(ported=by.point.name, took=round(self.clock() - began, 1), points=len(way or low and low[0] or ()), ride=low is not None)
        if low:
            began, why = self.clock(), self._skim(here, low)
            self.record.row(skim=round(float(low[1][-1]), 1), points=len(low[0]), took=round(self.clock() - began, 1), note=why)
            return why
        return self._run_to(way) if way else "传送过去了，跑不到它们旁边"

    def _skim_way(self, here, stands):
        """从 here 贴着地骑到最近的一只跟前走哪条线：(依次经过的点, 走了几米, 各处脚底至少要多高, 离终点几米就下来)。太近、太远、低处过不去、没有跳得下来的地方的是 None。"""
        goal = min((tuple(at[:2]) for at in stands), key=lambda at: dist(here, at))
        self.no_skim = f"隔着 {dist(here, goal):.0f} 米，{'骑着' if self.state().mounted is True and self.off_at == -math.inf else '飞行快慢没量准' if not self._knows_ride() else '远近不合适'}"
        if self.task.config.get("骑乘方式", "长按空格") != "长按空格":          # 他选了连续跳跃、不骑乘的：不替他按空格
            return None
        if not skim.ON or not SKIM_NEAR_M <= dist(here, goal) <= hunt_plan.SKIM_M or self.state().mounted is True and self.off_at == -math.inf or not self._knows_ride():
            return None
        den = self._den(goal)
        self.no_skim = "一头在洞里，一头在洞外"
        if den is not self._den(here):
            return None
        self.no_skim = f"{here[0]:.0f},{here[1]:.0f} 到 {goal[0]:.0f},{goal[1]:.0f} 低处过不去"
        got = skim.lane(self.data, here, goal, shut=None if den is not None else self.land.shut, avoid=() if den is None else hunt_plan.den_off(self.data, den), most=1.3 * hunt_plan.SKIM_M)
        if got is None:
            return None
        way, along, high = got
        self.no_skim = f"{here[0]:.0f},{here[1]:.0f} 到 {goal[0]:.0f},{goal[1]:.0f} 没有跳得下来的地方"
        for back in (7., 5., 9., 3., 11., 13., 0.):                 # 自己的奇波隔着十几米就打得着，不用落在它脚下
            spot = self._along(here, way, along[-1] - back)
            low = float(np.interp(along[-1] - back, along[sure], high[sure])) if (sure := np.isfinite(high)).any() else self.data.surface.at(*spot) or 0.
            if back < along[-1] and self._drops_at(spot, stands, low + SKIM_HIGH_M):
                return way, along, high, back
        return None

    def _knows_ride(self):
        """知不知道这只坐骑升降多快：这一趟量过，或者上一趟存下来的（多半还是那只）。贴着地骑，差一两米不要紧，飞起来还会再量。"""
        rates = vars(self.task).get("_flight_rates")
        return bool(getattr(rates, "sure", False)) or getattr(rates, "kind", None) is not None and getattr(rates, "level", None) is not None

    @staticmethod
    def _along(start, way, metres):
        """从 start 起沿着 way 走这么多米，到了哪里。"""
        at = start
        for spot in way:
            if (gap := dist(at, spot)) >= metres:
                return tuple(a + (b - a) * metres / max(gap, .01) for a, b in zip(at, spot))
            metres, at = metres - gap, spot
        return at

    @staticmethod
    def _progress(start, way, at, done):
        """人在 at，照线已经走了几米（不往回算）、偏在线的右边几米（左边是负的）。"""
        best, along, a = (math.inf, done, 0.), 0., start
        for b in way:
            gap = dist(a, b)
            if gap > .01 and along + gap >= done - 1.:
                ux, uz = (b[0] - a[0]) / gap, (b[1] - a[1]) / gap
                share = min(gap, max(0., (at[0] - a[0]) * ux + (at[1] - a[1]) * uz))
                off = dist(at, (a[0] + ux * share, a[1] + uz * share))
                if off + .1 * abs(along + share - done) < best[0]:
                    best = off + .1 * abs(along + share - done), along + share, (at[0] - a[0]) * uz - (at[1] - a[1]) * ux
            along, a = along + gap, b
        return max(done, best[1]), best[2]

    def _skim(self, start, low):
        """边跑边召坐骑，贴着地骑过去，到了跟前半空跳下来，和主人一样（12-26 录像：89 米 10 秒）。成了返回空串；没成返回为什么，还骑在半空的，下一程先传送走。
        高度自己记：从脚下的地面算起，按了多久升降照坐骑的快慢推算。差一两米不要紧：蹭着地就滑过去，让东西挡住了升一截再过。"""
        from src.kibo.flight_motion import SUMMON_S, summon_rise
        (way, along, high, back), task, wings, rates = low, self.task, self.wings(), vars(self.task)["_flight_rates"]
        self._put_down()
        task.info_set("进度", "第 {}/{} 处「{}」，贴着地骑过去".format(*self.loop.at, self.loop.spot.name))
        look, when = self._eyed(), self.clock()
        if look is None:
            look, when = self.parted
        if look is None or self.clock() - when > AIM_S:
            return "说不准朝哪边"
        side = lambda at, spot: angle_diff(bearing(*self.data.pixel(*at), *self.data.pixel(*spot)), look)
        need = lambda metres: float(np.interp(metres, along, known))
        known = np.where(np.isfinite(high), high, np.nanmin(high))
        ground, riding = self.data.surface.at(*start), False
        try:
            if abs(off := side(start, way[0])) > 6.:
                wings.turn(off)
                look = (look + off) % 360
            task._hold_forward(True)
            wings.sleep(.25)                                        # 身子转过来、跑起来了再召
            rise = min(12., max(2.2, need(4.) - ground + SKIM_OVER_M))
            for tries in range(2):
                if _paused(task) or self.loop.held:
                    return PAUSED if _paused(task) else "你按了停止"
                # 头上有树枝、脚边有石头的，召不出来：再跑开几步试一回。以前就改成照常飞，多花七八秒（20261229_182142 第 12 处）
                held = task._tap("space", SUMMON_S + rise / SKIM_SUMMON_MPS)
                ride = wings.riding()
                if ride is not True:
                    wings.sleep(SKIM_ASK_S)
                    ride = wings.riding()
                if ride is True or self.state().mounted is True:
                    break
                if tries:
                    return "边跑边召，坐骑没出来"
                wings.sleep(SKIM_AGAIN_S)
            ground = self.data.surface.at(*(self._at() or start)) or ground
            z = ground + max(1., summon_rise(rates.model, held or SUMMON_S + rise / SKIM_SUMMON_MPS))
            riding, self.off_at, self.raised = True, -math.inf, False
            self._swap_up(wings)
            dashed = -math.inf
            done, best, since, turned, jams, lost, looks, eyed_at = 0., math.inf, self.clock(), self.clock(), 0, None, 0, None
            while True:
                if _paused(task) or self.loop.held:
                    return PAUSED if _paused(task) else "你按了停止"
                at, now, looks = self._at(), self.clock(), looks + 1
                self.eyed_s += 0. if at is None or eyed_at is None else min(.8, now - eyed_at)
                eyed_at = None if at is None else now
                if at is None:
                    lost = lost or now
                    if now - lost > LOST_S:
                        return "骑着骑着认不出自己在哪"
                    wings.sleep(SOON_S)
                    continue
                lost = None
                if looks % 3 == 0 and (found := self._near([mark for mark in self._new() if not self._heard(mark, self.passed)])) is not None:
                    self.passed += [found]
                    return "路上看到了特殊奇波"
                done, aside = self._progress(start, way, at, done)
                left = along[-1] - done
                spot = self._along(start, way, done + SKIM_LEAD_M) if left > SKIM_LEAD_M else way[-1]          # 朝线上前面几米的地方骑，偏了就回到线上：以前只朝下一个拐弯骑，偏出两三米，顶在树干上（20261229_173646 第 13 处）
                if left <= back + SKIM_GLIDE_M:
                    break
                if left > SKIM_DASH_M / 3. and now - dashed > SKIM_DASH_S and abs(side(at, spot)) < 15.:          # 冲一下歇几秒，歇好了再冲：以前一程只冲头一下
                    task._tap(play.key_for("dodge"), .08)
                    dashed = now
                if (seen := self._eyed()) is not None:
                    look = seen
                if abs(off := side(at, spot)) > 4. and now - turned > .25:
                    wings.turn(off)
                    look, turned = (look + off) % 360, now
                gone = along[-1] - left
                floor = need(gone + 3.) + SKIM_OVER_M
                if left < best - .8:
                    best, since = left, now
                elif now - since > JAM_S:                            # 让坎、石头挡住了：升一截
                    if (jams := jams + 1) > SKIM_JAMS:
                        return "骑过去的路上让东西挡住了"
                    since = now
                    if jams < SKIM_JAMS:                             # 先往线那边横着让一让，再往另一边，还不行才升一截：树干多高都升不过去
                        task._tap("a" if (aside > 0.) == (jams == 1) else "d", SKIM_ASIDE_S)
                        continue
                    floor = z + 4.
                if z < floor - .3:
                    seconds = min(SKIM_PRESS_S, max(.08, rates.seconds(1, floor - z + .5, True)))
                    z += rates.gain(1, task._tap("space", seconds) or seconds, True)
                elif z > (roof := max(floor, need(gone + 9.), need(gone + 16.)) + SKIM_HIGH_M):
                    seconds = min(SKIM_PRESS_S, max(.08, rates.seconds(-1, z - roof + 3., True)))
                    z += rates.gain(-1, task._tap("ctrl", seconds) or seconds, True)
                else:
                    wings.sleep(SOON_S / 2)
            task._hold_forward(False)
            riding = False
            return self._hop_off(wings, (look,))
        except work.Halted as halt:
            riding = True
            return str(halt)
        finally:
            task._hold_forward(False)
            if riding and not (_paused(task) or self.loop.held or self._hop_off(wings, ())):          # 停在半路：跳下来，站在这里接着跑、接着飞，不用传送走再飞回来（同一处，前后花了七十五秒）
                riding = False
            if riding:
                task._backfill_relocate = True              # 还骑着：下一程先传送走

    def _run_to(self, way):
        """照 way 这几个点跑过去，离最后那个点 CLOSE_IN_M 米就停。跑到了返回空串，没到返回为什么。不挥刀、不锁定；卡住了跳一下、闪一下。
        镜头朝哪边：打完一场的照收手时记的，说不准的先点一下前进、看小地图箭头；跑起来以后照走出去的方向改。"""
        task, wings, key = self.task, self.wings(), play.key_for("dodge")
        self._put_down()
        if self.state().mounted is True and wings.riding() is True and (why := self._hop_off(wings, ())):
            return why
        look, when = self._eyed(), self.clock()
        if look is None:
            look, when = self.parted
        if look is None or self.clock() - when > AIM_S:
            wings.forward(.1)
            wings.sleep(CALM_S / 2)
            look = self.state().heading
        if look is None:
            return "说不准朝哪边"
        k, jams, lost, best, since, turned, dashed, mark = 0, 0, None, math.inf, self.clock(), -math.inf, self.clock(), None
        looks, eyed_at, felt_at = 0, None, -math.inf
        try:
            while True:
                if _paused(task) or self.loop.held:
                    return PAUSED if _paused(task) else "你按了停止"
                at, now, looks = self._at(), self.clock(), looks + 1
                self.eyed_s += 0. if at is None or eyed_at is None else min(.8, now - eyed_at)
                eyed_at = None if at is None else now
                if at is None:
                    lost = lost or now
                    if now - lost > LOST_S:
                        return "跑着跑着认不出自己在哪"
                    wings.sleep(SOON_S)
                    continue
                lost = None
                if looks % 3 == 0 and (found := self._near([mark for mark in self._new() if not self._heard(mark, self.passed)])) is not None:
                    self.passed += [found]
                    return "路上看到了特殊奇波"
                while k < len(way) - 1 and dist(at, way[k]) < PASS_M:
                    k += 1
                left = foot_lane.length(at, way[k:])
                if left <= CLOSE_IN_M:
                    task._hold_forward(False)
                    self._look_high(wings)
                    return ""
                if (seen := self._eyed()) is not None:
                    look = seen
                elif mark is None or now - turned < .5:           # 刚转过，人还没转过来
                    mark = at
                elif dist(mark, at) >= 2.5:
                    look, mark = bearing(*self.data.pixel(*mark), *self.data.pixel(*at)), at
                if left < best - .8:
                    best, since = left, now
                elif now - since > JAM_S:
                    if (jams := jams + 1) > JAMS:
                        return "跑过去的路上让东西卡住了"
                    task._tap("space" if jams == 1 else "a" if jams == 2 else "d", .1 if jams == 1 else .6)
                    since = now
                off = angle_diff(bearing(*self.data.pixel(*at), *self.data.pixel(*way[k])), look)
                if abs(off) > 6. and now - turned > .25:
                    wings.turn(off)
                    look, turned, mark = (look + off) % 360, self.clock(), None
                task._hold_forward(True)
                if abs(off) < 20. and left > CLOSE_IN_M + 5. and now - dashed > .9:
                    task._tap(key, .05)
                    dashed = self.clock()
                if self._doze(wings, SOON_S, now - felt_at >= FEEL_S):
                    return STRUCK
                felt_at = now if now - felt_at >= FEEL_S else felt_at
        finally:
            task._hold_forward(False)
            self.stood, self.aim, self.aim_at, self.off_at = self._at(), look, self.clock(), self.clock()

    def _eyed(self):
        """没在打的时候镜头朝哪边：小地图上量出来的，刚转完、还没新画面的加上刚转的。量不出来是 None。"""
        direction = getattr(self.nav, "direction", None)
        return direction.glance(self.nav.clock(), self.state()) if isinstance(direction, MotionDirection) else None

    def _near_side(self, place, stands):
        """这一处的落点，换到来的这一侧去：从哪里飞过来（传送的，从传送点），就落在那一边，一下来身子正朝着它们。那一侧没有一样平的，照原来挑好的那个。洞里的不换：从走廊飞过来，落点照洞那张表。"""
        if self._roof(stands[0]) < math.inf or self._den(place) is not None:
            return place
        here = self._at()
        come = here if here is not None and self._direct(place) else min(self.land.ports or [(p.x, p.z) for p in self.data.places], key=lambda at: dist(place, at), default=None)
        if come is None:
            return place
        spot, rough = hunt_plan.landing(self.data, stands, shut=self.land.shut, others=self.land.crowd, come=come, near=self.ring[0])
        return spot if spot is not None and rough <= hunt_plan.FLAT_M + .5 else place

    def _strolls(self, here, stands):
        """就地开打、一边打一边走过去就行，不用另外赶路。排计划时问的是同一个（hunt_plan.stroll）。
        隔着 STROLL_NEAR_M 米以上的不算：打法一看离站位过了 LEASH_M 米，当场就说「离它们太远了」整处不打（20261230_022827 第 15 场，隔着 56 米）。那么远的跑过去、骑过去。"""
        return min((dist(here, at[:2]) for at in stands), default=math.inf) <= STROLL_NEAR_M and hunt_plan.stroll(self.data, here, stands, self.land.shut, self.land.others, BESIDE_M) > 0.

    def _retreat(self):
        if self.state().mounted is True and not self._afoot() and self.wings().riding() is not False:       # 定位会慢几秒，提示写着没骑就照跑
            return Result(True)                     # 骑着就没有人在追
        if self.along and self.loop.phase == "leave" and not self.loop.run["special"] and (self.loop._after or ("",))[0] in ("skip", "done", "high"):          # 来路看清了、带着自己的奇波：旁边都是普通的，还追着也照样骑上就走，不用先跑开、传送走
            return Result(True)
        if not self._loyal() or self.loop.run["special"]:          # 星云伊欧不会自己去打，不用收
            self._stow_pet()                        # 收不回来也照样跑开
        if self.quick is None and (why := self._take_up()):
            return Result(False, HANDS, why)
        most, special = self._run_s(), bool(self.loop.run["special"]) if self._fends else False
        if self._fends:
            self.fight.bites = SHY_BITES if special else RUN_BITES
        began, start = self.clock(), self._at()
        gone, seen = most > play.CALM_S and self.fight.retreat(most), self.fight.lookout.sure
        faint = seen and self.fight.faint
        if seen and self._fends:
            self._mark_run(began, start)
        if gone:
            return Result(True, seen=seen, faint=faint)
        if why := self.quick.stopped():             # 跑到一半手被收走了：付费的字、游戏不在最前面。不是跑不开
            self._not_away()
            return Result(False, HANDS, why, seen, faint)
        if self.fight.pinned == "bitten":           # 跑着还在挨咬：不接着跑。普通的回头打，旁边有特殊奇波的由流程传送走
            return Result(False, CHASED if special or seen else HIT, seen=seen, faint=faint)
        return Result(False, self.fight.pinned if most > play.CALM_S else "unsure", seen=seen, faint=faint)

    def _run_s(self):
        """跑开最多跑几秒。洞里往镜头那边跑，会不会跑到首领跟前说不准：按离它的圈还有几米算，不够甩开的干脆不跑，由流程传送走。"""
        if (here := self._at()) is None:                       # 认不出在哪：要打的那一处在洞里就当在洞里
            return 0. if self.loop is not None and self.loop.spot.den else RUN_S
        cave = self._den(here)
        return RUN_S if cave is None or not cave.boss else min(RUN_S, max(0., dist(self.data.pixel(*here), cave.boss) * cave.scale - cave.boss_m) / RUN_MPS)

    def _escape(self, place):
        """跑不开，或者说不准甩开没有：先传送，再飞到那里上空，骑着停住。打着的时候大地图照样打得开、传得走（12-19 实机，首领战里两回）。
        传走了、没飞到的也算走成了。"""
        self._put_down()
        self.stop_key = None                        # 接着去的那一程不是从上一处出发的，花的时间不记
        self.task._hold_forward(False)
        before, self.task._backfill_relocate = self._at(), True
        why = self._fly(place, "先离开这里")
        here = self._at()
        away = not why or self.state().mounted is True and not self._afoot() and self.wings().riding() is not False or before and here and dist(before, here) > LEASH_M
        return Result(bool(away), note=why)

    def _heal(self, place):
        """血少了：传送到离 place 最近的传送点，落了地就站着。用一次传送点血就满（2026-12-31，四回旧记录），不用等人来补。打着的时候大地图照样打得开、传得走。
        首领图标不用：没量过它回不回血。"""
        from src.kibo.route import Route
        from src.kibo.teleport import BOSS_PORTS
        task, began = self.task, self.clock()
        bosses = [self.data.world(*port.land) for port in BOSS_PORTS.get(self.plan.region, ()) if port.name in PORTS]
        points = [at for at in self.land.ports if all(dist(at, boss) > 1. for boss in bosses)] or [(p.x, p.z) for p in self.data.places]
        self._put_down()
        self.stop_key = None                        # 接着去的那一程不是从上一处出发的，花的时间不记
        task._hold_forward(False)
        if not points:
            return Result(False, note="这张图上没有认得的传送点")
        at = min(points, key=lambda at: dist(place, at))
        task.info_set("进度", "血不多了，先传送到传送点回血")
        try:
            with self._watching() as cut:
                task._transfer(Route("打群落", self.plan.region, [Waypoint(*self.data.pixel(*at), scan=False)], replay=True), self.state, force=True)
            task._finish_transfer_timing(self.state)
        except LaunchPaused:
            raise
        except (RuntimeError, *TROUBLE) as error:
            return Result(False, note=cut[0] if cut else PAUSED if _paused(task) else str(error) or "没能传送过去")
        if self.wings().riding() is True and (why := self._hop_off(self.wings(), ())):          # 骑着的看不到血
            return Result(False, note=why)
        self._landed()
        self.record.row(healed_at=[round(v) for v in at], took=round(self.clock() - began, 1))
        return Result(True)

    def _landed(self):
        """传送过、复苏过，人站在传送点上：先前记着的方向、挨的打、路上看清过没有，都不作数了。"""
        self.off_at, self.raised, self.aim = self.clock(), False, None
        self.cleared, self.scouted, self.hot_at = (-math.inf, None), False, -math.inf
        self.task._backfill_relocate = False        # 刚传送过，下一程不用再传一回
        if self.blows is not None:
            self.blows.calm(self.clock())

    def _revive(self):
        """全队倒下了：点那一屏上的「复苏」，回到大世界。该不该点由走路那一套看（pages.stand_up），一回里最多点两下。不经过 _to_world：那里会先去关换编队的页面，按 Esc。"""
        self._put_down()
        self.stop_key = None
        try:
            work.go(self.hands, (*WORLD, "battle", "boss_battle"))
        except work.Halted as halt:
            if halt.scene != "defeated":                    # 助手断了、按了暂停：说不准站没站起来，流程再看一眼
                raise
            return Result(False, FIRM, str(halt))
        self.last_on, self.along, self.along_at = ("", -math.inf), False, -math.inf          # 站到最近的传送点去了，等它重新认；自己的奇波还在不在外面，也重新看
        self._landed()
        return Result(True)

    def _locate(self):
        """大地图上不标远处的特殊奇波（special-kibo.md），所以拿定位线程今天标过的，去掉已经告诉过流程的。"""
        if why := self._sidelong(None):             # 站在上一处、刚要动身就看到一个方向的：先分清远近，别当场叫他
            return Result(False, HIT if why == STRUCK else None, why)
        new = [mark for mark in self._today() if not self._heard(mark)]
        return Result(True, [(mark["x"], mark["z"]) for mark in new], "" if new or not self._beyond_now() else BEYOND)

    def _beyond_now(self):
        """要处理的这一只只露过方向，而这几秒里小地图边上看到的全证明在很远的地方：说的就是它，眼前没有。"""
        special = self.loop.run["special"] if self.far is not None and self.sights is not None else None
        if not special or not special.get("brink") or not special.get("guess"):
            return False
        now = self.far.clock()
        rows = [(now - ago, sure, [one for one in edges if len(one) < 6 or one[5] not in FLOATS]) for ago, sure, edges in self.sights() if ago <= LEFT_S / 2]
        return bool(rows) and bool(rows[-1][2]) and all(not sure and self.far.all_far(icons, at) for at, sure, icons in rows)

    def _throw(self, kind, place):
        """把眼前这一只从认准抓到底，退回大世界才回来。value 是 capture_hands.Outcome 的每一样，由流程自己看。"""
        from src.kibo import kicked
        from src.tasks import capture_hands
        try:
            end = capture_hands.for_hunt(self, self.purse, kind, place)
        except (*ENOUGH, work.Away):                # 号被退出来了也是 Halted：整趟停下，不问他。拿起快手以前切走的：一个键都没按过，等他回来重来
            raise
        except work.Halted as halt:                 # 拿不起快手之类：一个键都没按过
            return Result(False, "untouched", str(halt))
        end, away, gone = self._home_again(end)
        if _paused(self.task):                      # 界面上的「暂停」停的是任务，流程还不知道：替它记上，继续以后接着抓这一只
            self.loop.pause()
        if end.how in ("caught", "gone"):
            self._tell_mark(place, end.how, end.why or "软件用星结卡抓过它。")
        over = gone or not self.task.enabled or kicked.held() is not None
        slim, kept = any(words in end.why for words in (capture_plan.NOT_WORTH, capture_plan.TOO_STRONG)), self._kept_one(end)          # 换一档再抓也许行的：把握太小、等级太高；高的这一档用完了，还留着一张
        why = f"{end.why[:end.why.index(capture_plan.ALL_USED)]}这一档用掉的卡到数了，留了一张到低的那一档用。" if kept else end.why
        return Result(True, {**asdict(end), "why": why, "over": over, **({"away": True} if away else {}), "poor": end.how == "left" and not end.unsure and (slim or kept)}, why)          # 点了停止的、号被退出来的，也先把账交回去：用掉几张、抓到没有都在里面。下一眼就整趟停下

    def _home_again(self, end):
        """抓到一半他切走了：等他回来，自己退出星结界面。用掉几张都在 end 里，这里出什么事都要还回去，账不能丢。
        返回 (end, 是不是瞄着的时候切走的, 等到一半整趟停了)。退不出来的照旧请他弄；有卡说不清的不碰；停在新奇波的介绍页上的也不碰，那里点空白，页面要是刚好关了就是投卡。"""
        strayed = getattr(self.hands, "strayed", lambda: False)()
        if end.unsure or end.page or not (strayed or work.AWAY in end.why):
            return end, False, False
        for _ in range(1 + AGAIN):
            try:
                self._front_again()
                self._to_world()
                return replace(end, back=True, stuck=""), end.how == "left", False
            except ENOUGH:                          # 满 3 分钟没回来、点了停止：下一眼整趟停下，先把账交回去
                return end, False, True
            except work.Away:
                continue
            except (work.Halted, *TROUBLE):         # 又按了暂停，或者走不回去
                break
        return end, False, False

    def _lend(self, purse):
        """卡包每投一张都现问一遍设置：换成先过 _card_rules。"""
        if purse is not None:
            self.plain, purse.rules = purse.rules, self._card_rules
        return purse

    def _card_rules(self):
        """用卡的设置。先调高了、还能调回来的那一档，门槛抬到 HIGH_LEAST，这一只最多用几张也少算一张，留给低的那一档（本来就只许一张的照用）。只会更紧，不会多投。"""
        rules = self.plain()
        if not self.sparing or self.loop is None or not self.loop.eases:
            return rules
        each = min(self.purse.offer.each, rules.each)
        return replace(rules, least=max(rules.least, HIGH_LEAST), each=each - (each > 1))

    def _kept_one(self, end):
        """高的这一档说张数用完了，照用户的设置却还能再用：就是留着的那一张。"""
        if capture_plan.ALL_USED not in end.why or not self.loop.eases:
            return False
        self.sparing = False
        try:
            return self.purse.left(self.loop.run["special"].get("target") or "", whole=True)[0] > 0
        finally:
            self.sparing = True

    def over(self, target, place):
        """用户自己把它抓到了：用卡的账上，同一处以后再出来的从头数；它那条标记也写明。没用过卡的 target 空着，不知道在哪的 place 是空的。"""
        self._tell_mark(place, "caught")
        if self.purse is not None and target:
            self.purse.over(target)

    def _tell_mark(self, place, how, text=""):
        """世界米 place 那里的一只怎么样了，写在它的标记上，「发现」里就看得到。text 空着是用户说的。15 米和 capture_hands.for_hunt 认同一只的一样。"""
        try:
            far, id = min(((dist((mark["x"], mark["z"]), place), mark["id"]) for mark in self._today()), default=(math.inf, "")) if place else (math.inf, "")
            if far <= 15.:
                self.marks.note_catch(id, how, text) if text else self.marks.say(id, how)
        except TROUBLE:                             # 存档一时写不进去，账和流程照走
            logger.warning("这一只怎么样了，没记到标记上", exc_info=True)

    def weigh(self, high):
        """调到第 high 档再抓，把握还够不够，加上两边的好处坏处一句话。缺资料就当不够，也没有话。"""
        from src.kibo.channel import knowledge
        try:
            spot = min(self.plan.spots, key=lambda spot: dist(spot.where, self.loop.run["special"]["place"]))        # 它是在哪一群旁边冒出来的
            code = next((code for code, _ in spot.members if code in self.order.kinds), "")
            only, vague = self.purse.named(code, catch_skips.could_be(self.loop.run["special"].get("kind"))) if self.purse is not None else ("", "")
            if vague:                               # 该用他指定的哪种卡还说不准，算不出把握
                return False, ""
            tiers = (knowledge.world_tier(self.plan.region, 0, spot.site).get("data") or {}).get("tiers") or ()
            return capture_plan.weigh(capture_plan.load(), code, tiers, self.plan.region, capture_plan.rules(self.task.config), self.loop.tier, high, only=only)
        except Exception:                           # 只是一句好处坏处，算不出来就不调高
            logger.warning("算不出调高以后好不好抓", exc_info=True)
            return False, ""

    def _reconnect(self):
        """游戏没了、掉线了：跑图自己有一套重开的办法，次数也由它管。"""
        if vars(self.task).get("_child") is None:       # 替他重新进游戏的那条路全靠后台桌面里的助手
            raise LaunchPaused("游戏掉线了。请重新进到大世界，再点开始。")
        self.last_on = "", -math.inf
        if not self.task._recover_game("这一处"):
            self.task._restore_game()
        return Result(True)

    def _to_world(self):
        if getattr(vars(self).get("order"), "dress", False):         # 换编队换到一半切走的，可能停在里头第三层：先退出来。跑图抓捕的端口没有单子
            with suppress(outfit.Astray):
                self._wardrobe(self._let_finish).leave()
        work.go(self.hands, (*WORLD, "battle", "boss_battle"))      # 走不到会抛 Halted，写着请用户做什么。还在打也算回来了
        return Result(True)

    def _home(self):
        """没认出是什么画面。先转一下镜头再看：站在一片白花跟前，右边那几行字和背景一个颜色，认不出来，人其实就在大世界。
        只开关菜单的，回来还是那个角度，又认不出来，来回两分钟（20261229_185650 第 13 处打完）。"""
        for way in GLARE_TURNS:
            if getattr(self.hands, "strayed", lambda: False)():          # 自己的桌面上他切走了：鼠标是他的，不转
                break
            try:
                self.wings().turn(way)
                self.wings().sleep(GLARE_S)
                frame = self.hands.picture()
                if frame is not None and self.senses.scene(self.hands, frame) == "world" and not getattr(self.hands, "strayed", lambda: False)():
                    return Result(True)
            except TROUBLE:
                break
        return self._to_world()

    _dismiss = _to_world

    # ---- 飞和落 ----

    def _den(self, at):
        """这里是哪个飞得进去的洞里面，不是是 None。不去洞里的那几样（跑图路上去抓的）永远是 None。"""
        return hunt_plan.den_of(self.data, *at[:2]) if self.dens and at is not None else None

    def _roof(self, at):
        """落下来头顶要空出多高：洞里够走廊那么高就行。"""
        return hunt_plan.DEN_ROOM_M if self._den(at) is not None else math.inf

    def _fly(self, place, label):
        """飞到落点旁边。洞里的照走廊飞进去、飞出来（cave_hands），别的照直飞、或者先传送。没飞到返回为什么。"""
        into, here = self._den(place), self._at()
        inside = None if vars(self.task).get("_backfill_relocate") else self._den(here)
        if into is None and inside is None:
            return self._soar(place, label)
        from src.tasks import cave_hands
        task, goal, why = self.task, self.data.pixel(*place), ""
        self._feet_first()
        self._ground_here()

        def outside(door):
            if (why := self._soar(self.data.world(door.x, door.y), f"{label}，先到{into.name}口外")) in STOPS:
                raise RuntimeError(why)                  # 不是没飞到，别换一种进法再来
            return why
        if into is None:
            port, k = self._nearest_port(place), inside.nearest(*self.data.pixel(*here))
            if port is None or not ON_FOOT and cave_hands.out(inside, k, goal)[0] <= self.plan.pace.station_s + dist(port, place) / self.plan.pace.fly_mps:
                why = self._in_den(label, lambda: cave_hands.go_out(task, self.nav, self.state, inside, goal))
            else:
                task._backfill_relocate = True          # 传送走更快：站在洞里照样开得了大地图
            return why if why in STOPS else self._soar(place, label)
        straight = here is not None and self._direct(self.data.world(*into.nodes[into.mouths[0]][:2]))
        return self._in_den(label, lambda: cave_hands.go_in(task, self.nav, self.state, into, into.nearest(*goal), outside,
                                                            here=self.data.pixel(*here) if straight else None))

    def _in_den(self, label, go):
        """在洞里飞的那一段：和飞在外面一样，一边飞一边看有没有特殊奇波、用户叫停没有。"""
        self.task.info_set("进度", label)
        task, t, since = self.task, self.record.t(), self.clock() - self.blow_at
        self.off_at, task._face_first = -math.inf, True
        try:
            with self._watching() as cut:
                why = go()
        finally:
            vars(task).pop("_face_first", None)
        why = cut[0] if cut else why
        self.record.row(t=t, den=label, left_after=round(since, 1) if since < 3600. else None, ok=not why, note=why)
        if why in STOPS:
            task._backfill_relocate = why == PAUSED
        return why

    def _nearest_port(self, place):
        return min(self.land.ports or [(p.x, p.z) for p in self.data.places], key=lambda at: dist(place, at), default=None)

    def _soar(self, place, label):
        """在外面飞到落点上空。没飞到返回为什么。"""
        task = self.task
        self._feet_first()
        self._ground_here()
        vars(task).pop("_backfill_blocked", None)   # 补飞受阻过的地方那一套不再去。这里同一处要来很多回，每回都重新试
        t, since = self.record.t(), self.clock() - self.blow_at
        task._face_first = (at := self._here()) is None or hunt_plan.flat(self.data, at)       # 打的时候、传送以后，镜头和身子都不在一个方向。坐骑一出来朝的是身子那边，小地图箭头也是，起飞前照它转向会兜个大弯（12-23 实机，最多白飞四十多米）：召之前先对齐
        way, direct = self._way(place)
        direct = direct and not vars(task).get("_backfill_relocate")          # 说死了先传送的，从这里起飞要升多高就不算数了
        if direct:
            first = way[0] if isinstance(way, list) else way
            goal = self.data.world(first.x, first.y)                    # 中间有拐弯的，先往拐弯那里去
            stuck = self.no_ride is not None and task._face_first and at is not None and (any(dist(at, spot) <= NO_RIDE_M for spot in self.no_ride) or self._walled(at))    # 上回在这里没召出来，或者贴着石头、树
            if not (stuck and self._step_aside(goal, face=True)):
                self._spring(goal)
            if TURN_FIRST and self.no_ride is not None and task._face_first and at is not None and "_step_aside" not in vars(task):
                self._look_there(at, goal)
            if task._face_first and self.no_ride is not None:         # 召的时候身子会先转到镜头那边，才知道往哪边挪；站在崖边的不挪
                task._step_aside = partial(self._step_aside, goal)
        self.off_at, self.raised = -math.inf, False                     # 这就骑上去了，不能再当站着；骑上去镜头会放平
        task._scan_last = self._scan_last(place)
        if self.to_fight:
            task._swift_port = True
            task._kibo_along = self.along or self._loyal()          # 带着自己的奇波飞，不用收：去打一群的才带。去特殊奇波跟前的先收好，起飞也还是老样子，连这个名字都不设
        by = None if direct else self._boss_port(place)
        task._by_station = by
        with self._watching() as cut:
            try:
                ok, why = self.fly(self.plan.region, way, label, direct)
            except LaunchPaused as hold:
                if "饱腹" not in str(hold) and "召唤坐骑都没成功" not in str(hold):
                    raise
                ok, why = False, str(hold)
                if "饱腹" not in why and self._sure_hit():          # 打着的时候坐骑本来就召不出来：先还手，不是整趟停
                    why = STRUCK
                else:
                    self.loop.call_off(f"{hold}，请先喂一下坐骑" if "饱腹" in why else why.rstrip("。"))        # 手还能用：好好收尾，把档位调回去
            except BackfillEnd as end:
                if "风险" in str(end) or "付费" in str(end) and not self._outdoors():
                    raise                           # 真的不能再动手了
                if "付费" in str(end):               # 再飞也是一样，别一处处白试
                    self.loop.call_off("左边追踪的任务或者聊天里有「购买」「星石」这类字，起飞前的检查当成了付费画面，飞不了。请先换一个追踪的任务")
                # 跑图设置里选了「记录并停止」的，看到特殊奇波会喊停；连着传送失败、有一眼认不出字，也喊停。这里都只当这一程没飞成
                ok, why = False, str(end).split("，")[0]
                cut += ["路上看到了特殊奇波"] if self._near(self._new()) is not None else []
                task._run_summary.cancelled, task._transfer_failures = None, 0     # 记号留着的话，以后松开前进时就不会取消自动往前跑
            finally:
                for name in ("_face_first", "_summon_to", "_step_aside", "_by_station", "_kibo_along", "_scan_last", "_swift_port"):         # 这一程没召坐骑的，别留给下一次
                    vars(task).pop(name, None)
        if by is not None and not ok and not cut and self.state().mounted is not True:         # 首领图标点不开（还没打过它）：以后不从它那里走
            self.land = replace(self.land, ports=tuple(at for at in self.land.ports if dist(at, self.data.world(*by.point.land)) > 1.))
        if not ok and not cut and why != STRUCK and self.loop.phase != "clean" and self._sure_hit():          # 没飞成，是有谁在打：先还手，不算这一处去不了
            why = STRUCK
        self.record.row(t=t, left_after=round(since, 1) if since < 3600. else None, ok=ok, note="" if ok else why)      # 打完多快就能召坐骑，要靠这些记录定
        if cut:
            task._backfill_relocate = cut[0] == PAUSED      # 自己掉头的不是卡住了。暂停的先传送：停着的时候用户可能自己飞走了
        return "" if ok else cut[0] if cut else why

    def _scan_last(self, place):
        """飞着的时候轮着换人扫图，这一下该按几号：离落点近了就按要上场的那一位，之后不再换（返回 None）。
        以前刚轮着换成别人就落了地，接着再按她的号游戏不收，落了地要站着等两三秒，最久八秒（12-29 实机，一圈里三四场）。"""
        done = False

        def key(sample, usual):
            nonlocal done
            if not FIRST_UP or not self.who or not self.to_fight or not sample.located or dist(self.data.world(sample.x, sample.y), place[:2]) > SCAN_LAST_M:
                return None if done else usual
            done, was = True, done
            return None if was else play.key_for(f"swap{self.who}")
        return key

    def _look_there(self, at, goal):
        """站着先把镜头转向要去的那边：起飞以后才转的，要兜个大弯。说不准镜头朝哪的不转，起飞以后照旧由导航转。"""
        look, when = self.parted
        look = seen if (seen := self._eyed()) is not None else look if self.clock() - when < AIM_S else None
        if look is None or abs(way := angle_diff(bearing(*self.data.pixel(*at), *self.data.pixel(*goal)), look)) < 15.:
            return
        self.record.row(look_there=round(way), looked=round(look))
        wings = self.wings()
        wings.turn(way)
        wings.sleep(TURN_S)

    def _feet_first(self):
        """人在地上，定位那边却说骑着：等它改口，不然不召坐骑、不记脚下，在地上按着空格乱跑（12-23 实机，14 秒）。"""
        wings = self.wings()
        if self.state().mounted is not False and wings.riding() is False:
            for _ in range(round(LATE_S / SETTLE_S)):
                wings.sleep(SETTLE_S)
                if self.state().mounted is False:
                    break

    def _ground_here(self):
        """站在地上，不管刚才走了多远：高度从脚下的地面算起。"""
        here = self.state()
        if here.located and self._afoot():
            on_foot = SimpleNamespace(region=here.region, located=True, x=here.x, y=here.y, mounted=False)      # 刚下来的时候定位那边还说骑着
            self.task._mark_teleport_ground(on_foot, scan=False)

    def _walled(self, at):
        """站的地方四周挡着多少：两米半一圈，比脚下高出一米多的石头、墙、树干。"""
        foot, solids = self.data.surface.at(*at), self.data.solids
        if foot is None:
            return False
        ring = [(at[0] + 2.5 * math.sin(k * math.pi / 8), at[1] + 2.5 * math.cos(k * math.pi / 8)) for k in range(16)]
        blocked = lambda x, z: (high := self.data.surface.at(x, z)) is not None and high - foot > 1.2 or solids is not None and any(top > foot + 1.2 and low < foot + 6. for low, top in solids.intervals(x, z))
        return sum(blocked(*spot) for spot in ring) >= WALLED

    def _step_aside(self, goal, face=False):
        """召不出坐骑（贴着树、石头）：挪开几步，好再召一回（KiboRouteTask._beside）。真挪开了返回真，要飞去 goal 的那一下空格也重新算好。
        先往落地时站过的那边挪。只走得过去、平、头顶和四周两米没有东西的才去，最多试两个方向。不挥刀。
        face：还没召过，身子朝哪边说不准，先点一下前进对齐；召过的不用，召之前刚点过。"""
        wings, here, tries = self.wings(), self._here(), 0
        if here is None or wings.riding():
            return False
        if face:
            wings.forward(.1)
            wings.sleep(CALM_S)
        else:
            self.no_ride.append(here)
        back = None if self.stood is None or dist(self.stood, here) < 1. else bearing(*self.data.pixel(*here), *self.data.pixel(*self.stood[:2]))
        ways = sorted(range(0, 360, 45), key=lambda way: 0. if back is None else abs(angle_diff(way, back)))
        for far, way in ((far, way) for far in (ASIDE_M, ASIDE_M - 1.) for way in ways):
            there = here[0] + far * math.sin(math.radians(way)), here[1] + far * math.cos(math.radians(way))
            if not (hunt_plan._walkable(self.data, here, there, self.land.shut) and hunt_plan.flat(self.data, there) and hunt_plan._open(self.data, there, ())):
                continue
            if tries == 2 or (heading := self.state().heading) is None:
                break
            tries += 1
            wings.turn(angle_diff(way, heading))
            wings.sleep(TURN_S)
            wings.forward(ASIDE_S * far / ASIDE_M)
            wings.sleep(CALM_S)
            if (now := self._here()) is not None and dist(now, here) >= MOVED_M:
                self.record.row(aside=[round(b - a, 1) for a, b in zip(here, now)], tries=tries)
                self._ground_here()
                self._spring(goal)
                return True
        self.record.row(aside=None, tries=tries)
        return False

    def _spring(self, place):
        """站在地上，要直接飞过去：算好召坐骑这一下空格要按多久。坐骑出来以后接着按就一直升，不用松开、放平、再起飞一次。
        头顶有东西的、还没认出是哪一类坐骑的，照老办法来。"""
        here, ground, rates = self._here(), self.land.ground, vars(self.task).get("_flight_rates")
        low = ground and here and ground.data.surface.at(*here)
        if low is None or not getattr(rates, "sure", False) or ground._ledges(*here, low + TALL_M):
            return
        self.task._summon_to = min(HIGH_M, hunt_plan.rise(ground, here, place) + SPARE_M)

    def _outdoors(self):
        """人就在大世界里，没有开着付费画面。起飞前的检查只看整屏有没有那些字，分不出是任务栏里的。"""
        frame = self.task._new_frame(.6)
        return frame is not None and self.senses.scene(self.hands, frame) == "world"

    def _way(self, place):
        """(飞的那边要的航点, 是不是从这里直接飞)。"""
        return Waypoint(*self.data.pixel(*place), mount=True), self._direct(place)

    def _direct(self, place):
        """从这里直接飞，还是先传送：哪样快选哪样。认不出位置、看不出骑没骑的先传送，落地以后重新定高度。"""
        here, pace = self._at(), self.plan.pace
        if here is None or self.state().mounted is None and not self._afoot():
            return False
        port = self._nearest_port(place)
        far = lambda a: dist(a, place) / pace.fly_mps + (hunt_plan.climb(self.land.ground, a, place) if self.land.ground else 0.)         # 四面高树的地方，直着飞也要先升八十米再降下来
        return port is None or far(here) <= pace.station_s + far(port)

    def _boss_port(self, place):
        """离落点最近的传送点正好是首领图标的，点它传送：交给 KiboRouteTask._backfill_point。不是的是 None，由它自己挑。"""
        from src.kibo.teleport import BOSS_PORTS
        at = self._nearest_port(place)
        port = next((port for port in BOSS_PORTS.get(self.plan.region, ()) if port.name in PORTS and at is not None and dist(at, self.data.world(*port.land)) < 1.), None)
        return port and SimpleNamespace(point=port, waypoint=Waypoint(*port.land), scan=False)

    @contextmanager
    def _watching(self):
        """飞着的时候流程停在原地，导航每一拍替它看两样：用户叫停没有、有没有新冒出来的特殊奇波。有就打断这一程。"""
        base, cut = self.nav.observe, []

        def observe(*args, **kwargs):
            self.task._stall.beat()
            found = self._near([mark for mark in self._new() if not self._heard(mark, self.passed)])
            why = PAUSED if _paused(self.task) else "你按了停止" if self.loop.held else "路上看到了特殊奇波" if found is not None else ""
            if why := why or ("正在收尾" if self.loop.phase == "clean" else ""):         # 收尾只为离开原地：传走了、骑上去就停，不往下一处飞，那边又会出奇波
                self.passed += [found] if found is not None else []
                cut[:] = [why]
                raise RuntimeError(why)
            return base(*args, **kwargs)
        self.nav.observe = observe
        try:
            yield cut
        finally:
            self.nav.observe = base

    def _wings(self):
        from src.tasks.KiboRouteTask import _EggHands
        hands = _EggHands(self.task, self.nav, self.state, self.plan.region)
        hands.brisk = self.no_ride is not None      # 只有打群落的下坐骑少看几眼、多补一下
        return hands

    def _land(self, place, stands=()):
        """停到落点上空，降到离地两三米，下坐骑，站稳。没落成返回为什么。stands 是这几只站在哪：旁边别的地方也能落的话就地落。
        镜头不在这里转：一下坐骑，它就甩回身子背后，这时候转的多半没转成（12-23 实机，16 回里 9 回）。开打的头一步再转（`play.Play._toward`）。"""
        task, wings = self.task, self.wings()
        task._in_navigation, task._exact_region = True, self.plan.region
        try:
            if DROP and stands and self.to_fight:
                self._swap_up(wings)                # 早点换：等要下坐骑了才换，下坐骑那一下就收不到
            soft = DROP and stands and self.to_fight and self._soft(wings, place, stands)          # 去特殊奇波跟前的照旧落在挑好的地方：跳下去可能正落在它脚边
            if not soft:
                if not (landed := self._over(wings, place, stands)):
                    self._lower(wings, landed is None)
            return self._hop_off(wings, soft)
        except work.Halted as halt:
            task._backfill_relocate = True          # 还骑着，停在半路：下一程先传送走
            return str(halt)
        finally:
            task._in_navigation, task._exact_region = False, None

    def _hop_off(self, wings, soft, going=None):
        """下坐骑，站稳。没下来返回为什么。soft：从半空跳下来的，(镜头朝哪边,)；空的是已经压到地面了。going 是每一步之前问的：收尾时已经点过一回停止了，照样得下来。"""
        task = self.task
        self._swap_up(wings)                        # 头一下可能刚轮着换过人，没按进去
        if (rest := SWAP_S - (self.clock() - self.swapped_at)) > 0.:
            wings.sleep(rest)
        wings.dismount(going or self._go_on)
        task._in_navigation, task._exact_region = False, None
        if wings.mounted() is not False:            # 看眼前的按键提示。定位那边报的骑没骑会慢好几秒，已经下来了也当没下来，又去传送、召唤
            task._backfill_relocate = True
            wings.still("hunt_下不了坐骑")
            return "下不了坐骑"
        self.off_at, before = self.clock(), None
        self._look_high(wings)
        if soft:                                    # 正往下落：边落边看，不等站稳。镜头就是飞过来那个方向
            self.stood, self.aim, self.aim_at = self._here(), soft[0], self.clock()
            return ""
        if SOON and self._still(wings, 2 * LOST * SETTLE_S):
            self.stood, self.aim = self._here(), None
            return ""
        for _ in range(2 * LOST):                   # 从两三米高落下去，再等定位跟上
            wings.sleep(SETTLE_S)
            here = self._here()
            if here is not None and before is not None and dist(here, before) <= .7:         # 定位一跳就是两个像素，半米多
                break
            before = here
        self.stood, self.aim = here, None
        return ""

    def _look_high(self, wings):
        """要打的，镜头抬高一回：下了坐骑、传送过来以后镜头又是平常那么低。已经抬过、没再骑过的不再抬。"""
        if LIFT_DEG and self.to_fight and not self.raised:
            wings.look_up(LIFT_DEG)
            self.raised = True

    def _soft(self, wings, place, stands):
        """就在这里下坐骑、直接落下去行不行：已经在它们旁边了，脚下和再往前滑一小段的地方都平、都没有水、头顶都空着。行的返回 (镜头朝哪边,)，不行是空的。
        停早了、底下不行的，朝落点再飞一小段：中间没有比现在还高的东西才去。"""
        yaw, last = wings.yaw(), None
        for tries in range(HOPS + 1):
            self._go_on()
            if (at := wings.where()) is None or yaw is None:
                return ()
            here, z = self.data.world(*at), wings.height()
            if last is not None and dist(last, here) >= 2.5:                    # 走出去的方向就是镜头的方向，比小地图箭头准
                yaw = bearing(*self.data.pixel(*last), *at)
            gap, way = dist(here, place), (math.sin(math.radians(yaw)), math.cos(math.radians(yaw)))
            slid = tuple(a + b * (DRIFT_M if last is None else DROP_NEAR_M) for a, b in zip(here, way))
            near = gap <= DROP_M or min(dist(slid, one[:2]) for one in stands) <= DROP_FAR_M
            good = near and self._drops_at(here, stands, z)
            ok, halted = good and self._drops_at(slid, stands, z), False
            if good and not ok:                         # 正下方行、再往前滑就不行了：停稳了直着落下去
                self._still(wings, HALT_S)
                here = self.data.world(*at) if (at := wings.where()) is not None else here
                ok = halted = at is not None and self._drops_at(here, stands, z)
            wings.note(drop=ok, drop_at=[round(v, 1) for v in here], drop_gap=round(gap, 1), drop_high=z and round(z - (self.data.surface.at(*here) or 0.), 1), drop_halted=halted)
            if ok:
                return (yaw,)
            if at is None:
                return ()
            if tries == HOPS or gap > HOP_M or z is None or not self._over_it(here, place, z):
                return ()
            if abs(side := angle_diff(bearing(*at, *self.data.pixel(*place)), yaw)) > 8.:
                wings.turn(side)
                wings.sleep(TURN_S)
                yaw = (yaw + side) % 360
            last = here
            wings.forward(min(HOP_S, gap / HOP_MPS + PICK_UP_S))
        return ()

    def _drops_at(self, at, stands, z=None):
        """从半空直接落到这里行不行：脚下平、没有水，头顶空着（不会落在树上、石头顶上），落了地走得到最近的那只，绕几步也行。离它们多近都可以：没有摔落伤害。
        z：坐骑现在多高（绝对高度）。比它还高的树冠碰不着，不算（12-29 实机：人在二十米高，头上五十米有树冠，也当成跳不得）。"""
        shut, foot, solids, roof = self.land.shut, self.data.surface.at(*at), self.data.solids, self._roof(at)
        if foot is None or shut is not None and shut(*at) or not hunt_plan.flat(self.data, at):
            return False
        ring = ((0., 0.), (CATCH_M, 0.), (-CATCH_M, 0.), (0., CATCH_M), (0., -CATCH_M))          # 脚边不到一人高的石头不碍事；树冠、柱子、石头顶会把人接住，落在半空
        if solids is not None and any(high > foot + 2. and low < min(foot + roof, math.inf if z is None else z + 3.) for dx, dz in ring for low, high in solids.intervals(at[0] + dx, at[1] + dz)):
            return False
        goal = min((tuple(one[:2]) for one in stands), key=lambda one: dist(at, one))
        return dist(at, goal) <= hunt_plan.CLEAR_M or hunt_plan._walkable(self.data, at, goal, shut, drop=True) or bool(foot_lane.lane(self.data, at, goal, shut=shut, most=2. * DROP_FAR_M))

    def _over_it(self, here, place, z):
        """从这里平着飞到落点上空，中间有没有比人还高的。看不出多高的当没有。"""
        if self.land.ground is None:
            return True
        share = np.linspace(0., 1., max(2, int(dist(here, place) / 2.) + 1))
        need = self.land.ground.need_near(*(a + (b - a) * share for a, b in zip(here, place)))
        return not (need > z + OFF_M).any()

    def _still(self, wings, most):
        """等人停稳，最多 most 秒：隔一小会儿看一眼，两回不一样的定位（fix_at）差不多在同一处，就是停稳了，返回真。没有真的在等的（定位不说是哪一刻的），马上返回假，照老样子等。"""
        seen, until = [], self.clock() + most
        while self.clock() < until:
            here, at = self._at(), getattr(self.state(), "fix_at", None)
            if here is not None and not at:
                return False
            if here is not None:
                if any(at - then >= APART_S and dist(here, there) <= STILL_M for then, there in seen[-4:]):
                    return True
                seen += [(at, here)] if not seen or at > seen[-1][0] else []
            wings.sleep(SOON_S)
        return True

    def _calm(self, wings):
        if not (SOON and self._still(wings, CALM_S)):
            wings.sleep(CALM_S)

    def _on_field(self, guess=True):
        """现在是几号位在场：画面右边三个头像里放大的那个，飞着也认得出（12-29 录像里抽了十八张，张张对）。认不出的照上一场收手时在场的、后来又按过的号算，说不准是 0：
        按过不等于换成了，刚轮着换过人的那一下游戏不收（20261229_160449：三场落地都不是她，最久等了八秒）。guess 填假：认不出就是 0，不猜。"""
        from src.kibo.battle.hud import look
        active = look(self.task._new_frame(.3), fast=False, names=False).items["active"]
        if active.value and active.sure >= .8:
            return active.value
        if not guess:
            return 0
        key, when = vars(self.task).get("_last_digit") or ("", -math.inf)
        return int(key) if when > self.up[1] and str(key).isdigit() else self.up[0]

    def _swap_up(self, wings):
        """还骑着，先换成单子上写的那一位。飞的时候轮着换人扫图，下来时谁在场全凭碰巧（12-27：15 场里 11 场不是她，每场站着等了两三秒才敢换）。
        没换成也不要紧，下来以后照旧看一眼、再换（play.Play._put_up）。正好是她在场的，再按一下没有事。落在特殊奇波旁边的不按：那里不打，也别冒一点险。
        已经被打下坐骑的不按：站在地上换人会甩一招。认不出骑没骑着的也不按。"""
        if FIRST_UP and self.who and self.to_fight and self._on_field() != self.who and wings.riding() is True:
            self.task._tap(play.key_for(f"swap{self.who}"), .08)
            self.up, self.swapped_at = (self.who, time.monotonic()), self.clock()

    def _go_on(self):
        """落地的每一步之间问一次：用户按了暂停、停止就别再动。按着降的时候暂停，坐骑会停在半空，看起来像碰到了地。"""
        if _paused(self.task) or self.loop.held:
            raise work.Halted(PAUSED if _paused(self.task) else "你按了停止")

    def _over(self, wings, place, stands=(), hold=None):
        """照定位挪到落点上空，再一口气降到两三米高。前面有东西挡着就升高一点再过去。
        停下来的地方离落点不远、又一样落得了脚，就地落，不再一步步挪过去：挪一步要一两秒。
        悬着的时候转镜头去对准它们是白转：坐骑的身子不跟着转，一下坐骑，镜头就甩回身子背后（12-23 录像，十四回里八回朝反了走）。
        踩到地了返回真；说碰到了东西、提示却写着还在天上的返回 None；别的返回假。
        hold：不往下落，停在这么高（绝对高度，骑着投用）。高度没把握的不停，抛 Halted。头一回碰到东西、又没踩着地的，多半是高度推算差了几米，
        碰的那一下已经校准：照新的高度再停一回，又碰到才返回真（以前 239 次降落里有 12 次这样，每次多飞一程要十几秒）。"""
        self._calm(wings)                           # 刚飞到，还在往前滑
        self._swap_up(wings)
        base = self.data.surface.at(*place)
        way = Approach(self.data.pixel(*place), base + HOVER_M if hold is None else hold, self.data.scale, wings.seconds, REACH_M)
        yaw, last, lost, climbs, bumped = wings.yaw(), None, 0, 0, False
        wings.gave_up()                             # 路上留下的不算
        for _ in range(STEPS):
            self._go_on()
            self.aim = yaw
            if (at := wings.where()) is None:
                lost += 1
                if lost >= LOST:
                    raise work.Halted("认不出自己在哪，没有落下去")
                wings.sleep(CALM_S)
                continue
            lost = 0
            if last is not None:
                went = dist(last[0], at) * self.data.scale
                if went >= 2.5:
                    yaw = bearing(*last[0], *at)    # 走出去的方向就是镜头的方向，比小地图箭头准
                elif last[1] >= 2.5 and went < .3 * last[1]:
                    climbs += 1
                    if climbs > CLIMBS:
                        raise work.Halted("落点前面有东西挡着，过不去")
                    wings.lift(1, wings.seconds(1, CLIMB_M))
                last = None
            here = self.data.world(*at)
            if stands and way.gap(*at) > REACH_M and dist(here, place) <= NEAR_M and self._fits(here, stands):
                place, base = here, self.data.surface.at(*here)
                way = Approach(at, base + HOVER_M, self.data.scale, wings.seconds, REACH_M)
            what, much = ("forward", .45) if yaw is None and way.gap(*at) > REACH_M else way.step(*at, yaw or 0., wings.height())
            wings.note(hunt_step=what, hunt_much=round(much, 2), hunt_at=list(at), hunt_high=(z := wings.height()) and round(z - base, 1))
            if hold is not None and what in ("there", "lost", "down"):
                if z is None or (self.nav._exact_book().sigma or 0.) > UNSURE_M:
                    raise work.Halted(UNSURE_Z)
                if what == "there" and z >= hold - 1.5:
                    return False
                hit = wings.lift(1 if z < hold else -1, wings.seconds(1 if z < hold else -1, abs(z - hold))) and z > hold
                if wings.touched() or hit and bumped:
                    return True                         # 比算的低：踩着地了，或者底下真有东西
                bumped = bumped or bool(hit)
                if wings.gave_up():
                    raise work.Halted("按了升降键，人没动，没有停好")
                wings.sleep(CALM_S)
                continue
            if what in ("there", "lost"):
                return None if bumped else False
            if what == "turn":
                wings.turn(much)
                yaw = (yaw + much) % 360
                wings.sleep(TURN_S)
                continue
            elif what == "forward":
                last = at, min(way.gap(*at), 12.)
                wings.forward(min(much, 1.6))       # 按满两三秒，游戏会自己一直往前跑
            else:
                z, sure = wings.height(), (self.nav._exact_book().sigma or 0.) <= UNSURE_M
                if what == "down" and sure and z is not None:       # 不在五米那里停一下再降：到了上空，前后不再挪了。照脚下的地算，和落点那里能差三米
                    foot = self.nav.exact_source(self.plan.region).footing(*at, below=z + 1.)
                    much = wings.seconds(-1, max(1., z - (base if foot is None else foot[0]) - OFF_M))
                hit = wings.lift(1 if what == "up" else -1, much)
                if what == "down":
                    if (on := wings.touched()):             # 高度认错一层的，照推算还差十几米，人早就踩在地上了
                        return True
                    bumped = bool(hit) and on is False
                if wings.gave_up():                     # 导航说了「人卡住了，换地方」。飞的时候主循环会听，这里不听的话，每两秒再试一次，走完步数才停
                    raise work.Halted("按了升降键，人没动，没有落下去")
                if SOON and what == "down" and sure and z is not None and not bumped and (now := wings.height()) is not None and now < z - 1.:          # 降到了：还差多少由 _lower 看着，不用停一下再问一遍
                    return False
            self._calm(wings)
        raise work.Halted("绕来绕去，没停到落点上空")

    def _fits(self, here, stands, near=None):
        """就在这里落行不行：和挑落点时一样的规矩，脚下还要更平一点（定位会差一两米）。near：离最近一只至少多远，不给就照挑落点时的。"""
        spot, rough = hunt_plan.landing(self.data, stands, shut=self.land.shut, others=self.land.crowd, here=here, near=self.ring[0] if near is None else near, far=self.ring[1], roof=self._roof(here))
        return spot is not None and rough <= hunt_plan.FLAT_M + .5

    def _lower(self, wings, bumped=False):
        """降到离地两三米：骑着压到底，坐骑会被地上的东西顶到一旁。高度没把握的，才一口气按到一定碰得到地。
        说碰到了东西、右边却写着还在天上的，头一回不信（12-23 实机：离地五米就按了 T），连高度账也不信，再往下按一次；
        挂在下面的坐骑踩到地也这么写：连着两回说碰到了，或者连着两回按下去人都没动，就信。
        踩在坡上的，再按就顺着坡往下滑，看着一直在动：不信以后又往下按了二十米，也一定到底了（12-23 实机：滑了半分钟，这一处白飞）。"""
        ground, doubt, stuck, sunk = self.nav.exact_source(self.plan.region), bumped, 0, 0.         # doubt：误报过一次，这一回算出来的高度就都不信了
        for _ in range(2 * LOST):
            self._go_on()
            at, z = wings.where(), wings.height()
            if z is None:
                raise work.Halted("不知道离地多高，不敢下坐骑")
            foot = None if at is None else ground.footing(*at, below=z + 1.)
            if foot is not None:                    # 有一两眼认不出位置是常事，再看一眼
                high, sigma = z - foot[0], self.nav._exact_book().sigma or 0.
                if sigma > UNSURE_M:                # 短短按一下看不出碰没碰到地，要一次按够：往多里算，到了地面多按几秒也没事
                    wings.lift(-1, min(14., wings.seconds(-1, max(0., high) + 3. * sigma + 4.) + .8))
                    return
                if high <= OFF_M + .8 and not doubt:
                    return
                hit = wings.lift(-1, wings.seconds(-1, max(12. if doubt else 1., high - OFF_M)))
                on, stuck, sunk = wings.touched(), stuck + 1 if wings.idle() else 0, sunk + doubt * wings.sank()
                if on or hit and (on is None or bumped) or doubt and stuck > 1 or sunk >= SUNK_M and high <= OFF_M + .8:
                    return                          # 碰到地了
                bumped, doubt = bool(hit), doubt or bool(hit)
            wings.sleep(CALM_S)
        raise work.Halted("一直没降到地面，没有下坐骑")

    # ---- 位置和标记 ----

    def _at(self):
        """人在哪（世界米），认不出是 None。"""
        fix = self.state()
        if fix.located:
            self.last_on = fix.region, self.clock()
        return self.data.world(fix.x, fix.y) if fix.located and fix.region == self.plan.region else None

    def _here(self):
        """站在地上时人在哪；骑着、认不出都是 None。"""
        return self._at() if self._afoot() else None

    def _afoot(self):
        """站在地上。刚下坐骑那几秒，定位那边还说骑着、说不准，按已经下来算。"""
        return self.state().mounted is False or self.clock() - self.off_at < LATE_S

    def _today(self, **also):
        """今天看准过的特殊奇波：标记里的 id、最近看到的时刻、最近在近处看准的时刻，加上世界坐标 x、z。"""
        from src.kibo.kibo_marks import by_eye
        from src.kibo.snap import where
        out = []
        for mark in self.marks.marks(self.plan.region, **also):
            if not also and not by_eye(mark):       # 只凭他一句「抓到了」才算准的问号：不是新冒出来的
                continue
            x, z = self.data.world(*where(mark["x"], mark["y"], mark.get("snap")))
            out.append(dict(id=mark["id"], x=x, z=z, last=mark["last"], near=mark.get("near_at", -math.inf), sure=by_eye(mark), far=self._is_far(mark),
                            crossed=mark.get("source") == CROSSED and mark.get("radius", math.inf) <= CROSSED_M))
        return out

    def _heard(self, mark, told=None):
        return any(dist((mark["x"], mark["z"]), at) <= SAME_M for at in (self.said if told is None else told))

    def _new(self):
        """开刷以后才标出来、还没告诉过流程的。"""
        return [mark for mark in self._today() if mark["id"] not in self.known and not self._heard(mark)]

    def _near(self, marks):
        """这些标记里，刚看准过、就在眼前的那只站在哪；没有是 None。飞着的时候每一拍都问，没有标记就不去问自己在哪。"""
        now = self.marks.clock()
        at = [(mark["x"], mark["z"]) for mark in marks if now - mark["last"] <= SEEN_S]
        here = self._at() if at else None
        nearest = min(at, key=lambda place: dist(here, place)) if here is not None else None
        return nearest if nearest is not None and dist(here, nearest) <= SEEN_M else None

    def _count(self):
        """数一遍今天的标记，一秒最多一次：别处有几只新的（edge），眼前是不是有一只新的（fresh）。读不出来时 edge 是 None。"""
        if self.clock() - self.edge_at < 1.:
            return
        self.edge_at = self.clock()
        try:
            new, here = self._new(), self._at()
            self.fresh = self._near(new)
            self.edge = sum(here is None or dist(here, (mark["x"], mark["z"])) > SEEN_M for mark in new)
        except ENOUGH:
            raise
        except Exception:                           # 说不准有没有新的，都填看不清：那就不打
            logger.warning("今天的标记读不出来", exc_info=True)
            self.edge = self.fresh = None

    @beside_the_point
    def _note_special(self):
        """看准了一只：记进记录簿。记不进去也不耽误停手、叫人。"""
        self.task._check_kibo(self.state(), SimpleNamespace(name="反复打一种奇波"))

    @beside_the_point
    def _which(self, fresh):
        """看到的是哪一只：(在哪, 是不是今天开刷以前就标过的)。标记读不出来也还是看到了，只是说不出在哪。"""
        marks = self._today()
        place = fresh or self._near(marks)
        return place, any(mark["id"] in self.known and (mark["x"], mark["z"]) == place for mark in marks)

    # ---- 说过先不管的那只 ----

    def _left_again(self, look, frame):
        """说过先不管一只以后，又看到了一只：认得准还是它的，place 填流程记着的那个位置，流程就接着走；别的 new 填真，流程照旧停下来问。
        2026-12-30 实机：答了「先不管它」又停下来问，没完没了。人就站在它跟前，图标叠在小地图正中的箭头上，定位线程认不出，标记过了一分钟就不拿来说位置。
        错当成它，新出的那只就悄悄漏了，比多问一次糟得多：看满了还说不准的、半路看不见了的，都算另一只。"""
        began = self.clock()
        while (says := self._left_says(look)) is None and self.clock() - began < LEFT_S:
            if look.fighting or look.hit or _paused(self.task) or self.loop.held:           # 顾不上慢慢看了
                says = {}
                break
            now, again = self._glance()
            look, frame = (now, again) if now.found else (replace(look, frame=now.frame, fighting=now.fighting), frame)
        return replace(look, took=self.clock() - began, **(dict(place=None, old=False, new=True) if says is None else says)), frame

    @beside_the_point
    def _answered(self):
        """他刚答完，头一眼。答的是先不管、没抓到的，记下那时候人站在哪：问的时候站的地方，和走开了几步以后的。只管这一问：
        别的话问完也走到这里，要是还留着上一只的，人站在哪都算在它旁边，新出的一只就漏了。"""
        asked, self.asked_by, left = self.asked_by, None, self.loop.run["left"]
        if asked is None or len(left) <= asked[0]:
            return
        _, mark, stood = asked
        now = self._at()
        now = None if now is not None and stood is None and dist(now, left[-1]) > BY_ONE_M else now          # 传送走了才问的，答话的时候也不在它旁边
        self.stand = len(left), [at for at in (stood, now if now is not None and (stood is None or dist(now, stood) <= BY_ONE_M) else None) if at is not None]
        self.excused |= {mark} - {None}

    @beside_the_point
    def _left_says(self, look):
        """这一眼要改填的几样；还说不准是 None。"""
        left, now, here = self.loop.run["left"], self.clock(), self._at()
        since, last = self.knew
        self.knew = since if here is not None and now - last <= SEEN_GAP_S else now, now
        if (others := self._others()) is None:                                  # 标记读不出来
            return dict(place=None, old=False, new=True)
        if others:                                                              # 定位线程看见了别的一只，只看到方向、还没认准的也算
            sure = [mark for mark in self._today() if mark["id"] in others]
            one = max(sure, key=lambda mark: mark["last"], default=None)
            return dict(place=one and (one["x"], one["z"]), old=bool(one) and one["id"] in self.known, new=True)
        if look.place is not None and all(dist(look.place, at) > BY_ONE_M for at in left):
            return {}                                                           # 说得出在哪，本来就不是它
        if here is None or now - self.knew[0] < KNOWN_S:                        # 刚关上大地图：自己在哪都没定出来，别的一只也还来不及标
            return None
        if look.place is not None:
            return {}
        near = [at for at in self._ours() if dist(here, at) <= LEFT_M]
        if not near and self.stand and self.stand[0] == len(left) and any(dist(here, at) <= LEFT_M for at in self.stand[1]):
            near = left[-1:]
        return dict(place=tuple(near[0]), old=False) if near else dict(new=True)

    def _ours(self):
        """说过先不管、位置又看准过的那几只在哪。"""
        return [at for at in self.loop.run["left"] if any(dist(at, told) <= 1. for told in (*self.said, *self.loop.run["placed"]))]

    @beside_the_point
    def _others(self):
        """定位线程这几秒里看见的标记，不算说过先不管的，也不算证明在很远的：{编号: 标记}。没认准的也在里头。当成那只自己的那条（excused），后来在别处看准了，就是另一只。"""
        now, ours = self.marks.clock(), self._ours()
        return {mark["id"]: mark for mark in self._today(include_suspect=True) if now - mark["last"] <= LEFT_S and (mark["id"] not in self.excused or mark["sure"]) and not mark.get("far")
                and all(dist((mark["x"], mark["z"]), at) > SAME_M for at in ours)}

    # ---- 说好先不管的那只，在小地图边上又露了个方向 ----

    def _watch(self, **more):
        """一个新的放哨。边上那只是说好先不管的、或者证明离得很远的，它当没看到。"""
        watch = self.senses.watch(self.told, **more)
        watch.left = partial(self._left_there, watch)
        return watch

    def _today_ours(self):
        """_ours 里今天的那几只。过了凌晨 4 点，奇波换过一批，那一处也不再封着：边上那个还是不是它说不准，不算。"""
        return [at for at in self._ours() if self.loop._barred(at)]

    def _left_open(self):
        """有没有说好先不管、只在边上露个方向的。手上正有一只要处理的时候，看到的都算，当没有。"""
        loop = self.loop if self.sights is not None else None
        return bool(loop is not None and loop.run["left"] and not loop.run["special"] and self._today_ours())

    def _left_there(self, watch=None):
        """放哨的问法（play.Lookout.left）：小地图边上、画面上看到的，能不能当没看到。没有这种的是 None。
        说好先不管的那几只由 _only_left 认；认得出远近的时候（far），离得很远的由 _passed 先分出来，手上正处理着一只的时候也分：不然回去看那一眼，远处的还挂着，就说它还在。"""
        ours = self._left_open()
        if self.far is None or not far_sight.on():
            return self._only_left if ours else None
        return partial(self._passed, watch, ours)

    def _stood(self):
        """人在哪；定位断了一会儿的，拿断以前的。"""
        here, now = self._at(), self.clock()
        if here is not None:
            self.blink = now, here
        return here if here is not None else self.blink[1] if now - self.blink[0] <= BLINK_S else None

    @beside_the_point
    def _passed(self, watch, ours, icons, metres=None):
        """小地图上这几个图标、画面上这几个标记，是不是都能当没看到：证明在 far_sight.FAR_M 以外的，加上说好先不管的。watch 是哪个放哨在问，icons、metres 见 _only_left。
        进到小地图里头来的、多出来一个对不上的、画面上写着两位数的、读不出来又对不上方向的，一律不行，照旧停。
        读不出几米的小浮标：看得出朝哪边的，要正朝着远处那只；说不出朝哪边的（钉在画面边上、镜头正在转），这一分钟里见过几只远的，就抵得掉几个，认出来了的先各用掉一个。"""
        here, far = self._stood(), self.far
        if here is None or not (icons or metres) or any(math.hypot(*icon) < RIM_MIN for icon in icons):
            return False
        x, y = self.data.pixel(*here)
        ways, look = [math.atan2(right, -down) for right, down in icons], self._looking() if metres else None
        marks = tuple(getattr(watch, "floats", ())) if metres is not None else ()
        marks = marks if len(marks) == len(metres or ()) else ((0., None, True),) * len(metres or ())
        reads = [(None if pinned or look is None else look + math.atan(u / FOCAL), read if read is not None else m if m is not None and m < math.inf else None, m) for (u, read, pinned), m in zip(marks, metres or ())]          # (朝哪边, 写着几米, 放哨说的几米)
        for way in ways:
            self._by_metres(x, y, way, ways, reads, look)
        for way, read, _ in reads:
            far.read(self.plan.region, x, y, way, read, look)
        past = far.beyond(self.plan.region, x, y, ways)
        rest, left = [icon for icon, gone in zip(icons, past) if not gone], []
        gone = [read is not None and read >= far_sight.NUMBER_M or m == math.inf and theirs
                for (_, read, m), theirs in zip(reads, far.marked(self.plan.region, x, y, [way for way, *_ in reads]))]
        known = max(sum(past), far.lately(self.plan.region, x, y)) - sum(gone)
        for (way, _, m), away in zip(reads, gone):
            if away:
                continue
            if m == math.inf and way is None and known > 0:
                known -= 1
                continue
            left.append(m)
        if not rest and not left:
            self._note_far(ways, reads)
            return True
        if not ours:
            return False
        if len(rest) == len(icons) and len(left) == len(reads):         # 没有一样是远处的：和以前一字不差地问
            return self._only_left(icons, metres)
        return self._only_left(rest, left or None)

    def _looking(self):
        """镜头朝哪边（弧度），照小地图上那块扇形量的。量不出来、量得太早、镜头正在转的是 None：差几十度的方向，会把远处那个浮标的米数配到近处的图标上。"""
        state = self.state()
        view, taken = getattr(state, "view", None), getattr(state, "view_at", None)
        if view is None:
            return None
        if taken is not None:
            before = self.gaze
            if before is None or taken != before[0]:
                turning = before is not None and 0. < taken - before[0] <= SPUN_S and abs(angle_diff(view, before[1])) > SPUN_DEG
                self.gaze = before = taken, view, not turning
            if not before[2] or (getattr(state, "t", None) or time.time()) - taken > VIEW_OLD_S:
                return None
        return math.radians(view)

    def _by_metres(self, x, y, way, ways, reads, look=None):
        """边上朝 way 的这个图标，画面上的浮标写着一百五十米以上，就照米数证明它远。浮标和图标要一个对一个：那个方向上还有别的图标、别的浮标的，说不准是谁的，不算。
        浮标在镜头外面、钉在画面边上的，不说明方向，也不算。"""
        turn = lambda at, one: at is not None and abs(math.remainder(at - far_sight.true_way(one), math.tau)) <= math.radians(PAIR_DEG)
        mine = [(at, read) for at, read, _ in reads if turn(at, way)]
        if len(mine) == 1 and mine[0][1] is not None and sum(turn(mine[0][0], one) for one in ways) == 1:
            self.far.told(self.plan.region, x, y, way, mine[0][1], look)

    @beside_the_point
    def _note_far(self, ways, reads):
        """为了离得远放过了一只：记一行，第二天好核对认没认错。"""
        if self.clock() - self.far_noted < FAR_SAY_S:
            return
        self.far_noted = self.clock()
        here = self._at()
        self.record.row(passed_far="图标" if ways else "只有浮标", ways=[round(math.degrees(way) % 360.) for way in ways], metres=[read for _, read, _ in reads], at=here and [round(v, 1) for v in here])

    @beside_the_point
    def _far_news(self):
        """定位线程又证明了哪一只在远处：那时候人在哪、朝哪边、几米到几米，抄进这一趟的记录，以后拿近处看准的位置去核对。头一回看到的跟他说一声。"""
        for n, note in self.far.news(self.far_read):
            self.far_read = n
            if note["region"] != self.plan.region:
                continue
            self.record.row(far=dict(at=[round(v, 1) for v in self.data.world(note["x"], note["y"])], ago=round(self.far.clock() - note["t"], 1), **{key: note[key] for key in ("way", "low", "high", "by", "new")}))
            if note["new"] and self.far_told < 10:
                self.far_told += 1
                self.record.say(said := f"远处还有一只特殊奇波，在{WINDS[round(note['way'] / 45.) % 8]}边，离这里至少 {note['low']:.0f} 米。太远了，不为它停，接着打")
                self._log(f"打群落：{said}", False)        # 只写进日志：不用他做什么，不弹

    def _is_far(self, mark):
        """这条标记只看到过方向，而且最近一眼指着的正是证明在很远的那只。"""
        from src.kibo.kibo_marks import is_confirmed
        rays = mark.get("rays") if self.far is not None else None
        return bool(rays) and not is_confirmed(mark) and mark.get("source") not in (CROSSED, METRED) and self.far.covers(mark["region"], *rays[-1], at=mark["last"])

    def _sidelong(self, place):
        """看到一只、停了手，可它只在小地图边上露过方向，说不出多远：叫他以前，先往旁边横着飞一小段再回来。近的那只方向会变很多，远的几乎不变，
        飞完就知道它是不是在很远的地方（far_sight.py）。正对着它飞过来的、传送过来的，走过的路都说明不了远近，不飞这一段就每一圈都停。
        飞完 SIDE_FLY_M 还说不准的，顺着再飞 SIDE_MORE_M。一只只飞一回；旁边两侧都不许去、要传送才到得了、回来没地方落的，不飞，照旧回去看。这台电脑上从来没见过远的，一趟只试 SIDE_TRIES 回。
        place 是接着要回去的地方，还说不出来的是 None。返回为什么要停下，没事是空串。"""
        special = self.loop.run["special"] if SIDE_LOOK and self.far is not None and far_sight.side() else None
        if (not special or special.get("asided") or not special.get("brink") or not special.get("guess")
                or any(special.get(key) for key in ("rough", "drawn", "touched", "used", "stirred", "faint", "here"))
                or self.side_missed >= SIDE_TRIES and not self.far.met and scan_range.metres() <= 100):
            return ""
        special["asided"] = True
        if (road := self._aside_to(place)) is None:
            return ""
        self._put_down()
        self.to_fight, began, (here, goal) = False, self.clock(), road
        why = self._soar(goal, "往旁边飞一小段，看看那只特殊奇波离得多远")
        more = None if why else self._farther(here, goal)
        if more is not None:
            why = self._soar(more, "再往旁边飞一小段，看看那只特殊奇波离得多远")
        self.side_missed += not why and not self._beyond_now()
        self.record.row(sidelong=[round(v, 1) for v in more or goal], took=round(self.clock() - began, 1), note=why)
        return why if why in STOPS else ""

    def _farther(self, here, goal):
        """从 here 飞到 goal 还说不准、图标还在边上的：顺着同一边再飞到哪里。已经看出来远了、图标没了、那边去不得的是 None。"""
        if self._beyond_now() or not self._unsure_looks(SIDE_MORE_S):
            return None
        share = SIDE_MORE_M / SIDE_FLY_M
        more = tuple(b + (b - a) * share for a, b in zip(here, goal))
        return more if self._may_cross(goal, more) else None

    def _unsure_looks(self, seconds):
        """这几秒里小地图边上看到的、还没证明在很远的每一眼：(图, 人x, 人y, 量出来的方向)，最近的在后。"""
        now, seen = self.far.clock(), []
        for ago, _, edges in self.sights():
            if ago <= seconds:
                seen += [look for one, gone in zip(edges, self.far.which(edges, now - ago)) if not gone and (look := far_sight.looked(one)) is not None]
        return seen

    def _may_cross(self, a, b):
        """从 a 直着飞到 b 行不行：路上没有不许去的，那头不在洞里，也不用先传送。"""
        road = [tuple(p + (q - p) * share for p, q in zip(a, b)) for share in (.25, .5, .75, 1.)]
        return self._den(b) is None and not (self.land.shut and any(self.land.shut(*at) for at in road)) and self._direct(b)

    def _aside_to(self, place):
        """侧着飞：(从哪里, 到哪里)。和它的方向垂直，左右两边挑一边能去的。没有合适的、说不出它朝哪边的是 None。"""
        here, seen = None, []
        for _ in range(SIDE_WAITS if self.sights is not None else 0):          # 刚关上大地图（前面多半读过等级），自己在哪、边上有什么都要等几秒才认得出来
            here, seen = self._at(), self._unsure_looks(SIDE_S)
            if here is not None and seen or self._beyond_now() or _paused(self.task) or self.loop.held:
                break
            self.wings().sleep(.5)
        if here is None or self._den(here) is not None or vars(self.task).get("_backfill_relocate"):
            return None
        if not seen or place is not None and hunt_plan.landing(self.data, ((*place[:2], None),), shut=self.land.shut, others=self.land.crowd, roof=self._roof(place))[0] is None:
            return None
        way = far_sight.true_way(seen[-1][3])
        for side in (1., -1.):
            goal = here[0] + side * SIDE_FLY_M * math.cos(way), here[1] - side * SIDE_FLY_M * math.sin(way)
            if self._may_cross(here, goal):
                return here, goal
        return None

    @beside_the_point
    def _only_left(self, icons, metres=None):
        """小地图上这几个图标是不是一个对一只，都是说好先不管的。icons 是离圆心往右、往下几个半径；metres 是同一张画面上的标记写着几米，读不出来的是 None，读不出来可看得出在三十多米开外的是 inf。
        图标进到小地图里头来的（离人 43 米以内）一律不算：不是它，就是它自己走近了。
        只剩标记、图标正好灭着的：定位线程刚才还看到它，米数也对得上，就还是它。"""
        here, now = self._at(), self.clock()
        if here is not None:
            self.blink = now, here
        elif now - self.blink[0] <= BLINK_S:
            here = self.blink[1]
        if here is None or not (icons or metres) or any(math.hypot(*icon) < RIM_MIN for icon in icons):
            return False
        ours = self._today_ours()
        if icons:
            found = self._matched([partial(self._toward, here, math.atan2(right, -down)) for right, down in icons], ours)
        else:
            found = [at for at in ours if BY_ONE_M < dist(here, at) <= scan_range.metres() + SIGHT_M] if self._points_at(ours, ALONE_S) else []
        if not found or metres is not None and (None in metres or not self._matched([lambda at, m=m: dist(here, at) > UNREAD_M if m == math.inf else abs(dist(here, at) - m) <= SIDE_M for m in metres], found)):
            return False
        self.left_seen = len(ours)
        return True

    def _notice(self):
        """定位线程在提醒，而且不全是为了说好先不管的那几只。它的提醒要留八秒，人早走开了也还在（2026-12-31 实机：一只放着没抓的，每圈都为它停一回）。"""
        from src.kibo.map_service import NOTICE_SECONDS
        if not self.heard():
            return False
        if not self._left_open() or not self._points_at(ours := self._today_ours(), NOTICE_SECONDS + 1.):
            return True
        self.left_seen = len(ours)
        return False

    @beside_the_point
    def _points_at(self, places, seconds):
        """定位线程这几秒看到的，是不是一个图标对一只，都在 places 里。一拍都没有的说不准，是假。
        刚传送过来还没认出自己在哪就响了的那一拍说不出方向，后来认出来了、看到的都对得上，也算。画面上的浮标报的不看：那本来就不算在旁边（MapService.beside），放哨自己会看。"""
        rows, now = [], self.far.clock() if self.far is not None else 0.
        for ago, sure, edges in self.sights():
            icons = [one for one in (*sure, *edges) if len(one) < 6 or one[5] not in FLOATS]
            near = icons if self.far is None else [one for one, gone in zip(icons, self.far.which(icons, now - ago)) if not gone]          # 证明在很远的那几只不算在内
            if ago <= seconds and (near or not (sure or edges)):
                rows.append(near)
        return bool(rows) and bool(rows[-1]) and all(self._matched([partial(self._sighted, one) for one in row], places) for row in rows if row)

    def _sighted(self, one, at):
        """定位线程看到的这一个（格式同 special_kibo_seen）是不是 at 那只。"""
        region, x, y, edge, _, source, _, ray = (*one, None, None, None)[:8]
        where = self.data.world(x, y)
        if region != self.plan.region or edge and ray is None:
            return False
        if not edge:
            return dist(where, at) <= SIDE_M
        here = self.data.world(*ray[:2])
        return self._toward(here, ray[2], at, RIM_M) and (source != METRED or abs(dist(here, where) - dist(here, at)) <= SIDE_M)

    @staticmethod
    def _toward(here, way, at, near=BY_ONE_M):
        """站在 here，小地图边上朝 way（弧度，北是 0、往东转为正）有个图标，会不会是 at 那只：它离人 50 米以外、看得到图标以内，方向线从它旁边十来米里过。
        刚才路过时看到的放宽到 near（图标离人 43 米就夹在边上了）：那是认它是哪一只，不是问现在能不能打。"""
        gap, off = dist(here, at), math.remainder(way - math.atan2(at[0] - here[0], at[1] - here[1]), math.tau)
        return near < gap <= scan_range.metres() + SIGHT_M and abs(off) < math.pi / 2 and gap * abs(math.sin(off)) <= SIDE_M

    @staticmethod
    def _matched(tests, places):
        """一个对一只，返回对上的那几只；有一个对不上就是空的。同一个方向上有两个图标、只放着一只的，多出来的那个就对不上。"""
        free, found = list(places), []
        for test in tests:
            if (one := next((at for at in free if test(at)), None)) is None:
                return []
            free.remove(one)
            found.append(one)
        return found

    @beside_the_point
    def _pointed(self):
        """要交给他的这一只，图标只在小地图边上，没有近处看准过；可是一路上几个方向早交在了一处，刚才看到的又都指着那里：它就在那里，不在人站的这一处。
        2026-12-31 实机：第一只其实在 79 米外，记成了就在脚下，后来认不出是它，还把没有它的三处、连着旁边两处一起放掉了。说不准的是 None，照旧先当在这一处。"""
        mine = self.loop.run["special"]
        if self.sights is None or not mine or mine["place"] and not mine.get("guess") or self.loop.phase not in ("locate", "confirm", "act"):
            return None
        now, left = self.marks.clock(), self.loop.run["left"]
        places = [(mark["x"], mark["z"]) for mark in self._today(include_suspect=True) if mark["crossed"] and now - mark["last"] <= SEEN_S]
        return next((at for at in places if all(dist(at, p) > SAME_M for p in left) and self._points_at([at], POINT_S)), None)

    # ---- 平常的一眼 ----

    def _glance(self):
        """飞着、站着等、收尾时看的一眼。返回 (Look, 画面)。像是看到了特殊奇波，就接着看满一秒：这会儿隔一两秒才看一眼，等下一眼太慢。"""
        until = (began := self.clock()) + play.Lookout.STAY + .3
        while True:
            frame, t = self.task._new_frame(.6), self.clock() - .05
            if frame is None:                       # 没有新画面，不知道有没有变
                gone = t - self.got_at > 10. and self.task._game_lost() is not None
                return self._blur("lost" if gone else "down" if self._lies() else "world"), None
            self.got_at = t
            self.sentry.far(frame, t)
            if lines := bool(self.loop.run["special"]) or self.clock() - self.hot_at <= LEFT_S:         # 挨着打的、有谁顶着血条贴在跟前的，它可能就是一只特殊的：图标不亮，只有头上那行字
                self._lines(frame, t)
            says = self.sentry.glance(frame, t)
            if says != play.MAYBE or self.clock() > until:
                break
        self._why_stop(says, frame)
        mounted = self.senses.mounted(frame)
        scene = self.senses.scene(self.hands, frame) if mounted is None else "world"
        look = dict(fighting=False, hp=None, targets=None)
        if mounted is not True and scene == "world":
            reading, foes = self._read(frame, t)
            look = dict(fighting=reading.in_battle, hp=self._health(reading), targets=len(foes) or None if foes is not None else None, **self._feel(t, reading, foes, lambda: self.eyes.read(frame, t, slow=False).alerts))
            if self.hot_at >= began and not lines:  # 有谁顶着血条贴上来了，这一眼还没看它头上写着什么：再看一眼。不等咬上来：收尾的时候只咬一口就飞走了，没人知道旁边是一只特殊的
                return self._glance()
            if self.loop.phase == "rest" and any(self.names(self.eyes.label(frame, tag, self.hands.read)[1]) > 0 for tag in self.eyes.tags(frame) or ()):
                look["targets"] = look["targets"] or 1          # 没招惹过的没有血条：提前重生了，只看得到名牌
        return self._told_of(self.sentry, says, t, scene=scene, faint=self.sentry.faint, **look), frame

    @beside_the_point
    def _why_stop(self, says, frame):
        """没在打的时候说像有、说有的，也写清凭什么、存一小块画面，和打的时候一样（Play._tell）。说法没变不重复写。"""
        was, self.hint = self.hint, says
        if says != was and says in (play.MAYBE, play.FOUND) and (clue := self.sentry.clue):
            self.record.row(special=says, **play.signal(says, clue))
            play.keep_signal(self.record, clue, frame, self.sentry.circle)

    def _lies(self):
        """没有新画面：手里最后那张是不是全队倒下的那一屏。它一动不动，截图接口不给新的；当成「大世界、没看清」，就一直去传送，传不成收了工，人还躺着。
        有小地图、有骑乘图标的不认字；同一张只认一回。"""
        from src.kibo.map_service import newest
        frame = newest(self.task.executor)
        if frame is None or self.senses.mounted(frame) is not None:
            return False
        if frame is not self.judged[0]:
            self.judged = frame, self.senses.scene(self.hands, frame) == "down"
        return self.judged[1]

    def _lines(self, frame, t):
        """回来找它的时候，头上那行字也看：它要是还顶着血条，小地图图标、画面上的标记都不亮，只剩这一行。以前不看，就当成不在了。"""
        bars = getattr(self.eyes, "bars", lambda frame, t: look_over(frame, t, fast=False, names=False).foes)
        heads = Heads(rare=self.sentry.written)
        for one in (*(foe for foe in bars(frame, t) or () if foe.kind != "首领"), *(self.eyes.tags(frame) or ())):
            heads.look(frame, one, t, self.eyes)

    def _blur(self, scene="world", why=""):
        """这一眼什么都没看清。"""
        return Look(self.got_at + self.zero, UNSURE, UNSURE, UNSURE, None, scene=scene, fighting=None, hp=None, targets=None, why=why)

    def _told_of(self, watch, says, t, faint=False, **more):
        """放哨的话加上今天的标记 → Look。faint：说有只凭头上那行字，一眼都没看清楚。三样信号里，屏幕边的引导和头顶的标记在画面上是同一种，一起认，所以填一样的。
        定位线程自己也在认，它标出一只新的，就算这边还没看到，也是有。"""
        self._count()
        place, old, fresh = None, False, self.fresh if self.fresh is not None and not self._heard(dict(zip("xz", self.fresh))) else None
        if says == play.FOUND or fresh is not None:
            icon = far = SOME
            place, old = self._which(fresh) or (fresh, False)
            place = place or self._pointed()
        elif says != play.NONE:
            icon = far = UNSURE
        else:
            icon, far = "", "" if t - watch.far_at <= FAR_S else UNSURE
        brink = says == play.FOUND and fresh is None and bool(self._on_the_brink(watch))
        return Look(t + self.zero, icon, far, far, edge=self.edge, place=place, old=old, faint=faint and says == play.FOUND and fresh is None, brink=brink, **more)

    @beside_the_point
    def _on_the_brink(self, watch):
        """放哨说有，凭的是不是只有小地图边上的一个方向、一百米开外的浮标。图标进到圆里头的、近处的浮标、头上的字都不是；说不清凭什么的也不是。"""
        by, _, spot, *_ = getattr(watch, "clue", None) or ("", None, None)
        if by == "小地图图标" and spot and watch.circle is not None:
            x, y, r = watch.circle
            return math.dist(spot, (x, y)) >= RIM_MIN * r
        if by == "画面标记":
            return bool(watch.floats) and all(read is not None for _, read, _ in watch.floats)
        if by == "定位线程" and self.sights is not None:
            from src.kibo.map_service import NOTICE_SECONDS
            rows = [(sure, edges) for ago, sure, edges in self.sights() if ago <= NOTICE_SECONDS + 1. and (sure or edges)]
            return bool(rows) and all(not sure and all(one[3] for one in edges) for sure, edges in rows)
        return False

    def _read(self, frame, t):
        """不借打的那一套读数：它要拿前后两帧对照，同一帧喂两遍会把一次看错当成两次。"""
        reading = self.eyes.read(frame, t, fast=False)
        foes = self.eyes.hud.foes
        return reading, None if foes is None else [foe for foe in foes if foe.kind != "首领"]

    @staticmethod
    def _health(reading):
        """正在打的那个人还剩多少血。不换人打，别人的血不影响。"""
        hp = reading.hp[reading.active - 1] if reading.active and len(reading.hp) >= reading.active else None
        return None if hp is None else hp / 100

    # ---- 要打的时候那一眼 ----

    def _kibo_in(self):
        """自己的奇波收好了没有。它在外面会自己接着打，手停了它停不下来，所以开打之前要亲眼看到「召出奇波」才算，看不清不算。
        别的提示都认得出、就是没有这一行，连着三眼都是，那是没带奇波。"""
        without = 0
        for _ in range(3):
            self.task._recall_kibo()
            hint = self.task._hint_text()
            if "召出" in hint:
                return True
            without += "唤回" not in hint and hint.count("奇波") < 2 and sum(word in hint for word in ("星结奇波", "动作表情", "轮盘")) >= 2         # 有两行带「奇波」的，是「唤回」「召出」没认全，不算没有
            self.hands.sleep(.5)
        return without == 3

    def _take_up(self):
        """拿起快手，准备打眼前这一群。拿不起来返回为什么。一群一个：上一群看到过什么、数到几只，不带到下一群。
        名牌十几米内才看得到，落点又在十二米外，所以先走到站位跟前再找；散得开的，几个站位都去看一圈。"""
        if why := self._grab():
            return why
        spot = self.loop.spot
        self.number, self.name, self.room = self.number + 1, spot.name, self.loop._room()
        if self.aim is None and self.clock() - self.off_at < AIM_S:          # 刚落地，镜头还在身子背后，和小地图箭头一个方向。箭头认不出就空着，照走出去的方向算
            self.aim, self.aim_at = self.state().heading, self.clock()
        own = tuple(self._stands(spot))
        den = self._den(own[0][:2]) if ON_FOOT else None
        shut, avoid = None if den is not None else self.land.shut, () if den is None else hunt_plan.den_off(self.data, den)
        posts = hunt_plan.posts(self.data, self._here() or spot.where, own, shut=shut, drop=True, around=AROUND_M if ON_FOOT else 0., avoid=avoid)       # 刚落地，定位可能还没跟上
        # 主人 2026-12-23：只有特殊的不许打，打到别的普通的没关系。单子外的不专门去打，也不算在只数里；单子外的精英不碰
        count = math.ceil(self.plan.wanted(spot) - .01)
        ours = {SPECIES[code][0] for code in _codes(spot) if code in SPECIES} & self.names.wanted & set(self.badges)
        gone = sum(key == spot.key and self.clock() - when < FALLEN_S for when, key in self.fallen)          # 刚才在挨着的那一群跟前，已经打倒了它几只
        around = self._around(spot)
        self.whose = tuple(key for key, _ in around)
        self.patch = foot_lane.Patch(self.data, [at[:2] for at in own], shut=shut, avoid=avoid) if ON_FOOT else None
        posts = posts if gone < count else []       # 这一群的刚才都打倒过了：就地转一圈看看，不再一个个站位走过去（20261229_162557 第 9 场，白走十八秒）
        self._square_up(minutes=30., aloof=True, grand=True,
                        count=max(1, count - gone), exact=len(spot.stands) == count,          # 刷新点有几个就是几只，不会多出来
                        goals=[self._post_way(post, shut, avoid) for post in posts], clear=self._clear, path=self._path, spot=self._here, unseen=partial(self._unseen, own, shut, avoid), scattered=self._scattered(own), post=self._post,
                        homes=[partial(self._ahead, at[:2]) for _, at in around], mine=len(own),
                        badges=[self.badges[name] for name in ours] or None, arms=self.arms, who=self.who, tell=self._hint, scouted=self.scouted, lean=play.LEAN - LIFT_DEG * self.raised, hatch_until=self.loop.soon_at() - self.zero)
        self.scouted = False                        # 只管刚到的这一场：在原地等重生的，冒出来的都是新的
        return ""

    def _loyal(self, seat=None):
        """上场的那位带着星云伊欧：人按左键它才跟着打，打的就是锁着的那一只，不按就不动。所以不用等来路看清，一直召在外面。
        seat 是现在几号位在场，不给就看一眼。在场的不是她（倒下了、没换上来、认不出）：跟着的是别人的奇波，会自己去打，照老规矩。"""
        if not (KEEP_OUT and ALONG and self.nebula is True and self.who > 0):
            return False
        return (self._on_field(guess=False) or self._on_field(guess=False) if seat is None else seat) == self.who          # 一眼没认出头像的，再看一眼

    def _asks_names(self):
        """玩的服只认简体的画面（日服打了汉化的），奇波的名字也要一只一只读懂了才打。"""
        return (server_trial.real(self.task), servers.HUNT) in servers.READS

    def _names_first(self):
        """要读懂名字的服，这一趟还一个都没读懂：会打到东西的键不发，自己的奇波也先收着，它在外面会自己去打。"""
        return self._asks_names() and not vars(self.task).get("_plain_names")

    def _pet_ready(self):
        """开打以前：来的路上小地图一路看清了没有特殊奇波，才把自己的奇波带着打；没看清的、旁边标着特殊奇波的，照旧先收好、亲眼看到收好了才动手。
        带着星云伊欧的一直召在外面，每回落了地都看一眼；只有一百多米内真看准过一只特殊的才收。以前小地图边上闪一下、骑过来那几秒没看够就收了，飞得高的整处打不到（20261230_062859 第 1、3 场）。"""
        if self._names_first():
            self.along, self.along_at = False, -math.inf
            return self._kibo_in()
        loyal = self.spotted is None and self._near(self._today() or ()) is None and self._loyal()          # spotted：刚才站着看的时候像是有一只，还没交给流程
        if loyal or ALONG and self.scouted and self._bare_of_specials():
            self._bring(loyal)
            return True
        self.along, self.along_at = False, -math.inf
        return self._kibo_in()

    def _bring(self, always=False):
        """把自己的奇波带在身边：右边写着「召出奇波」就按一下 Z。飞着、传送都跟着，隔一阵才看一眼。没带奇波的、认不出字的，照旧自己打。
        always：要一直在外面的，每回都看，几回没召出来也接着召。"""
        now = self.clock()
        if not ALONG or not always and self.no_pet >= NO_PET or now - self.along_at < (CALL_S if always and self.along else 0. if always else ALONG_S):
            return
        hint = str(self.task._hint_text() or "")
        stopped = lambda: always and (_paused(self.task) or self.loop.held)          # 点了停止、暂停的，后面一下都不按
        if always and "召出" in hint and "唤回" not in hint and not stopped():          # 刚下坐骑、刚收过的那一下游戏不理：没出来再按一回。中间那行字先等它换过来，不然又把它收回去了
            self.task._tap(play.key_for("pet"), .08)
            self.wings().sleep(.9)
            hint = str(self.task._hint_text() or "")
            self.record.row(pet="召出来", out="唤回" in hint)
        if "唤回" in hint:
            self.along, self.along_at, self.no_pet = True, now, 0
        elif "召出" in hint and not stopped():
            self.task._tap(play.key_for("pet"), .08)
            self.wings().sleep(.6)                  # 亲眼看到出来了才算：没出来的当成在外面，等下看到特殊奇波要收它，那一下反而把它放出来
            self.along, self.no_pet = "唤回" in str(self.task._hint_text() or ""), self.no_pet + 1
            self.along_at = now if self.along else now - ALONG_S + 6.
            self.record.row(pet="召出来", tries=self.no_pet)

    def _pet_words(self, frame):
        """这一张画面右边那行字：「唤回奇波」是在外面，「召出奇波」是没在。骑着的、没认出来的两样都没有。"""
        return "".join(box.name for box in self.task.ocr(.78, .66, 1., .8, frame=frame) or ())

    def _call_out(self, frame, t):
        """打着的时候隔几秒看一眼右边那行字：写着「召出奇波」的，它没在外面，当场召出来。换过人、它倒下了、放哨虚惊一场收回去的，都从这里补上。
        像有特殊奇波的那一阵、旁边真看准过一只的、刚收回去三秒以内的不召；点了停止、暂停的也不召。"""
        fight, now = self.fight, self.clock()
        if self._names_first():
            return
        if (now - self.called_at < (CALL_S if fight.pet else CALL_AGAIN_S) or fight.says != play.NONE or t - fight.stowed_at < CALL_S or self.loop.run["special"]
                or self.loop.phase not in ("watch", "fight") or self.loop.held or _paused(self.task) or self._near(self._today() or ()) is not None):
            return
        self.called_at = now
        words = self._pet_words(frame)
        if "唤回" in words:
            fight.pet = True
        elif "召出" in words:
            fight.pet = False
            if not (self.loop.held or _paused(self.task)):          # 认字的工夫里点了停止的，不按
                fight.call()
        self.along, self.along_at = bool(fight.pet), now

    def _stow_pet(self):
        """要去特殊奇波跟前、要跑开：先把自己的奇波收回来，它在外面会自己去打。打着的时候刚收过的，等右边那行字换过来再看，不然又把它召出来。"""
        if (fight := self.fight) is not None and 0. <= self.clock() - getattr(fight, "stowed_at", -math.inf) < 1.:
            self.wings().sleep(.7)
        self.along, self.along_at = False, -math.inf
        away = self.task._recall_kibo()
        if away and self.fight is not None:
            self.fight.pet = False                  # 已经收好了：打法那边看到特殊奇波别再按一下 Z，那是把它又放出来
        return away

    def _grab(self):
        """拿起快手，拿不起来返回为什么。"""
        try:
            quick = self.hands.quick()
            quick.__enter__()
        except work.Away:
            raise
        except work.Halted as halt:
            return str(halt)
        if why := self._first_try():
            quick.__exit__(None, None, None)
            return why
        if self._asks_names():                          # 头一次读懂奇波的名字以前，会打到东西的键一下都不发；以后每一只也都要读懂了才打它
            quick.asks, quick.strange, quick.knows = self._name_text, self._strange_name, not self._names_first()
        self.quick = quick
        return ""

    def _name_text(self, rows):
        """名牌上认出来的几块原字，奇波的名字是不是简体的：是，不是，说不准（None）。还一个都没读懂过的，日文的要读到两回才停整趟：认错一个字就停不值当。
        简体的要像得上一种奇波：片假名常认成「口」「力」，光看有没有汉字不行。"""
        text = "".join(rows)
        if game_locale._kana(text) or any(game_locale.detect(one) in game_locale.SERVERS for one in rows):
            if vars(self.task).get("_plain_names"):
                return False                            # 只是这一只：不打它，数到几只再停（_strange_name）
            self.odd_names += 1
            if self.odd_names >= 2:
                self.task._foreign_names = FOREIGN_NAMES
                return False
            return None
        name = "".join(re.findall(r"[㐀-鿿]+", text))
        if len(name) >= 2 and max((alike(one, name) for one in self.anyone.wanted | self.anyone.others), default=0.) >= .6:
            self.task._plain_names, self.dim_plates = True, 0
            return True
        return None

    def _strange_name(self, odd):
        """读懂过名字以后，又有一只怎么都没读懂（odd：是日文的），没打它。返回该不该停：日文的数总数，说不准的要接连几只都这样，草、光一挡也会认不出。"""
        self.odd_plates, self.dim_plates = self.odd_plates + bool(odd), self.dim_plates + (not odd)
        self.record.row(strange_name="日文" if odd else "说不准", odd=self.odd_plates, dim=self.dim_plates)
        if self.odd_plates < ODD_MOST and self.dim_plates < DIM_MOST:
            return False
        self.task._foreign_names = LOST_NAMES
        return True

    def _square_up(self, **more):
        """快手已经在手上，摆好这一场。哪种场合都一样的几样在这里：只普攻、不挑种类、放哨、记录写进这一趟的文件夹。"""
        team, policy = play.careful()
        self.trail, self.lied = (), None
        self.fight = play.Play(self.quick, team, policy, level=self.level, lookout=self._watch(), reader=self.senses.reader(),
                               diary=_Page(self.record, self.record.t(), self.number), names=self.anyone, alone=True,
                               tall={SPECIES[code][0]: metres for code, metres in self.tall.items() if code in SPECIES}, gaze=camera_check.view_yaw if self.no_ride is not None else None, pet=self.along, loyal=self._loyal(self.who), drops=self.drops, **more)          # 小地图上量镜头朝哪边，只有打群落的用：捡蛋、宝箱被缠上的还是老样子
        self.ui_at = self.clock()

    @staticmethod
    def _stands(spot):
        return spot.stands or ((spot.x, spot.z, None),)

    def fell_there(self, key):
        """这一处的，刚才在挨着的那一群跟前就打倒了几只。"""
        return sum(one == key and self.clock() - when < FALLEN_S for when, one in self.fallen)

    def _around(self, spot):
        """追到哪里都算自己的：这一群的，和单子上离它 NEXT_DOOR_M 米以内别的几群的刷新点。洞里的蝙蝠在两群中间来回飞，以前锁到了也嫌是别的群的不打，到了那一群又找不着（12-29 实机第五、六圈）。"""
        own = tuple(self._stands(spot))
        return (*((spot.key, at) for at in own),
                *((other.key, at) for other in self.plan.spots if other.key != spot.key for at in self._stands(other) if min(dist(at[:2], mine[:2]) for mine in own) <= NEXT_DOOR_M))

    def _post_way(self, post, shut, avoid):
        """走到站位 post 的问法，和 _ahead 一样。直着走得到的直着走；中间有水、有坎、有石头的绕几步：朝下一个拐弯走，还有几米照绕着走的算，末了多说一个数是到拐弯还有几米。"""
        lane, asked, cut = [], -math.inf, False

        def ask():
            nonlocal lane, asked, cut
            here, now = self._here(), self.clock()
            if here is None or not ON_FOOT:
                return self._ahead(post, sure=True)
            if now - asked > 2.:                    # 头一回问、中间去打了一阵回来的：从现在站的地方重新找怎么走
                straight = hunt_plan._walkable(self.data, here, post, shut, True)
                lane = [post] if straight else list(foot_lane.lane(self.data, here, post, shut=shut, avoid=avoid, most=hunt_plan.RUN_FAR_M))
                cut = False
                if not lane:                        # 绕不过去：再问细网格，最近能走到离它几米。隔着岩壁、站在崖底的，差得远就别走了（主人 12-29：「不用顶三回就走啊，不是能地形碰撞网格吗」）
                    near = self.patch.toward(here, post) if self.patch is not None else None
                    cut = near is not None and near[1] > CUT_OFF_M
                    lane = list(near[0]) if near is not None and near[0] and not cut else [post]
            asked = now
            if cut:
                return (*(self._ahead(post, sure=True) or (dist(here, post), None)), 0., True)
            while len(lane) > 1 and dist(here, lane[0]) < PASS_M:
                lane.pop(0)
            way = self._ahead(lane[0], sure=True)
            return way if way is None or len(lane) == 1 else (way[0] + foot_lane.length(lane[0], lane[1:]), way[1], way[0])
        ask.near = partial(self._ahead, post)
        return ask

    def _unseen(self, own, shut, avoid, stood, felled, by=None):
        """这一群的刷新点，还有哪个没看过：打倒谁的时候站在它旁边、转完一圈的时候离它够近又没东西挡着的，都算看过。返回走过去的问法，都看过了、走不到的是 None。"""
        here = self._here()
        left = [at[:2] for at in own if not any(dist(spot, at[:2]) <= (by or BY_M) for spot in felled) and not any(dist(spot, at[:2]) <= hunt_plan.SIGHT_M and self._in_view(spot, at[:2]) for spot in stood)]
        if here is None or not left or not ON_FOOT:
            return None
        for at in sorted(left, key=lambda at: dist(here, at)):
            if dist(here, at) <= CORNER_M and foot_lane.lane(self.data, here, at, shut=shut, avoid=avoid, most=CORNER_M):
                return self._post_way(at, shut, avoid)
        return None

    def _scattered(self, own):
        """这一群的刷新点是不是散得开、互相挡着：是的话，站在一个点上看不全。"""
        return any(dist(a[:2], b[:2]) > hunt_plan.SIGHT_M + 1. or not self._in_view(a[:2], b[:2]) for k, a in enumerate(own) for b in own[k + 1:])

    def _in_view(self, a, b):
        """站在 a，看不看得到 b 那里飘着的一只：从镜头那么高直着看过去，中间没有石头、柱子、坡挡着。"""
        ground, solids, gap = self.data.surface.at, self.data.solids, dist(a, b)
        if (low := ground(*a)) is None or (far := ground(*b)) is None or gap < 3.:
            return True
        for metres in np.arange(1.5, gap - 1., 1.):
            share = metres / gap
            x, z, y = a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share, low + EYE_M + (far - low) * share
            floor = ground(x, z)
            if floor is not None and floor > y or solids is not None and any(bottom < y < top for bottom, top in solids.intervals(x, z)):
                return False
        return True

    def _ahead(self, post, sure=False):
        """离那个站位还有几米、要往右转多少度（不知道朝哪边的是 None；sure：要照它转镜头，说不准的也是 None）。认不出自己在哪整个是 None。位置只用 here：定位是另一条线程在更新，前后两眼可能一眼有、一眼没有（12-23 22:38 实机，整趟停了）。"""
        fix, here = self.state(), self._here()
        if here is None:
            return None
        self._tread(here)
        look = self._facing(fix, sure)
        return dist(here, post), None if look is None else angle_diff(bearing(*self.data.pixel(*here), *self.data.pixel(*post)), look)

    def _facing(self, fix, sure=False):
        """镜头朝哪边（度），不知道是 None。小地图箭头是人脸朝哪边，正往前走着的才和镜头一致，这时候就信它，顺手记下来；没走起来的，信刚记下的加上自己转过的。
        sure：往站位走的时候问的，要照它转镜头。锁定带着镜头转过、记下的也旧了，就说不知道，不拿老箭头顶；不知道的、和刚走过的路差得太多的，照走过的路算，顺手记下来。
        水边、亮的地上箭头认不出，记着的又是锁定转镜头以前的：以前就这么背着它们走，一场从十三米走到四十七米，花了一百多秒（20261225_155555 第 18 场）。"""
        if (seen := self._seen_way()) is not None:             # 小地图上量出来的最准，站着、横着走、被锁定带着转都一样
            self.aim, self.aim_at, self.lied = seen - self.fight.heads.pan, self.clock(), None
            return seen
        look, trod, arrow = self._reckoned(fix, sure), self._trod() if sure else None, fix.heading is not None
        if trod is None or arrow and self.fight.strode() <= STRODE_S:           # 箭头认得出的，等它走起来就准了
            return look
        aim, free = trod
        way = aim + self.fight.heads.pan
        doubt = self._lying(fix.heading)
        if look is not None and not (free and abs(angle_diff(way, look)) >= (FLIPPED if arrow and not doubt else ASTRAY)):
            self.aim_at = self.clock() if doubt and free else self.aim_at           # 还在照记着的走，走得也对：别让它过了时，又去信那个箭头
            return look
        if arrow and look is not None and not doubt:
            self.lied = fix.heading
        self.aim, self.aim_at = aim, self.clock()
        return way

    def _seen_way(self):
        """打着的时候，从画面上小地图那块扇形量出来的镜头方向；量不出来是 None。"""
        way = self.fight.gazing() if isinstance(self.fight, play.Play) else None
        return way

    def _tread(self, here):
        """记一笔人走到哪了。刚转过大弯、刚横着走过、锁定刚带着镜头转过的那一会儿不记：人还没转过去，定位也慢半拍。"""
        now, since = self.clock(), self.fight.straight()
        since = math.inf if since is None else max(since, self.fight.heads.led_at) + STRODE_S
        self.trail = tuple(one for one in (*self.trail, (now, here, self.fight.heads.pan)) if since <= one[0] and now - one[0] <= TRAIL_S)

    def _trod(self):
        """照最近这一小段路，镜头没转过的时候朝哪边：(几度, 是不是放开了走的)。没走出去多远是 None。一边走一边十几度地转着的，每一步各减掉那时候转过的，再加起来。
        去掉挪得最远的那一步，剩下的也得是往那边去：定位跳了一下的，只有那一步是，人并没有走过去。"""
        steps = []
        for (_, a, _), (_, b, pan) in zip(self.trail, self.trail[1:]):
            step, way = dist(a, b), math.atan2(b[0] - a[0], b[1] - a[1]) - math.radians(pan)
            steps.append((step, step * math.sin(way), step * math.cos(way)))
        if not steps:
            return None
        (_, *leap), east, north = max(steps), sum(one[1] for one in steps), sum(one[2] for one in steps)
        far, rest, toward = math.hypot(east, north), (east - leap[0], north - leap[1]), math.degrees(math.atan2(east, north))
        if far < TRAIL_M or math.hypot(*rest) < SHAKE_M or abs(angle_diff(toward, math.degrees(math.atan2(*rest)))) > 45.:
            return None
        return (toward, far >= FREE_MPS * (self.trail[-1][0] - self.trail[0][0]))

    def _lying(self, heading):
        """小地图箭头刚让走过的路推翻过，还信不得：等它换了个数、又和记着的对得上。记着的方向旧了，没得比，就照旧信它。
        它会连着几眼停在一个错的数上（20261225_194221 第 5 场连着四眼 230.5 度），掉过头又信它，就来回转。"""
        now = self.clock()
        known = self.aim is not None and now - self.aim_at < AIM_S and self.fight.heads.led_at < self.aim_at
        if self.lied is None or not known or heading is not None and abs(angle_diff(heading, self.lied)) > SAME_WAY and abs(angle_diff(heading, self.aim + self.fight.heads.pan)) < ASTRAY:
            self.lied = None
        return self.lied is not None

    def _reckoned(self, fix, sure):
        """照小地图箭头、照记下的，镜头朝哪边。"""
        here, heads, now = self._at(), self.fight.heads, self.clock()
        if fix.heading is not None and self.fight.strode() > STRODE_S and not self._lying(fix.heading):
            self.aim, self.aim_at = fix.heading - heads.pan, now
            return fix.heading
        walked = here is not None and self.stood is not None and self._walked(here)
        if now - self.aim_at < AIM_S and (heads.led_at < self.aim_at if sure else now - self.off_at < AIM_S and not (walked and fix.heading is not None)):
            if self.aim is not None:
                return self.aim + heads.pan
            if walked and not heads.pan:            # 箭头认不出、又没记着的：没转过，走出去的方向就是镜头的方向
                return bearing(*self.data.pixel(*self.stood), *self.data.pixel(*here))
        return None if sure else fix.heading

    def _walked(self, here):
        """落地以后走开过没有：走了一会儿、走出去几米，小地图箭头才和镜头一致。"""
        return self.stood is None or self.clock() - self.off_at >= AIM_S or dist(here, self.stood) >= WALKED_M or self.fight.strode() > STRODE_S

    def _clear(self, way, metres):
        """从人这里往镜头的右边 way 度走这么几米，走不走得过去：没有坎、没有水、没有不许去的，也没有走得离这一群太远。认不出自己在哪、朝哪的，说不准，是 None。"""
        fix, here, seen = self.state(), self._here(), self._seen_way()
        if here is not None and seen is not None:
            a = math.radians(seen + way)
            return self._opens(here, a, metres)
        away = SQUARE and self.fight.askance()          # 人脸没朝着镜头那边：箭头不作数，只认记下的方向、走过的路，都没有就是说不准，不能说成走不过去
        look = None if here is None or away or self._lying(fix.heading) else self._facing(fix)
        if here is not None and look is None:           # 箭头认不出、刚被走过的路推翻过：照刚记下的方向
            self._tread(here)
            look = self._facing(fix, sure=True)
        if look is None or not self._walked(here):          # 刚落地还没走开，朝哪边没核对过：问的可能是另一边
            return None
        return self._opens(here, math.radians(look + way), metres)

    def _path(self, way, metres):
        """要走到镜头右边 way 度、metres 米外的那只跟前，对着碰撞网格先朝哪边迈：(右边几度, 到拐弯几米, 一共几米, 走到头还差几米)。已经在离它最近的地方了，头一样是 None。
        认不出自己在哪、朝哪的，出了那一片的，整个是 None。"""
        here, seen = self._here(), self._seen_way()
        if self.patch is None or here is None or seen is None:
            return None
        a = math.radians(seen + way)
        got = self.patch.toward(here, (here[0] + metres * math.sin(a), here[1] + metres * math.cos(a)))
        if got is None:
            return None
        points, short = got
        if self._baited(here, a, min(metres, BAIT_M)):
            return None, 0., 0., short, True
        left = foot_lane.length(here, points)
        if not points or short > 0. and left < 1.:
            return None, 0., 0., short
        spot = points[0] if len(points) == 1 else self._along(here, points, min(left, LOOK_M))          # 朝前面几米的地方走，不盯着脚边那个拐弯：一格一格地拐，人就一顿一顿的
        return angle_diff(bearing(*self.data.pixel(*here), *self.data.pixel(*spot)), seen), dist(here, spot), left, short

    def _baited(self, here, a, metres):
        """从 here 朝地图上弧度 a 那边走这么几米，会不会走进洞里首领的圈。已经在圈边上、往外走的不算。"""
        there = here[0] + metres * math.sin(a), here[1] + metres * math.cos(a)
        return any(dist(there, at) < far and dist(there, at) < dist(here, at) for *at, far in (self.patch.avoid if self.patch else ()))

    def _opens(self, here, a, metres):
        """从 here 朝地图上弧度 a 那边走这么几米，走不走得过去，有没有走得离这一群太远。"""
        stray = lambda at: min(dist(at, stand[:2]) for stand in self.anchor or self._stands(self.loop.spot))
        ahead = lambda far: (here[0] + far * math.sin(a), here[1] + far * math.cos(a))
        return stray(ahead(metres)) <= max(FOLLOW_M, stray(here)) and not self._baited(here, a, metres + 1.) and hunt_plan._walkable(self.data, here, ahead(metres + hunt_plan.CLEAR_M), self.land.shut)

    def _post(self):
        """人在哪、小地图箭头朝哪、落地时镜头朝哪、每个刷新点还有几米、在哪个方位。只写进记录，以后对方向用。"""
        fix, here = self.state(), self._here()
        if here is None:
            return None
        self._tread(here)
        degrees = lambda way: None if way is None else round(float(way), 1)
        return dict(at=[round(v, 1) for v in here], arrow=degrees(fix.heading), aim=degrees(self.aim), look=degrees(self._seen_way()),
                    spots=[[round(dist(here, at[:2]), 1), round(bearing(*self.data.pixel(*here), *self.data.pixel(*at[:2])))] for at in self._stands(self.loop.spot)])

    def _felled(self, fight):
        """打倒几只：最多是这一处的刷新点数，加上够数以后转圈又找到的。"""
        return min(fight.tally.kills, self.room + fight.more())

    def _put_down(self):
        if self.quick is not None and self.fight is None:           # 手拿起来了，这一场没摆好就出了错：先把手收掉，不然以后每一眼都在这里报错
            quick, self.quick = self.quick, None
            quick.__exit__(None, None, None)
            return
        if self.quick is not None:
            if self.along and not getattr(self.fight, "pet", True):     # 打到一半把奇波收回去了：下一处不能当它还在外面
                self.along, self.along_at = False, -math.inf
            try:
                self.parted = self._facing(self.state()), self.clock()                      # 收手的时候镜头朝哪边：接着召坐骑，先转过去
                if self.fight.scouted and not getattr(self.fight, "battling", False) and self.fight.says == play.NONE and not self.fight.lookout.sure and (here := self._at()) is not None:          # 打的时候也一直在看小地图：到这会儿还是看清了的，接着跑去下一处不用重新算
                    self.cleared = self.clock(), here
            except Exception as error:              # 号被挤下线、停止、付费画面：一问就抛。先把手收掉、键松开，该停的后面再问一次照样停（20261229_221305）
                self.parted, self.cleared = (None, -math.inf), (-math.inf, None)
                logger.info("收手的时候问不出镜头朝哪边：%s", error)
            quick, fight, self.quick, self.fight = self.quick, self.fight, None, None
            if self.fending:
                self.blows.calm(self.clock())
            self.fending, self.anchor = False, None
            self.up = (fight.brain.active or 0, time.monotonic()) if isinstance(getattr(fight.brain, "active", None), int) else self.up
            self.fallen = [one for one in self.fallen if self.clock() - one[0] < FALLEN_S] + [(self.clock(), self.whose[k]) for k in getattr(fight, "guests", ()) if k < len(self.whose)]
            self.aim = None if self.aim is None else self.aim + fight.heads.pan         # 这一场转过的度数记着，下一场从零数
            try:
                fight.release()
            finally:
                quick.__exit__(None, None, None)
            self._card("正在做", "")                    # 快手写着「正在打」，收起来就不是了
            if fight.struck_at is not None:
                self.blow_at = fight.blow[0]
                self.record.say(f"第 {self.number} 场「{self.name}」：一共看到 {fight.most} 只，数出来打倒 {self._felled(fight)} 只，"
                                f"按了 {fight.fingers.count} 下。{fight.end.text if fight.end else '没打完就停手了。'}")

    def _close_up(self):
        """快手的一眼。返回 (Look, 画面)。还手的时候（guard）拿的是另一种打法。"""
        if self.quick is None:
            self._renew()
            if not self._pet_ready():
                return self._blur(why=KIBO_OUT), None
            if why := self._guard_up() if self.loop.phase == "guard" else self._take_up():
                return self._blur("user", why), None
        if self.loop.phase == "watch":
            self.fight.scout(.1)                    # 走到站位、转着找、认名字、锁定都在这里面，一下都不打
        shot = self.quick.shot(self.seen_t, .12)
        if not self.task.enabled:
            raise TaskDisabledException()
        if why := self.quick.stopped():             # 用户按了暂停、看到付费的字、助手没按成：快手不会再动了，停下等人
            self._not_away()
            self._put_down()
            return self._blur("user", why), None
        if shot is not None:
            self.seen_t = self.got_at = shot.t
        if shot is None or not shot.ui:
            if self.clock() - self.ui_at <= DARK_S:
                return self._blur(), None           # 特效盖住一下是常事
            self._put_down()
            return self._glance()
        t = self.ui_at = shot.t
        fight, says = self.fight, self.fight.lookout.glance(shot.frame, shot.t)
        if says in (play.MAYBE, play.FOUND):
            if fight.pet is None:                   # 刚按过召出、还没看见出来没有：在外面的才收，没出来的再按一下反而放出来了
                words = self._pet_words(shot.frame)
                fight.pet = True if "唤回" in words else False if "召出" in words else None          # 这一眼让特效盖住了的，下一眼再认
            fight._stow(shot.t)                     # 这一眼比打法自己那一眼先看到：自己的奇波当场收回去，别等到下一拍
        reading, foes = self._read(shot.frame, t)
        felt = self._feel(t, reading, foes)
        if says not in (play.MAYBE, play.FOUND) and self._loyal(reading.active or 0):
            self._call_out(shot.frame, shot.t)
        targets, hp, why = fight.sight() if self.loop.phase == "watch" else fight.left(), self._health(reading), ""
        over = fight.end.why if fight.end is not None else ""
        if over in ("won", "fled"):
            targets = 0
        elif over in ("downs", "retreat"):          # 队伍打不下去了：由流程停下来，请用户补血
            targets, hp = fight.left(), 0.
            why = "队里有人倒下了，先停下。救起来、补好血再点继续" if over == "downs" else ""
        elif over in OVER:
            targets, why = None, OVER[over]
        elif not self.fending and (here := self._here()) is not None and self._astray(here):
            targets, why = None, "离它们太远了"
        elif fight.unread and not targets:
            targets, why = None, "它们头上的字一直认不出来，说不准是不是要打的"
        return self._told_of(fight.lookout, says, t, faint=fight.faint, **felt, worn=fight.tally.shed / 100., wears=t - fight.tally.worn_at if fight.tally.worn_at > -math.inf else None, fighting=fight.chased() or reading.in_battle, hp=hp, targets=targets,
                             counted=(self.number, self._felled(fight), fight.most), enough=fight.full(), why=why, empty=over == "none" and getattr(self.hands, "own", False) is True, high=over == "high", hurt=fight.tally.kills > 0 or fight.tally.drew), shot.frame

    def _not_away(self):
        """这只快手停了手。是因为他切走的就抛出去：等他回来就是，不能当成要停下来等人点「继续」。
        外服看到要花钱的字也抛：键都松了，整趟到此为止，不等他点继续。"""
        if getattr(self.quick, "away", False) is True:
            raise work.Away(work.AWAY)
        if (why := str(getattr(self.quick, "why", ""))).startswith(ai_control.PAYING):
            raise BackfillEnd(why.rstrip("。"))

    def _astray(self, here):
        return min(dist(here, at[:2]) for at in self._stands(self.loop.spot)) > LEASH_M
