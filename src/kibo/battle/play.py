"""打一场：拿最新一帧，有预警先应付，到点了再看其余的，决定，按。画面和手都跟 Port 要，自己不截图、不碰键鼠。

一个线程里轮着做。认字、认画面上的标记这些慢事，由 Port 放到别的线程里，循环只看它们留下的结果。
最要紧的一条：绝不能把特殊奇波打死。看到一眼就停手，再看一眼才下结论；小地图看不清的时候也不出手。
怎么结束都松开全部按键，返回 End。约定、哪些数是猜的、第一次实机怎么验，见 docs/spec/fight.md。
"""
from __future__ import annotations

import json
import logging
import math
import random
import re
import shutil
import statistics
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache, partial
from pathlib import Path
from queue import Queue
from threading import Lock, Thread
from typing import NamedTuple, Protocol

import cv2

from apmap.bsm import special_kibo
from apmap.bsm.calibrate import crop_roi, detect_minimap, roi_bounds
from apmap.bsm.locator import minimap_visible
from src.kibo import far_sight, run_pictures, screen_marker
from src.kibo.channel.scenes import BANNED_KEYS
from src.kibo.records import BEIJING

from .arms import CAP_M, FAR_M
from .blows import Blows
from .controller import Controller, Intent, Reading
from .heads import FRESH, VIEW, Heads, _apart, _side, assign, shift
from .hud import ELEMENTS, TRUST, UNREAD, BattleHud, frame_box, look, unread
from .policy import change, preset
from .profile import basic

logger = logging.getLogger(__name__)
notice_log = logging.getLogger("ok.kibo.notice")            # 只有挂在 ok 底下的才写进软件的日志
ROOT = Path(__file__).resolve().parents[3] / "user_data" / "fights"      # 只留本机
KEEP, CLIPS = 20, 20        # 记录留最近多少场；一份记录里，没打的、像特殊奇波的，各最多存多少张小图
PICTURE_BYTES = 64 << 20   # 盘慢时不能让六百张原图排着队等缩小。文字另算，诊断小图还可以多留一张 4K 原图
CLIP_RESERVE = 32 << 20
TRACE_FIGHT = False         # 只给本来就写本机记录的场次多记出手和收尾
# 动作 → (默认键, 中文名)。默认键取自客户端键位表。手只认这些名字，别的一律不发。没有合击：它和「对话」「采集」是同一个 F 键，
# 群落旁边常站着人、长着花，按下去打开的是对话。打小怪用不上，以后打首领要用，得先认右边有没有带 F 的那一行
KEYS = {"attack": ("mouse_left", "普攻"), "heavy_attack": ("mouse_left", "重击"), "skill": ("e", "星鸣技"), "ultimate": ("r", "星决技"),
        "command_kibo": ("q", "奇波技"), "counter": ("mouse_right", "反制"), "dodge": ("shift", "闪避"),
        "swap1": ("1", "换 1 号位"), "swap2": ("2", "换 2 号位"), "swap3": ("3", "换 3 号位"), "target": ("mouse_middle", "锁定"),
        "pet": ("z", "收起奇波"), "jump": ("space", "跳"),
        "forward": ("w", "往前走"), "back": ("s", "往后走"), "left": ("a", "往左走"), "right": ("d", "往右走")}
HURTS = "attack", "heavy_attack", "skill", "ultimate", "counter", "swap1", "swap2", "swap3"        # 这些会打到人，换人上场也甩一招
NOT_FOR_FIGHTS = {"", "esc", "enter", "tab", "alt", "win", "capslock"}
NONE, MAYBE, FOUND, UNSURE = "没有", "像有", "有", "看不清"      # 有没有特殊奇波

# 镜头低着头看（2026-12-27）：真地形画到那晚 15 场的画面上，低 12 度大多对得上。以前当它是平的，离得越远算得越高：地上的嘟噜算成一到三米，隔十米的小浮蝶多算两米，站着干等
TILT = True                 # 填假就是老样子：当镜头是平的
FOCAL, LEAN, PIVOT_M, ORBIT_M = 921., 12., 1.3, 4.2         # 一米远的一米高占几个像素；平时镜头低几度；镜头绕着离脚底几米的地方转、离那里几米（低 12 度时比脚底高 2.17 米、在人后面 4.11 米）
ROW_DEG = 17.               # 镜头每抬高一度，画面上边那一带的东西往下挪几个像素

# 下面这几个是猜的，第一次实机照记录量
NEAR = 22.                  # 属性圆标的直径到这么多像素（按 1080p）就算够得着。三张真图里贴着打的是 30 到 46
CLOSE = .6                  # 走不动了，但已经有 NEAR 的六成这么大，也当走到了：NEAR 要是定大了，不至于一下都不打
OTHERS = 9.                 # 打起来以后，比这还小的是远处另一群，不跟过去
TOO_HIGH = 15               # 敌人比队伍高这么多级就不打
LAG_MS = 120                # 从截图到键按下：取帧约 50，看画面约 10，迟疑约 40
HIDES = {"ultimate": 6.}    # 放完可能有过场，界面会藏起来，最多等这么久
# 没招惹过的（只有名牌、没有血条）怎么走近，也是猜的
REACH, TYPICAL = 160., .75  # 锁定的星比名牌低这么多像素就算够得着，这是名牌比身子高一米的：越近隔得越开，挂得越高也隔得越开。不知道挂多高的当 0.75 米（嘟噜），隔 120
TALL, EAVES, BACK_S = 1.9, 140., 4.5    # 名牌挂到这么高的，走到跟前就在画面外面；锁着往后退，最多退这么久，退到名牌低过这一行：再往上压着右上那排图标，字认不出来
NIGH, NIGH_S = 1.1, 2.      # 照名牌打的，它那块名牌放大到这么多倍才算够近；为这个加起来最多多走这么久。四趟真记录：1 倍以下的 89 刀空了 73%，1.12 倍以上的 130 刀空 28%。NIGH 填 0 就是老样子
PUSH, HUG, HUG_PX = True, 1.35, 20.     # 挥的时候按着往前不松；名牌放大到这么多倍、血条上的圆标到这么多像素，就贴着了，不用再往前。PUSH 填假就是老样子：站住再挥
RUSH_S, SPARED, RUN = .6, 1, 7.           # 离得远，隔这么久闪一下跑过去；留几格闪避躲招；闪着跑一秒走几米。RUSH_S 填 math.inf 就是老样子：一只最多闪一下，还要三格全满
ASKEW, CLOSE_BY, SWING_ROUND = 22., 4., .5      # 离它不到 CLOSE_BY 米、它又偏出这么多度：停脚这么久，等镜头跟过来再往前。跑得快、镜头转得慢，不停就绕着它转圈，永远贴不上去。锁着的平常就停在偏 12 到 18 度
ONWARD, RECALL_S = True, 12.            # 打倒一只马上去下一只已经看清的；这么久以内看清过的，直接转到那一面。ONWARD 填假就是老样子
LOOK_ON, DRIFT_S = True, .9             # 等着看清有没有特殊奇波的时候往前走，不站着；等单子上那一位上场的时候，一处最多往前走这么久。LOOK_ON 填假就是老样子
ASIDE, BY_HAND, LOOSED = False, 20., 3  # 单子外的不耽误单子上的：名字认准、离得还远的，不为它重新等两秒；血条上的圆标到这么多像素才算贴着人，顺手打；锁定跳到远处的它身上，一处最多解开几回。先关着：1500 场模拟一样快（6.44 对 6.40 秒一只），单子上的反而多漏（26 对 10 只）。填真就打开
NEWLY = 1.                  # 打起来以后，名牌放大到这么多倍（离人三米上下）的新来的也等满两秒再挥。填很大的数就是老样子：认出名字、看清 3 眼就挥
SPENT = True                # 只剩一口气、血条认不出来的，最后看到它以后又挨过一刀、剩的血还不够一刀打的：当它倒了，不再对着那里挥。原地可能马上冒出来一只特殊的。填假就是老样子：一直挥到说它倒了
HOLDS = .5                  # 血低下去要站得住这么久才算打着了：水面反光会读低一两眼，又弹回去。填 0 就是老样子，当场算
SHOVE = .8                  # 顶着血条的打了三秒没掉血，真的往前走这么久再打。填 0 就是老样子
PARKED = True               # 一秒内亮过星，血条又偏 10 到 20 度的，不推镜头：锁着就停在那里，推不动。填假就是老样子
FAR_UP, BARRED_S = True, 2.             # 说它太高、可还隔着六米以上的：走得过去就接着走近再说，走不过去的只等这么久就先放下。FAR_UP 填假就是老样子：一律站着等满 HANG
PACE, CLOSE_M = 3.6, 7.     # 一秒走几米，锁没锁着都差不多（实机 1.6 秒走 5.8 到 7 米，头半秒慢）；个子高的，离镜头这么近就算到了跟前，镜头在人后面四米
WALK, DULL = 9., 1.5        # 最多朝它走这么久；这么久没变近，多半顶着东西：都先挥几下试试
SWINGS, CLOSER, ROUNDS = 2, .7, 4       # 挥这么多下还没打着，就再走近这么久；一共走近这么多次
SHOWS = 1.4                 # 头一刀挥出去，多半这么久以内看得出打没打着：五趟真记录 37 回，到冒出血条、数到倒下，中间那一回 1.18 秒，26 回在 1.4 秒以内。这以前接着挥，别走开
CLICK, APART = .2, .04      # 连点：一下接一下隔这么久，松开到再按下至少隔这么久。一下按 45 到 75 毫秒，离四分之一秒的重击还远
LINGERS = {"skill": 4.5, "ultimate": 4.5}       # 技能放出去还会接着打，比挥一刀多算这么久
RELOCK = 8.                 # 旁边有精英、绕开以后，这么久以内认出过星的才再锁
NEAR_M = 7.                 # 到了跟前，离镜头大约几米：比两块名牌谁近的时候用
DODGES, PUT_OFF, BALKS = 2, 2.5, 3              # 旁边有单子外的精英、绕开这么多回还不敢挥的，先放下这么久，回头再打一次；整处一共放下这么多回，再有就不去了
ABREAST = 20.               # 单子外的精英，名牌没比要打的低出这么多像素，就算站得差不多近
LAST = .08                  # 一段打完，刚定下来的那一刀最多再等这么久：从定下来到按下去是 20 到 60 毫秒
HANGS, EYE_M, BOOM_M = 29., 1.45, 4.2   # 名牌上的字比它挂的地方还高这么多像素，名牌放大几倍就跟着乘几倍；镜头比脚底高几米、在人后面几米。都是照真记录量的
BADGE, PLATE_M = 120., 30.  # 血条上圆标的直径（像素）乘上离镜头几米，差不多总是这么多；隔这么远名牌早看不到了
HIGH_M, SKY = 3.35, 200.    # 离脚底超过这么多米就够不着：真记录里打中的最高三米三，对着天上白挥的 31 刀最低三米三九；名牌看不到、星又高过画面上这一行的，也当太高
STAND, YIELD, HANG = (2., 3.5), 1.5, 8.         # 等它降下来的时候，停在它前面几米到几米；一次最多往后退这么久；一共等这么久还不降，就放过它（老样子；现在看 HOVER）
UPCLOSE, UP_SIZE = 3.5, 1.12            # 离人这么近、或者名牌放大到这么多倍，才说得出它太高：再远的一律走过去再说（12-27 那晚等了 178 秒，118 秒它还在三米半以外）。UPCLOSE 填 math.inf 就是老样子
CAP_HIGH, CAP_SURE, SKY_LOW = 3.3, 2.8, 200.    # 到了跟前，离脚底超过 CAP_HIGH 米的不挥；CAP_SURE 以下的一定够得着，两个中间的先挥两刀，都空了就也当太高。打中过的最高二米八。看不到名牌的，星高过 SKY_LOW 这一行才当太高
REMOTE_S, REMOTE_Y, BACKED_S = 4., 130., 1.2           # 锁上了、星在画面高处，名牌却一眼没见过：多半是二十多米外、坡上的一只（12-28 实机第 1 场），不是飞在头顶。先朝它走这么久；真在头顶的，走两步星就从画面上边出去。填 0 就是老样子：站住往后退
BRIM = 90.                  # 名牌最后在画面这一行以上、又看不到了：从上边出去的
VAGUE_S = 4.                # 隔得远、看着又太高的，朝它走了这么久还没走到跟前：就当真的太高
BOBS = .5                   # 正挥着，它往上飘一下、不到这么久的，不停手：以前一过线就停，第二刀常常没了
HOVER, HOVER_AGAIN = 2., 2.5             # 到了跟前还太高：最多等这么久就先放下，去打别的；走以前再看它一眼，还高就只再等 HOVER_AGAIN。HOVER 填 math.inf 就是老样子：等满 HANG，按「许不许挥」算，常常拖到十六秒
HASTE = True                # 省掉用不着的停顿：往站位走的时候小地图糊一下不站住，还远就闪着跑；刷新点就这么几个、都倒了的，转圈快一点，不走回去转第二圈，也不按锁定找；锁着的那只名牌出了画面又露出来，还算它。填假就是老样子
NEAR_SIZE = 1.12           # 来路看清了的，名牌放大到这么多倍才算到了刀口边：1 倍的还有七八米
KEEP_ON, TRY_S, TRIES = True, 3., 3   # 够数以后锁着一只看不清是谁的，放手以前先弄清楚：带着自己的奇波、来路看清了的，站着隔空打这么久；个子高的锁着往后退，让名牌露出来。一处最多为几只这样。KEEP_ON 填假就是老样子：看 SHY_S 秒就放
ASIDE_TALL, BESIDE_S = .6, 6.           # 来路没看清的，个子高的名牌偏开得比它高出星的这么多倍还多，说不准是不是它的：往后退才露出来的，这么久以内不认；认了的，不让自己的奇波隔空打。ASIDE_TALL 填 math.inf 就是老样子：偏二百二十像素以内都算它的
ESCORT = True               # 带着星云伊欧、上场的就是她：天上的、隔着沟的不换人去打，站在原地让它打（它够得着三十米、头顶上）；来路没看清、看清了它头上没写 SPECIAL 的也一样。填假就是老样子
NEARBY, CENTRE_S = 1.3, 2   # 一近一远两块单子上的名牌：近的那块大这么多倍以上，先转过去对正、再按锁定，最多对这么多回。以前按了锁到远的，追出去十来米，近的再没找到。NEARBY 填 math.inf 就是老样子：先打靠正中的
FAR_KIN, FAR_PX = 6, 11.    # 顶着血条、圆标接连这么多眼认准了，单子上哪一种都没有（读到过一眼对得上的就不算）：还隔着六七米以上（圆标不到 FAR_PX 像素）、也没在咬人的，不走过去打，锁着的放掉。填 math.inf 就是老样子：看到了就去打
ALIEN_HP = 20.              # 数成倒了以后，旁边冒出来一条掉过血的：圆标认准了、单子上哪一种都没有，血还剩百分之这么多以上的，不当成「刚才那只没倒」。只剩一口气的圆标常常认错成火（几趟里八回，血都不到 14），照旧
SHY_S = 1.2                 # 只数够了以后，锁着一只看不到名牌的，最多看它这么久：是锁定自己跳过去的，不去追
HANDY_SIZE = .85          # 名牌放大到这么多倍的，离人七八米以内
HANDY_M = 8.                # 锁定挑中了单子外的小怪、离人这么近的：顺手打掉，不解开重锁（主人：宁愿错杀，也不要漏杀）。解开了，锁定多半又挑中它，12-29 实机第 11 场为它转了二十多秒。精英、特殊的照旧不碰。填 0 就是老样子
BACK_M = 8.                 # 收场以前离这一群超过这么多米，走回去再转一圈。填 math.inf 就是老样子：打倒过的不走回去
REAR, SKIED = 1.2, 240.                 # 只数没够、高处又看清过一只没打的（名牌高过画面上 SKIED 这一行）：走以前转过去、往后退 REAR 秒再看它一眼。走近了，飞着的就从画面上边出去，转多少圈都看不到。REAR 填 0 就是老样子
LOWLY, FAIRLY = 360., 240.  # 名牌低过画面上头一行的，离地都低（真记录 93 眼，最高不过三米）；在两行中间的六成够得着，再高的四成不到
SOARS, SWAPS = 1., 3        # 锁着的飞得太高，这么久还没降下来，眼前又有低一截的，就换去打它：等满一秒的，近一半还要再等七秒以上；倒下一只以前最多换几回
FUTILE = 30.                # 这么久一只没倒、一滴血没掉，眼前又只剩太高的、打不中的，就算了
ROAM_M, HOME_M = 15., 12.   # 锁上的离最近的刷新点超过这么多米，就是别的群里的，不追；只数没够、人离站位又超过这么多米，走回去再看一圈
QUIT_S, NEXT_M = 8., 12.   # 打倒过、还没够数的：最后一只倒下、最后看到够得着的以后，过了这么久就走；转完一圈没有的，下一个站位在 NEXT_M 米以内的不再去（站在这里就看得到那边），也不走回去。真记录：上一只倒下 5 秒以内走到站位的，31 回里 13 回又打到；转过一圈再去下一站的 18 回一只没有，走回去的 10 回也一只没有，花了 156 秒。QUIT_S 填 math.inf 就是老样子
FROM_FIRST, LATE_LOOK_S, LATE_MORE_S, LATE_GAP_S, HERE_S = False, 2.5, 2., 6., .5     # 每只从自己倒下算十分钟，先来的时候后几只还没出来（late_until）：转完一圈没有的，隔 LATE_LOOK_S 秒原地再找，一直到该出来的那一刻再过 LATE_MORE_S 秒；这一阵里、连同过后 LATE_GAP_S 秒（重生自己会晚零到六秒），开打 HERE_S 秒以后才露面的一律满两秒才动手。FROM_FIRST 只管在跟前等后几只（late_until），不要打开：打着的时候小地图不画图标，这时候冒出来的特殊奇波防不住（2100 场打到 31 场，十秒里一下都不挥也还有 1 场）。流程改成照末一只倒下算，到了先站着看满再打（hunt_loop.FROM_VISIT）；收紧（hatch_until）一直管着
LOOT, OWED_S = True, 1.5    # 照左边的掉落（尤尼）补数打倒几只；血条数的一直比掉落少，等这么久才补。LOOT 填假就是老样子：只看血条
LOOT_DOWN, DOWN_S, ALIVE_S = True, 3., 10.   # 血条数的已经够了，左边的掉落却一直（这么久）少，照掉落改没够：再仔细找一圈，每一面按一下锁定。一场只改一次；没找到、最近 ALIVE_S 秒也没有谁还剩三成血的，改回来，不为它再跑一趟。LOOT_DOWN 填假就是老样子：只往上补，不往下改
DRY_KILLS, DRY_BOUTS = 6, 3   # 「尤尼」一天有个头，拿满了左边就不再出这一行（20261231_155946 打到第 98 分钟起一行都没有，过了凌晨四点又有了）：接连这么多场、一共打倒这么多只，一行都没出过，就当今天拿满了，只照血条数，不照掉落改。又看到一行就接着用。DRY_KILLS 填 math.inf 就是老样子
LEAVE_FULL, DROPS_S, STAYS_SIZE = False, .9, .85         # 够数了、凭据齐了（_all_down），就马上走，不转那一圈。先关着：照三小时的真记录量，一圈平均只省 10 秒，不到定好的 15 秒（fight.md「第七轮」）。填真就打开。倒下以后这么久掉落才冒得出来；名牌放大到这么多倍（离人七八米以内）的才算在近处
ON_US = True                # 打完以前先问有没有凭据说还有一只在打我们（_on_us）：有就不算完，接着找、接着打。填假就是老样子：只数够了、转一圈没看到就走
LAGS, BITES, VEXED, VEXES = 1.5, 6., 20., 1       # 都倒了以后，技能栏过这么久还没变回来才算；掉血、伤着没倒的，这么久以内作数；为它从头到尾最多耗这么久、最多退开再找几圈
STEER = False               # 先关着：模拟里不快，也没更稳（一千场里误伤差不多，每只还慢 0.2 秒），真游戏里锁定专挑正中的，也许不一样，填真试试。锁到单子外的小怪身上，眼前又看得到单子上的：解开以后不横着挪，马上转向单子上的那只走过去，走近了再锁。填假就是老样子：横着挪 0.7 秒再锁
STRAY_S, AFTER_S, AFTER_WALK = 20., 8., 2.5     # 这么久以内还看到过，才往那边追；追着找一共最多花多久、头里走多久
DASH_ON = 6.                # 打起来以后，离下一只这么远就闪着去。主人的手感大约是 3.5，会不会冲过头模拟量不出，实机第二轮再改
DASH_M, DASH_TO = 6., 12.   # 离它这么远才值得先闪一下再跑；闪一下加上跑，最多要这么长一段路没有坎、没有水
NAMING = 1.5                # 旁边有单子外的，锁一块还没认准名字的以前，最多多等这么久
NAMELESS = 6.               # 这么久认不出名字就不打它
PLAIN, PEER = 20., 8.       # 血条上的圆标有这么大才认得清：十来个像素时颜色被中间的白图案冲淡了；为一条来历不明的，走过去加看清一共最多花这么久

SLOW = .11                  # 预警每一帧都看，其余的隔这么久看一次
SCOUT = True                # 飞过来的路上一直看着小地图、没有特殊奇波的图标（百米外就亮）：早就站在这里的，名牌上看清三眼没写 SPECIAL 就打，不再等满 SETTLE。填假就是老样子：谁露面都等两秒
STEADY_ELITE, BIG_PX, BIG_GAP_S, BIG_PX_OFF, HIGH_S, HIGH_HP = True, 30., .6, 200., 1.5, 40.     # 精英的长血条读数会乱跳（八成的一只读成 100、28、97、32、16），一只能数成好几只、每跳一回又从头等两秒。来路看清、左边的掉落也看得清的时候：圆标这么大的、读成精英的，不见不到 BIG_GAP_S 秒、挪不到 BIG_PX_OFF 像素又露出来还是它；血取最近 HIGH_S 秒里最高的；不见了、最近还剩 HIGH_HP 成血以上的不算倒，等掉落说话。填假就是老样子
GAZE_S, OFF_DEG, LEAP_DEG = 2., 4., 20.          # 小地图上量出来的镜头方向：这么久没再量到就不信；和记着的差不到 OFF_DEG 度的不改（量的时候自己会跳一两度）；差 LEAP_DEG 度以上的，连着两眼一样才信
ROUSE_S, SIC_S, SIC_M = 1., 6., 18.             # 带着奇波的时候，还没走到跟前就隔空挥一下，它才会去打锁着的那只：隔这么久再挥，奇波技隔这么久再放，离这么近以内才算。ROUSE_S 填 0 就是老样子：走到跟前才挥
NEARER_M = 2.                                       # 打倒一只的时候，离挨着的那一群的刷新点比离自己的近这么多，就是那一群的
BRAWL, HEW_S, JAMMED = True, 2.5, 3                   # 来路看清了的：单子外的精英贴上来照打（BRAWL 填假就是老样子，解开、绕开）；挡着路的一回打这么久；一场最多这么多回
PATIENT_S = 4.                                      # 让奇波打着天上那只的时候，这么久没见它掉血，才换个人试试：换了人，跟着的也换成那位的，不一定够得着
BLIND_S = .25                                       # 锁着的那只名牌在画面外面、一眼没见过：锁上这么久，就当是要打的，让自己的奇波去打
ROAD_S, ROAD_LOST_S, BLIND_M, PERCHES, SHOVED_S = .35, 1.5, 8., 3, .8          # 打着的时候隔这么久对着碰撞网格重找一回路；这么久没在走，剩几米从头算；看不出隔多远的当这么多米；走不到跟前的，锁定它让奇波去打最多这么多回；网格上说到头了的，顶这么久没变近就算走不动
AMISSES, AMISS_PX, AMISS_S = 3, 150., .8            # 锁错了换回来最多几回；名牌离星横着这么远，才说不是它的；上一下锁定以后隔这么久才能再按
HELPED = 2.5, 220.                                  # 自己的奇波也在打的时候：数成打倒的，这么久以内、离那里这么多像素以内又冒出掉过血的，才当成没倒
COUNT_KIN, PART_PX, PARTS = True, 14., 4            # 圆标一直对不上单子的不算只数（COUNT_KIN 填假就是老样子）；圆标有这么大才说得准只有一半；这么多眼
SNAG_S, MOVED_M, BIDE_S, BIDE_MOST_S = 1.6, .8, 2.5, 8.         # 按着走、这么久没挪出这么远就是顶住了；站着让自己的奇波打锁着的那只这么久，打着了的最多到这么久
LOOSE_M = 9.                                       # 只数没够的时候，锁着的那只离刷新点多远以内还追，比 ROAM_M 多这么些
RECHECKS = 2                                       # 走以前为没看过的刷新点最多多走这么几回
SKIRT_S = 1.3                                      # 锁着、到了跟前，挥了这么久血一点没掉，就当中间有东西挡着，横着绕一步
SWIFT_AIM, STILL_DEG, NEXT_BY_M = True, 2.5, 5.                   # 来路看清了的：锁上就让自己的奇波打，不等镜头停、名字重认；倒了一只直接转向还没打的刷新点（填假就是老样子）；镜头挪了不到这么多度算没在转
EASE_S = 5.                                        # 来路看清了的，落地这么久以内不为又看到一只从头等两秒
HOVER_SHORT = 5.                                    # 只数还没够、又有自己的奇波能打天上的：多等到这么久，让它一直打。隔着树、隔着坡，头几下常常打不着（20261229_183808 第 16 场，两秒就放下，漏了）
SICCED = .15                                    # 奇波正在打天上那只的时候，等的钟只走这么快：平常等半秒就放下它
BACK_OFF_S = 1.                                 # 锁定暗中抓着头顶上那只：往后退这么久看看是谁
LOOSE_S = .8                                    # 按了解开，隔这么久镜头才推得动（12-29 实机：半秒的那几下还是白推，一秒的都成了）
SWING_S = 1.2                                   # 转了大弯、还没量到转过去：最多站着等这么久；刚下坐骑这么久以内推不动，是游戏还没缓过来，不是锁着谁
EDGE_X = 60.                # 名牌正中离画面左右边不到这么多像素的，只露了一角
POPS_S, RIM = 1.2, (200., 150.)         # 转完镜头、锁定带着转、落地以后这么久以内露面的，靠着画面左右、上边露面的：是本来就在那儿、刚转进来的。都不是、又已经在跟前的，当成刚冒出来的，照旧等满 SETTLE
STEADY_S = .6               # 名牌露面这么久以内，量出来比 NEWLY 小的，就不算「刚在眼前冒出来」。填 0 就是老样子
WATCHED, WATCHED_S = 3, .3  # 镜头在动、可它露面以前那个方向已经看过这么多眼、这么久都没有它：也是刚冒出来的。0 眼就是老样子
SETTLE = 2.                 # 开打前要一直看清没有特殊奇波这么久：图标比奇波晚一会儿才出来
GLANCES = 18, 3, 5          # 打起来以后图标不显示，等不来：新冒出来的血条、名牌，各看这么多眼都没有 SPECIAL，就算看过了；还是名牌时就看过的，换成血条以后再看这么多眼：也可能是旁边那块的
STOW_S, SKIRTS = .06, 2     # 收奇波那一下按多久；一只身上最多横着绕几回
JUMP_S = .06                # 跳一下按多久：按久了是召坐骑（三分之一秒以上）
SWEEP_LOCK = True           # 只数没够、转完一圈没看到名牌的，每一面都按一下锁定找远处的（填假就是老样子：只按一下）
CUT_NEAR_M = 6.             # 走不回刷新点的时候，离它这么近以内就在原地找一圈，再远的先走
EARLY = .4, .85             # 落地后这么久以内按的锁定，过了这么久星还没亮，就当没按上
ANEW_S = 1.                 # 星灭过、说不准换没换人的，来路看清了又带着自己的奇波：过这么久就当成刚锁上的接着打（填 math.inf 就是老样子）
PEEK, UNDERFOOT = 5., 600.  # 锁着的那只名牌、血条让树枝挡住了，绕着看最多这么久；星低过画面上这一行，就是已经在跟前了
STALE, BLIND = .13, 1.      # 这么久没拿到新画面先松手；这么久看不到战斗界面就停下
STRIDE_BLIND = .4           # 慢电脑上，往前走着的最多闭着眼走这么久（一米五上下，_open 往前查了两米）。填 STALE 就是老样子：一过 0.13 秒就站住
CALM_S, CALM_LOOKS, ALERT_S = 3., 6, 8.         # 跑开的时候，这么久、至少这么多眼没看到谁跟着，才算甩开了（真记录抽成一秒一张，看四眼会把还追着的当成甩开了）；光有预警，亮着、闪着这么久没歇过一秒，没看到一条血条、没掉一滴血，多半是灯、是红花
HURT_HP, SWEEP_M, BARE = 95., 5.5, 18  # 掉过血的血条不是刚冒出来的，头上看清 GLANCES[1] 眼没写 SPECIAL 就行，不用等满两秒、看满十八眼；正锁着一只看清了的、就在跟前，离人 SWEEP_M 米以外的那几条碍不着这一刀。十几只围着时，四五条血条一闪一闪，照老办法永远凑不齐（12-28 实机：161 秒只挥 21 刀）。满血、没见过名牌的血条看 BARE 眼（试过 8 眼：两千种摆法里又有两种误伤，不划算）。HURT_HP 填 0、SWEEP_M 填 math.inf 就是老样子
CROWD, CALM, FELL = 3, 12, 6  # 人堆：打起来以后，一秒多里跟前有 CROWD 条以上顶着血条的。血条你挡我、我挡你，一条一条数「看够没有」永远数不齐，改看整个跟前：接连 CALM 眼（约一秒半，刚倒下一只的再看 FELL 眼）里，离人 SWEEP_M 米以内的每条血条头上都看清了、都没写 SPECIAL，就许挥；贴着刀口的名牌照旧要看清、满两秒。看到一眼 SPECIAL 照旧当场停、从头数。CROWD 填 0 就是老样子
LOST = GONE = 1.2           # 这么久没看到敌人，才去找；一条血条不见了这么久，才算没了
BLINK = .35                 # 满血的血条不见了这么久以内又看到，还算是它；再久就当成新来的
FAINT = 18                  # 血剩到百分之几以下，不见了就可能只是认不出来。小怪低于约 8%、贴着脸的精英低于约 17% 就认不出
STUCK, STRIDE = 2., 2.      # 走了这么久没有变近就是卡住；按满三秒游戏会自己一直往前跑，所以两秒松一次再按
CHASE = 20.                 # 追一只最多追这么久
SQUARED_S = .8              # 往前走了这么久，人才转到镜头那边
STROLL, AMISS_M = 1., 4.     # 松开往前走这么久以内，还算在走；不知道朝哪边、走着走着比最近的时候还远了这么多米，就是走反了
MISS = 12.                  # 打了这么久对方几乎没掉血就停
HOPPED_S = .6               # 锁定自己换了一只以后，隔着远的先停这么久
SHY, TRY_M = 2., 10.     # 隔着远打了三秒没打着，先走近这么久再试；顶着血条、飞得高的，走近到这么多米以内才拿它试谁够得着
LEGIBLE = 9.                # 顶着血条的，走到这么多米以内才打：头上的 SPECIAL 十米以内才有，再远没写着不说明什么
FIT, STAND_S, CALL_S, LOOK_S = 40, 4., 6., 1.        # 指定的那一位血低过百分之几就不换她上：再低一点，流程就要停下来等人补血；没看清、还没开打，最多为她站这么久；能叫了，最多等她上来这么久；远处顶着血条的走近了，再看这么久才换
SLOG, SLOW_S = 15., 30.     # 挥满这么久没倒一只，照掉血的快慢打倒一只要这么久以上：打得太慢。录下来的 33 只，最慢的挥了 6.8 秒；一圈十分钟二十来只，每只摊不到三十秒
BITE = 5.                   # 有一下就掉了百分之这么多：她够疼，慢是因为老打不中
PRESS, LIT = 1.2, .6        # 「锁定」按过以后隔这么久才再按：锁着的时候再按是解开。按下到白星停稳要半秒
SLIVER = 9.                 # 血剩不到百分之这么多的，多半是照那条灰槽认的（hud._stub）
HAILED = 3.5                # 按了「锁定它」、星却认不出来：多半已经锁上了，这么久以内不再按，照着名牌走过去
PROBE_S, SHADY = 1., 20.    # 够数、转完一圈都没有，再按一下锁定，等这么久看星亮不亮；不该打的这么久以内露过面，就不按：多半挑到它
HOLE = .4                   # 两眼之间隔了这么久，是中间没在看（流程让停一会儿、过场）
WAKES = 1.5                 # 挨了一刀，自己的血条最晚过这么久才冒出来：精英的实机上有过一秒零四
DIZZY = .45                 # 星不见了这么久才算真的没了：刀光会盖住它一下。锁定自己换一只的时候，实机上灭了 0.5 到 0.9 秒
BLOTTED = .34               # 从最后亮着的那一眼到又亮的这一眼，不到这么久的当刀光。再久就可能是它倒了、锁定就近换了一只，中间没看到灭（程序卡了一下）的也算：重新看清是谁才接着挥。真记录里只漏一眼的 107 处，101 处不到 0.33；一下跳出三百点以上、准是换了一只的，最短 0.37
SKEW_DEG = 20.              # 转着找的时候，量出来离该看的那一面差这么多度以上的，不算看过，补转过去。填 math.inf 就是老样子，转几下算几面
FACES, GLANCE = 5, .7       # 转几面算一圈（一面看得到九十度，转七十二度）；转过去以后，最多等这么久看清这一面有没有名牌
RANKS = 5.                  # 只打追着人咬的：知道队伍几级的，头一刀以前最多等这么久，认清血条上写着几级
EXTRA_S = 30.               # 只数够了以后，照样转一圈看旁边还有没有，看到的接着打。过了这么久就不再转头找，眼前看得到的照打，整处最多打多久由流程管（150 秒）。填 0 就是老样子：看一眼没有就走
PEEL_S, PEELS = 1., 3       # 够得着、却因为有块名牌上面那一行让画面的边、图标挡着不许挥：等这么久就锁着往后退几步，让它露出来；一共退几回，挥过刀重新数
BIG = 1.6                   # 名牌放大到这么多倍的，就在跟前几米
RILED_S = 1.5                # 挨打了，单子上那一位等了这么久还没上来：不等了，用在场的打
SORE = 15.                  # 单子外的精英追着打，血掉了这么多（百分之几），才还手
STRAY = 5.                  # 单子外的精英甩不掉，这么久没看到单子上的就走，不留下来打它
SPARES, SIDLE = 3, .7       # 锁上的不是要打的，解开过这么多次，就不再靠它找了；两倍这么多次还是，就不打了。每次往旁边挪这么久再试
AGAIN_S = 8.                # 转了一圈没有，站着等这么久再找一遍：可能快重生了
HELD_UP = 15.               # 走到跟前了，却一直有新的冒出来、动不了手，这么久就不打了
SOUGHT = 8                  # 从头找了这么多回都没打着，就当转完了
ARRIVED = 4.                # 离群落的站位这么近就算走到了。定位慢半拍，说还有四米时多半只剩两米
SAID = {"won": "这一群打完了。", "fled": "没打完，还有几只跑开了，附近没再找到。", "none": "转着看了两圈，没看到能打的奇波。请走到一群奇波跟前，再点一次。",
        "special": "出现了特殊奇波，已经停手，没有再打。", "unsure": "小地图一直看不清，不知道有没有特殊奇波，不敢打，停下了。",
        "stuck": "朝它走过去的时候卡住了，前面可能有坡、有水，或者有东西挡着，停下了。", "miss": "打了一阵，对方几乎没掉血，停手了。",
        "health": "看不清队伍的血量，没有开打。", "blind": "看不到战斗画面了，已经停手。", "boss": "碰上首领了，先撤。",
        "strong": "这一群的等级比队伍高太多，不打了。", "downs": "倒下的人太多，先撤。", "retreat": "血太少了，先撤。",
        "timeout": "时间到了，还没打完，先撤。", "mixed": "要打的和别的奇波挤在一起，怎么都分不开，怕打错，不打了。",
        "busy": "跟前老是有新的冒出来，每次都得先看清有没有特殊奇波，一直没法动手，不打了。", "high": "它们飞得太高，够不着，先不打了。", "halted": "已经停下了。", "hidden": "一直在挨打，却看不到是谁在打，先撤。",
        "unread": "眼前有奇波，可是头上的字、血条上的圆标一直认不清，说不准是不是要打的，没敢打。"}
AWAY = ("boss", "strong", "downs", "retreat", "timeout", "miss", "unsure", "stuck", "hidden", "mixed", "busy", "high")      # 这几种结束时敌人还在，要跑开


def key_for(action, overrides=None):
    """动作换成按键。玩家改过键的写在 overrides。改到会打开付费页面、菜单、别的程序的键上时拒绝。"""
    default, name = KEYS[action]
    key = str((overrides or {}).get(action, default)).strip().lower()
    if key in BANNED_KEYS:
        raise ValueError(f"「{name}」被改到了会打开付费页面的键上，不能按")
    if key in NOT_FOR_FIGHTS or re.fullmatch(r"f\d+", key):
        raise ValueError(f"「{name}」被改到了会打开菜单的键上，不能按")
    return key


def careful():
    """群落循环用的打法：(队伍档案, 策略)。只普攻，挨打了只挡、只闪，倒下一个就撤。
    技能一放好几秒收不回来，奇波技放出去的奇波会自己接着打，换人上场也会甩一招：要是这时候冒出特殊奇波，手停了它们也停不下来。"""
    one = basic()
    one = replace(one, order=(), moves={slot: one.moves[slot] for slot in ("attack", "counter", "dodge_forward")})
    return (one,) * 3, change({"swap": False, "ultimate": "不放", "evade_with_skill": False, "stop_downs": 1})


class Shot(NamedTuple):
    frame: object
    t: float                # 截图时刻，和 Port.now() 同一个钟
    ui: bool                # 队伍栏和技能栏都看得见（hud.fighting_ui）
    asked: float | None = None      # 什么时候去要的。比 t 早得多的，是在路上卡住过，可能是老早以前的样子


@dataclass(frozen=True)
class End:
    why: str                # SAID 里的名字
    text: str               # 直接给用户看
    seconds: float = 0.     # 从第一次出手算起打了多久，一下没打是 0
    kills: int = 0          # 数出来的，是估的
    downs: tuple = ()       # 倒下过的是几号位
    presses: int = 0
    lag_ms: int | None = None       # 从画面到按下的中位数，故意等到那一刻才按的不算
    folder: str = ""        # 这一场的记录在哪


class Port(Protocol):
    """战斗用的眼睛和手（AIControlTask 里的快手）。发不发得出去由它把关，这里不重复。"""
    def now(self) -> float: ...
    def stopped(self) -> str: ...                   # 为什么得停：用户叫停、别的任务要用、后台桌面断了、看到付费的字。空串是接着打
    def shot(self, after: float, wait: float) -> Shot | None: ...      # 比 after 新的一帧，最多等 wait 秒
    def down(self, name: str) -> bool: ...          # 按下 KEYS 里的一个，已经按着就不重复发。认不出战斗界面、助手说没按成，都返回 False
    def up(self, name: str) -> None: ...
    def turn(self, degrees: float) -> None: ...     # 镜头往右转多少度
    def release(self) -> None: ...
    def aside(self, every: float, job) -> None: ... # 别的线程里每隔 every 秒拿最新一帧做 job(画面, 时刻)
    def read(self, part) -> str: ...                # 认一小块上的字，只在 aside 里用
    def say(self, text: str) -> None: ...


# ---- 意图变成按键 ----

class Fingers:
    """一次只按一个战斗键。反制和闪避能顶掉还没按下去的，也能打断正按着的重击。"""

    def __init__(self, port, brain, rnd, hesitate=(.02, .06), tap=(.045, .075), log=lambda **row: None):
        self.port, self.brain, self.rnd, self.hesitate, self.tap, self.log = port, brain, rnd, hesitate, tap, log
        self.next = None        # 等着按的：(什么时候按, 意图, 看的是哪一刻的画面, 是不是故意在等)
        self.held = None        # 正按着的：(名字, 什么时候松)
        self.last = {}          # 每个动作最近一次按下的时刻
        self.count, self.lags = 0, []           # count 是真做出来的几下：连点里游戏不理的那些不算
        self.idle = -math.inf   # 最近一次游戏不理的那一下是什么时候按的
        self.trace = None

    def _cancel(self, why):
        pending, self.next = self.next, None
        if self.trace and pending:
            self.trace.cancel(pending[1].action, why)

    def take(self, intent, seen_at):
        """收下一个意图。已经有一个等着按了，普通的就不再收。"""
        now, urgent = self.port.now(), intent.hit is not None
        if intent.action in ("wait", "stop", "retreat"):
            if self.next and self.next[1].hit is None and (intent.action, self.next[1].action) != ("wait", "target"):       # 等下一刀的空当正好锁定
                self._cancel(intent.action)
            return
        if urgent:
            if self.next and (self.next[1].action, self.next[1].hit) == (intent.action, intent.hit):
                return
            self._let_go()
            if self.trace and self.next:
                self.trace.cancel(self.next[1].action, "urgent")  # 下面的新意图会直接盖掉它
        elif self.next or self.held and self.held[0] == "heavy_attack":
            return
        due = now if urgent else max(now, self.held[1] if self.held else now) + self.rnd.uniform(*self.hesitate)
        waits = intent.at is not None and intent.at > due
        if waits:
            due = intent.at + self.rnd.uniform(-.015, .015)
        self.next = min(due, intent.until), intent, seen_at, waits
        self.log(want=intent.action, why=intent.reason, wait=round(1000 * (due - now)))

    def tick(self):
        """到点就松，到点就按。按不出去、过了时候的就算了，不补。"""
        now = self.port.now()
        if self.held and now >= self.held[1]:
            tapped = self.held[0] == "attack"
            self._let_go()
            if tapped and self.next and self.next[1].action == "attack":           # 卡了一下，该松的和该按的赶在一起：松开以后至少隔一两帧再按，不然游戏当成一直按着，成了重击
                self.next = max(self.next[0], now + APART), *self.next[1:]
        if self.next is None or now < self.next[0]:
            return
        (_, intent, seen_at, waits), self.next = self.next, None
        name = f"swap{intent.slot}" if intent.action == "swap" else intent.action
        if now > intent.until:
            self.log(late=name)
            return
        self._let_go()
        if not self.port.down(name):
            self.log(refused=name)
            return
        now = self.port.now()
        real = self.brain.pressed(intent, now) is not False
        self.held = name, now + (intent.hold_s + self.rnd.uniform(.02, .06) if intent.hold_s else self.rnd.uniform(*self.tap))
        self.last[name], self.count, self.idle = now, self.count + real, self.idle if real else now
        if not waits:
            self.lags.append(now - seen_at)
        self.log(press=name, lag=round(1000 * (now - seen_at)), **{} if real else {"idle": True})

    def wake(self):
        """下一次该按该松是什么时候。"""
        return min(self.held[1] if self.held else math.inf, self.next[0] if self.next else math.inf)

    def hush(self):
        """还没点下去的那一刀作废，正按着的照样按够。"""
        if self.next and self.next[1].action == "attack":
            self._cancel("hush")

    def lift(self, name):
        """正按着的是它，就先松开。"""
        if self.held and self.held[0] == name:
            self._let_go()

    def drop(self, *but):
        """按着的松开，还没按下去的作废。but 里的这几个动作留着：按着的到时候自己松，等着按的照样按。"""
        if self.next and self.next[1].action not in but:
            self._cancel("drop")
        if self.held and self.held[0] not in but:
            self._let_go()

    def halt(self):
        """像有特殊奇波、旁边又冒出来一只：手上的全作废，只留躲招的那一下。约好了闪着赶路的那一下也作废，不然刚说站住，人又窜出去四米。"""
        if self.next and self.next[1].hit is None:
            self._cancel("halt")
        self.drop("dodge")

    def _let_go(self):
        if self.held:
            (name, _), self.held = self.held, None
            self.port.up(name)


class _FightTrace:
    """只看已经读到的东西。一次只排一个动作，来源跟着它走，直到按下或作废。"""

    def __init__(self, play):
        self.play = play
        self.order = self.corner = self.canceled = None
        self.serial, self.pending = 0, {}
        self.mode = self.last_reason = self.at = None
        self.write(t=0., fight_trace=1)

    def write(self, **row):
        try:
            self.play.diary.row(**row)
        except Exception:
            pass  # 额外的诊断写不出，也要照常松手

    def cancel(self, name, why):
        # 松手前不写记录。下一个动作、下一行原记录或退出时再写。
        self.canceled = dict(t=round(self.play.port.now() - self.play.began, 3),
                             cancel=name, cancel_by=why, **self.pending)
        self.pending = {}

    def flush(self):
        if self.canceled:
            self.write(**self.canceled)
            self.canceled = None

    def action(self, **row):
        p = self.play
        if "want" in row:
            _, intent, seen, _ = p.fingers.next
            self.serial += 1
            defense = p.roused or intent.hit is not None or 0 <= seen - p.riled_at <= BITES
            source = "companion" if intent is self.order else "defense" if defense else "normal"
            self.pending = dict(action_id=self.serial, source=source, shot_t=round(seen - p.began, 3))
            if intent.action == "attack":
                bar = any(foe.locked for foe in p.foes or ())
                locked = bar or p.star is not None
                try:
                    metres = p._metres() if locked else None
                except (ArithmeticError, TypeError, ValueError):
                    metres = None
                by = ("bar" if bar else "plate") if metres is not None else None
                self.pending.update(pet=p.pet, near=p.near, locked=locked, distance_by=by,
                                    distance_m=round(metres, 2) if metres is not None else None)
        if "press" in row:
            row["down_t"] = round(p.fingers.last[row["press"]] - p.began, 3)
        p._note(**row, **self.pending)
        if "want" not in row:
            self.pending = {}

    def search(self, t, pressed, waits, enough):
        # _on_us 会改状态，只用它这一次已经给出的答案。
        if pressed:
            self.mode = {"技能栏还是在打的样子": "engaged", "自己还在掉血": "bitten",
                         "有一只伤着了没倒": "wounded"}.get(pressed, "under_attack")
        elif waits:
            self.mode = "spawn"
        elif self.play.cut and not enough or self.play.short is not None:
            self.mode = "loot"
        elif t < self.play.turn_at and self.last_reason == "probe":
            self.mode = "probe"
        else:
            self.mode = "sweep"

    def report(self):
        # 取这一拍原有的倒下或读屏时间。转镜头可能阻塞一阵，不能事后才算开始。
        p, reason = self.play, self.mode
        if p.says != NONE:
            reason = "unclear"
        elif not reason:
            if p.holds:
                reason = "unclear"
            elif p.prey is not None and p.prey.high:
                reason = "high"
            elif p.leg:
                reason = "move"
            elif p.short is not None:
                reason = "loot"
            elif p.prey is not None or p.foes or p.star is not None or p.tally.rows:
                reason = "confirm"
            else:
                reason = "unknown"
        self.tail(reason, self.at)

    def tail(self, reason, at=None):
        p = self.play
        if not p.tally.kills or reason == self.last_reason:
            return
        self.last_reason = reason
        self.write(t=round(p.port.now() - p.began, 3) if at is None else at,
                   tail_reason=reason, counted=p.tally.kills, foreign=p.foreign)


# ---- 放哨：有没有特殊奇波 ----

RIM_M = 43.                      # 小地图上图标钉在圆边，说明它离人至少这么多米（量过，kibo_marks.RIM_M 那里留了余地）


class Lookout:
    """三个信号：小地图圆里的图标，主循环每一帧都看（约 4 毫秒）；画面上带米数的标记要 40 来毫秒，放在别的线程里看；头上写的字，由 Play 看到了来说（written）。

    看到一眼就说「像有」，手先停下，再安静一秒半才当是看花了。站着看满一秒还在、十秒里隔了一秒以上又看到，或者两个信号对上了，才说「有」，以后一直是有：
    「有」是要跑开的，而连着两帧几乎是同一瞬间，草木、花丛闪一下就会认错。反正「像有」的时候一下都不打。
    打起来以后，图标和标记游戏都不显示，只剩头上的字。隔 0.05 秒的两眼几乎是同一张画面，同一个错会错两次（12-30 玩家：精英怪叠在一起，白等十八分钟），所以要隔开 APART 秒、
    又写在血条的同一个地方，才算准：真的那行字离血条多远是定死的，旁边另一条血条上的字会错开。还没算准的这一阵照样一下都不打；看到过不止一眼、或者有一眼看得清楚，后来又看不到了的，
    也不当没有，照说「有」，只是记着没看清（faint）：真的不能因为差一眼就给打死。只瞟到一眼、又没看清的，和以前一样停一秒半再说没有。
    认不出小地图的那一眼说「看不清」，不能说成没有。keep 填假的不记仇：图标不见了一秒半，就又说没有，给抓完以后再看一眼用。
    left 是一个问法：有没有说好先不管、只在小地图边上露个方向的那几只。没有的给 None；有就再给一个问法：这几个图标（连同画面上的标记有多远，见 screen_marker.away）是不是都是它们。是的就当没看到。见 HuntPort._left_there。
    floats 是刚问的那一张画面上，每个标记在哪、一百米以上的写着几米（screen_marker.where），认远处那只要用。
    """
    HOLD, STAY, AGAIN, BLUR = 1.5, 1., 10., 1.5
    APART, SHIFT = .3, .06          # 头上的字，两眼隔开多久；离血条多远，两眼最多差几成血条宽。真图量过，准的最多差百分之五
    left = staticmethod(lambda: None)
    floats = ()

    def __init__(self, told=lambda: False, keep=True):
        self.told, self.keep = told, keep           # told：定位线程自己也在认，它说有就是有
        self.template, self.scaled = special_kibo.load_template(), {}
        self.circle, self.tried = None, -math.inf
        self.icons, self.marked, self.words = (deque(maxlen=400) for _ in range(3))         # 看到小地图图标、画面上标记、头上写的字的时刻，够记满十秒
        self.lines = deque(maxlen=400)                          # 头上写的字，每一眼：(时刻, 写在血条的哪里，名字没有这一样是 None, 看清楚了没有)
        self.clue = None                                        # 最近一次看到的：(哪个信号, 几分像, 在画面上哪里, 哪一张)，头上的字后面还跟着这一眼的 hud.Sign
        self.sure = False
        self.far_at = -math.inf                                 # 画面上的标记最近查到哪一张
        self.clean_at, self.quiet_from = -math.inf, None        # 最近一次看清没有；从什么时候起一直没有
        self.floor = -math.inf                                  # 最晚冒出来的那只是什么时候露面的：安静了多久最早从这时候数起

    def glance(self, frame, t):
        if self.sure or self.told():
            self.clue = self.clue if self.sure else ("定位线程", None, None, frame)
            self.sure = self.keep
            return FOUND
        icon = self._minimap(frame, t)
        if icon:
            self.icons.append(t)
        icons, marks, words = rows = [[at for at in tuple(seen) if t - at <= self.AGAIN] for seen in (self.icons, self.marked, self.words)]
        maybe = t - max((*icons, *marks, *words), default=-math.inf) <= self.HOLD
        if (maybe or self.keep) and (sum(map(bool, rows)) > 1 or any(seen and seen[-1] - seen[0] > self.STAY - .01 for seen in (icons, marks)) or self._written_twice(t) or not maybe and self._half_seen(t)):
            self.sure = self.keep
            return FOUND
        if maybe or t - self.clean_at > self.BLUR:      # 好一阵没看清，或者中间根本没在看：安静了多久从头数
            self.quiet_from = None
        if maybe or icon is None:
            return MAYBE if maybe else UNSURE
        self.clean_at = t
        self.quiet_from = t if self.quiet_from is None else self.quiet_from
        return NONE

    def far(self, frame, t):
        """在别的线程里做。没看到不说明什么：标记会被身子挡住。"""
        judge, circle = self.left(), self.circle
        seen = (screen_marker.find if judge is None else screen_marker.look)(frame, circle)
        self.floats = screen_marker.where(frame, seen) if seen and judge is not None else ()
        if self.floats and circle is None and far_sight.on() and all(read is not None and read >= far_sight.NUMBER_M for _, read, _ in self.floats):
            return                                  # 新换的放哨，小地图还没找着，问不了：个个写着一百五十米以上的先不记，也不算看过了，等下一眼。有一个不是的照旧记
        if seen and not (judge is not None and circle is not None and judge(self._icons(crop_roi(frame, roi_bounds(*circle)), [])[1], [screen_marker.away(one) for one in seen])):
            scale = frame.shape[0] / screen_marker.REFERENCE_H
            self.clue = "画面标记", seen[0].score, (round(seen[0].x * scale), round(seen[0].y * scale)), frame
            self.marked.append(t)
        self.far_at = t

    def written(self, t, clue, place=None, clear=True):
        """它头上写着 SPECIAL，或者名字前面写着异色、闪光、星彩。clue 是凭什么说的，格式和 self.clue 一样。place：写在血条、名牌的哪里；clear：这一眼看清楚了没有。"""
        self.clue = clue
        self.words.append(t)
        self.lines.append((t, place, clear))

    def _written_twice(self, t):
        """头上的字算准了没有：隔开的两眼，写在血条的同一个地方；隔了一秒以上的，和图标一样，写在哪里都算。名字没有「哪里」；名牌换成了血条的，两边比不了，都不比。"""
        lines = [line for line in tuple(self.lines) if t - line[0] <= self.AGAIN]
        same = lambda a, b: a is None or b is None or a[0] != b[0] or math.dist(a[1:], b[1:]) <= self.SHIFT
        return bool(lines) and lines[-1][0] - lines[0][0] > self.STAY or any(b[0] - a[0] >= self.APART - .01 and same(a[1], b[1]) for k, b in enumerate(lines) for a in lines[:k])

    def _half_seen(self, t):
        """头上的字没算准就看不到了，可是不能当没有：看到过不止一眼，或者有一眼看得清楚。名字照旧要认出两遍。"""
        lines = [line for line in tuple(self.lines) if t - line[0] <= self.AGAIN]
        return bool(lines) and (lines[-1][0] - lines[0][0] > .05 or any(place is not None and clear for _, place, clear in lines))

    @property
    def faint(self):
        """说「有」只凭头上像写着 SPECIAL，一眼都没看清楚；小地图图标、画面上的标记、定位线程都没说过有。回去看了没有的，多半是看错了。"""
        return bool(self.lines) and not any(clear for *_, clear in tuple(self.lines)) and not (self.icons or self.marked or self.told())

    def vouch(self, since):
        """别处替我们看着的：从那时候起一直没有。自己头几眼看到的照旧作数。"""
        if not self.sure:
            self.clean_at, self.quiet_from = max(self.clean_at, since + SETTLE), since

    def hidden(self, since):
        """打起来了，图标和标记这以后都不显示。since 是最近一眼没在打的时候：那前后看到过的，没了不等于看花了，就算有。"""
        self.sure |= max((*self.icons, *self.marked, *self.words), default=-math.inf) > since - self.HOLD

    def clear_for(self, t):
        """已经连着多久看清了没有。"""
        return 0. if self.quiet_from is None else t - max(self.quiet_from, self.floor)

    def again(self, t):
        """多出来一只：它的图标可能还没亮，安静了多久从它露面起重新数。"""
        self.floor = max(self.floor, t)

    def settle(self, t):
        """刚才为它重新数的那只，后来认出来不是新来的：照剩下的里面最晚露面的那只数。"""
        self.floor = t

    def firsts(self):
        """三个信号最近这一阵头一次各是什么时候看到的。只写进记录：等的那两秒能不能缩短，要照这个量。"""
        return {name: seen[0] for name, seen in (("图标", self.icons), ("标记", self.marked), ("字", self.words)) if seen}

    def _minimap(self, frame, t):
        """小地图上有没有特殊奇波的图标。圈看不清、图标也没认出来，是 None。"""
        part = None if self.circle is None else crop_roi(frame, roi_bounds(*self.circle))
        clear = part is not None and minimap_visible(part)
        if not clear and t - self.tried >= 1.:      # 找一次要 25 毫秒，一秒最多找一次
            self.tried, found = t, detect_minimap(frame)
            there = None if found is None else crop_roi(frame, roi_bounds(*found[:3]))
            if there is not None and minimap_visible(there):        # 看不清的时候找到的多半是别的圆，别拿它换掉原来的
                self.circle, part, clear = found[:3], there, True
        if part is None:
            return None
        judge = self.left()
        (found, score, spot), icons = self._icons(part, None if judge is None else [])
        if found and judge is not None and not self._under(part, icons) and judge(icons):
            found = False
        if found:
            x, y = roi_bounds(*self.circle)[:2]
            self.clue = "小地图图标", score, (round(x + spot[0]), round(y + spot[1])), frame
        return found or (False if clear else None)

    def _under(self, part, icons):
        """哪个图标底下还压着一个，在同一个方向、离人更近的：单看认不出来。"""
        (x, y), (cx, cy, radius) = roi_bounds(*self.circle)[:2], self.circle
        return any(special_kibo.one_under(part, self.template, (right * radius + cx - x, down * radius + cy - y), (cx - x, cy - y, radius)) for right, down in icons)

    def _icons(self, part, more=None):
        """小地图这一块里的图标：最像的那个，和每一个离圆心往右、往下几个半径。more 给一张空表，旁边别的几个也认；不给就只有最像的那个。"""
        (x, y), (cx, cy, radius) = roi_bounds(*self.circle)[:2], self.circle
        best = special_kibo.detect_location(part, self.template, scaled_templates=self.scaled, extra=more, circle=(cx - x, cy - y, radius))
        return best, [((x + u - cx) / radius, (y + v - cy) / radius) for u, v in (best[2], *(at for _, at in more or ()))] if best[0] else []

    def away(self, frame):
        """这一张里看到的特殊奇波，最近的一只离人至少几米。一只都没看到是无穷大，说不准是 0。
        小地图上图标钉在圆边的，在 RIM_M 米开外；圆里头的一律当就在旁边。画面上的标记照它下面写的米数；读不出米数的，圆边上的图标够一只对一只才放心。
        退回：去掉 marks 那一行里问 far 的。"""
        part = None if self.circle is None else crop_roi(frame, roi_bounds(*self.circle))
        if part is None or not minimap_visible(part):
            return 0.
        (x, y), (cx, cy, radius), more = roi_bounds(*self.circle)[:2], self.circle, []
        found, _, spot = special_kibo.detect_location(part, self.template, scaled_templates=self.scaled, extra=more, circle=(cx - x, cy - y, radius))
        icons = [spot, *(at for _, at in more)] if found else []
        marks = [getattr(one, "far", None) if one.metres is None and far_sight.on() else one.metres for one in screen_marker.look(frame, self.circle)]          # 一百米以上的三位数也算读出来了：只有浮标、图标正好灭着的那一眼，不当它就在旁边
        if not all(special_kibo.icon_to_map(0., 0., 1., at, part.shape[0])[2] for at in icons) or None in marks and len(marks) > len(icons):
            return 0.
        return min([RIM_M] * len(icons) + [float(one) for one in marks if one is not None], default=math.inf)


def signal(says, clue):
    """凭什么说像有、说有：在软件的日志里写一行，返回要记进这一趟记录的几样。clue 的格式见 Lookout.clue。"""
    by, score, spot, _, *sign = clue
    how = {name: getattr(sign[0], name) for name in ("red", "blue", "elite", "clear") if sign and hasattr(sign[0], name)}          # 头上的字：两头颜色差多少、像 ELITE 几分、看没看清楚
    notice_log.info("特殊奇波：%s。信号是%s%s%s", says, "头上的字 SPECIAL" if by == "SPECIAL" else by, f"，像 {score:.2f} 分，在画面 {spot}" if score else "",
                    "，右头比左头红 {red}、蓝 {blue}（真的都在 26 以上），像 ELITE {elite} 分，{0}".format("看清楚了" if how["clear"] else "没看清楚", **how) if how else "")
    return dict(by=by, score=score and round(float(score), 2), at=spot, **how)


def keep_signal(diary, clue, frame, ring):
    """小地图那一圈，和看到的那一块，存成小图：认错了好找原因。"""
    by, _, spot, seen, *_ = clue
    k = frame.shape[1] / 1920
    if ring is not None:
        diary.clip(frame, [v / k for v in roi_bounds(*ring)], "小地图", "像特殊奇波")
    if spot and by != "小地图图标":
        diary.clip(seen, (spot[0] / k - 80, spot[1] / k - 80, spot[0] / k + 80, spot[1] / k + 80), "标记" if by == "画面标记" else "头上", "像特殊奇波")


# ---- 数打倒了几只 ----

def _middle(foe):
    return (foe.box[0] + foe.box[2]) / 2


def where(foe):
    """敌人在镜头的哪边（度，右边是正的）、有多近（属性圆标的直径，按 1080p 算几个像素，越大越近）。"""
    x0, _, x1, _ = foe.box
    return _side((x0 + x1) / 2), (x1 - x0) / (9.8 if foe.kind == "精英" else 7.4)


@dataclass(slots=True)
class _Bar:
    """一条头顶血条。"""
    x: float
    y: float
    first: float                    # 刚看到时的血
    hp: float                       # 最近一次的血
    prev: float                     # 再前一次的血
    seen: float                     # 最近一次看到
    edge: bool                      # 在不在画面边上
    near: bool = True               # 够不够得着
    born: float = 0.                # 什么时候露面的，顶着名牌的时候也算
    came: float = 0.                # 血条是什么时候冒出来的
    there: float = 0.               # 最近一次认定它还在：看到了，或者正被预警的闪光盖着
    skip: bool = False              # 不是单子上的，不打它
    kind: str = "小怪"
    head: object = None             # 还没招惹的时候，它是哪一块名牌
    big: int = 0                    # 像精英的比不像的多几眼
    meek: int = 0                   # 一共几眼看着是小怪
    hit: bool | None = None         # 刚不见的那一眼，是不是正好挨了一刀；还看得到是 None
    was: float = 0.                 # 上一眼看到时在哪里、多高
    top: float = 0.
    turn: float = 0.                # 照自己转了多少算，现在该在哪里。x 是最可能在哪里，三个之间都算对得上
    marked: float = 0.              # 上次算它掉血时的血
    since: float | None = None      # 从什么时候开始掉血
    odd: int = 0                    # 属性圆标连着几次和单子上的对不上，负的是连着几次对得上
    known: bool = False             # 亲眼认过名牌，就是别的种类
    held: float = math.inf          # 从什么时候起锁着它；最近一眼还锁着是什么时候
    held_at: float = -math.inf
    loose: float | None = None      # 锁着它挥了一刀，血一点没掉、星却灭了，从什么时候起：是倒了，还是被刀光盖住了，还没弄清
    mine: bool = False              # 不见了的时候，刚挨的那一刀是不是冲着它去的：锁着它，或者正对着它
    lone: float = -math.inf         # 血条认不出来、只看得到它身上的星，最近一次是什么时候；血条该在星的哪边、差多远
    lean: float = 0.
    nailed: bool = False            # 不见了的时候，锁着它挥的那一刀还不到半秒
    peered: float = 0.              # 来历不明，为了看清它的圆标一共花了多久；上一次是什么时候
    peered_at: float = -math.inf
    aimed: float = -math.inf        # 最近一次正对着它挥刀
    clean: int = 0                  # 头上那一行看清过几眼、都没写着 SPECIAL
    blind: float = 0.               # 到了跟前、头上那一行一直在画面外面，一共多久了
    part: int = 0                   # 离得近、圆标只对得上单子上的一半，几眼了；整个对得上过没有
    whole: bool = False
    foreign: float = 0.             # 圆标认准了、单子上哪一种都没有，接连几眼了；有一眼对得上，以后都不算
    kin: int = 0                    # 精英的圆标和单子上的精英对得上，正的；对不上，负的。看一眼加减一
    alien: bool = False             # 只因为是单子外的精英才不打：碰着了没关系，真甩不掉也可以还手
    extra: bool = False             # 单子外的：打倒了也不算数
    rare: bool = False              # 上面看到过 SPECIAL，哪怕只有一眼：一直不打
    least: float = 100.             # 血最低到过多少
    again: int = 0                  # 断开过半秒、又露出来以后，看清过几眼
    shown: float = -math.inf        # 最近一次看到这条血条（只看得到星的不算）
    drop: tuple | None = None       # 刚读低了、还没站住：(什么时候, 低下去以前的血)
    dim: int = 0                    # 九米以外看过几眼：那么远头上本来就不写，不能算看清
    cut: bool = False               # 上一眼看到血条的时候，头上那一行在画面外面
    size: float = 0.                # 上一眼圆标多大
    real: float = -math.inf         # 最近一次真看到这条血条，跟着星走的都不算
    solo: bool = False              # 上一眼血条看不到，只看得到它身上的星
    trust: tuple | None = None      # 最近一回说得准是它的那一眼：(横, 竖, 几成血)。锁着它的星灭过，就不作数了
    doubt: bool = False             # 本来看够了，只因为两眼隔得久才从头看的
    marks: frozenset = frozenset()  # 圆标认成过哪几种（只有精英用）；最近几眼读到的血；上一眼看到它的时候掉落有几行；最近一回靠 STEADY_ELITE 认回来是什么时候
    highs: tuple = ()
    coins: int = 0
    kept: float = -math.inf

    @property
    def barred(self):
        """碰都不能碰的：说不准是谁的时候，宁可当成它。单子外的精英不用这么小心。"""
        return self.skip and not self.alien

    @property
    def large(self):
        """精英：长血条，圆标比小怪贴着脸还大。偶尔有一眼会读成小怪。"""
        return self.kind == "精英" or self.size >= BIG_PX

    def high(self):
        """最后看到它以前那一会儿，血最高读到过几成。"""
        return max((hp for at, hp in self.highs if self.seen - at <= HIGH_S), default=0.)

    def rest(self):
        """不见了以后等多久才算打倒。残血的认不出血条（battle-hud.md），照刚才掉血的快慢，再留出一倍半的时间。"""
        if self.hp > FAINT or self.since is None:
            return GONE
        pace = (self.first - self.hp) / max(.5, self.seen - self.since)
        return min(6., max(GONE, 1.5 * self.hp / max(pace, .1)))

    def hold(self, locked, t, since=math.inf):
        """since：从什么时候起一直锁着谁。血条是后来才冒出来的，那以前只有白星，也是锁着它。"""
        if locked:                  # 星被刀光盖住一两眼的，还算一直锁着
            self.held, self.held_at = self.held if t - self.held_at <= .4 else min(t, since), t

    def aimed_by(self, blow):
        """最近那一刀是不是锁着它挥的。"""
        return self.held - .1 <= blow and self.seen - self.held_at <= .4


class Purse:
    """左边那一列掉落：每倒一只必出一行「尤尼 xN」，一刀倒了两只就出两行。新的从上面冒出来、把老的往下挤，老的从下面淡掉。
    只把新冒出来的加上：往下挪了几格的还是它。看清两眼才算，闪一下的不算；漏看一眼的不当成没了。老的正好淡掉、新的正好补上的那一眼会少数一只，不会多数。"""
    KEEP, UP = .6, 12.          # 这么久没看到才当它淡掉了；往上挪不到这么多像素的，是认得有一点偏

    def __init__(self):
        self.looks = deque(maxlen=60)           # 最近几眼：(什么时候, 看没看清)
        self.rows, self.count = [], 0           # 记着的每一行：[在第几行, 最近什么时候看到, 看清过几眼]，从上往下排；一共数出几行

    def take(self, rows, t):
        """这一眼看到的「尤尼」都在画面第几行。None 是没看清，不算。返回新添了几行。"""
        self.looks.append((t, rows is not None))
        if rows is None:
            return 0
        olds, kept, before = [row for row in self.rows if t - row[1] <= self.KEEP], [], self.count
        below = len(olds)
        for y in sorted(rows, reverse=True):            # 从最下面的认起：老的在下面，先后不会乱
            own = next((k for k in range(below - 1, -1, -1) if olds[k][0] <= y + self.UP), None)
            looks = 1 if own is None else olds[own][2] + 1
            self.count += looks == 2
            kept.append([y, t, looks])
            if own is not None:
                below, olds[own] = own, None
        self.rows = sorted([*kept, *(row for row in olds if row)])
        return self.count - before

    def sees(self, t, seconds=DOWN_S):
        """最近这么久一直在看、八成以上看得清：这时候说「没有新的掉落」才算数。"""
        some = [seen for at, seen in tuple(self.looks) if t - at <= seconds]
        return len(some) >= 5 and sum(some) >= .8 * len(some)


class Drops:
    """左边今天还出不出「尤尼」。一整趟共用一份（Play(drops=)）；没给的，每一场自己一份，也就从来不会当成拿满了。"""

    def __init__(self):
        self.kills = self.bouts = 0             # 从上一回看到「尤尼」以后，打倒了几只、打了几场
        self.dry = False

    def flows(self):
        self.kills = self.bouts = 0
        self.dry = False

    def none(self, kills):
        """一场打完，倒了几只，左边一直看得清、一行都没有。"""
        self.kills, self.bouts = self.kills + kills, self.bouts + 1
        self.dry = self.kills >= DRY_KILLS and self.bouts >= DRY_BOUTS


class Tally:
    """头顶血条掉过血、又在画面中间不见了，算打倒一只；满着血不见了，正好刚挥过刀，也算：低档里一下就倒。是估的，被挡住的会数错。
    没招惹过就一下倒了的没有血条，由 Play._vanished 看着白星数。"""

    def __init__(self, whose=lambda x, y, t, kind, back: (None, False), plates=lambda t: ()):
        self.whose = whose          # 新冒出来的血条 → (原来是哪一块名牌, 是不是不该打的)。被招惹了名牌就换成血条，不是新来的。back：刚才就在这里，是要打的，被盖住了一下；「没倒」是当成打倒了、其实没死
        self.plates = plates        # 眼前那些名牌要是变成血条，会冒在哪里：(横, 竖, 是不是锁着挨了一刀、星刚灭了的那只的)
        self.rows, self.kills, self.hurt_at, self.last = [], 0, -math.inf, -math.inf
        self.drew = False           # 血低下去过没有，哪怕还没站住半秒：这一处动过手、它们没回满，别处要用
        self.fallen_names = {}      # 当时真认出的名牌，给共栖的群落分账。只拿还在 gone 里的
        self.gone = []              # 数成打倒的：(什么时候, 那时候的血, 在画面上哪里横, 竖)
        self.own = 0.               # 上一眼以后自己转镜头，把画面上的往右挪了多少度
        self.strays = deque(maxlen=8)       # 要打的里面，走出画面、被挡住、没算打倒的：各是什么时候不见的
        self.shunned_at = -math.inf         # 不该打的，最近一条什么时候不见的。精英怪的血条不会认混，不算
        self.lost = deque(maxlen=8)         # 不该打的里面，不见了的那几条
        self.alike = []             # 掉过血、不见了，只因为眼前有一条血一样多的才没算倒：各剩几成血。只留着记一笔，好和左边的掉落对
        self.shed = self.bite = 0.  # 上回打倒一只以后，一共打掉了百分之几的血，一口掉得最多的是多少。忽高忽低的不重复算
        self.owing = -math.inf      # 掉过一大截血、没倒就看不到了的，最近一只是什么时候不见的；后来倒了一只就当是它
        self.away = -math.inf       # 星最近一次亮在别的、没有血条的一只身上，是什么时候
        self.ghost = None           # 说是锁着它、其实早看不到它的是哪一条
        self.worn_at = -math.inf    # 要打的那只最近一次真掉血是什么时候。hurt_at 连单子外的也算
        self.strange = lambda foe: False        # 这条血条上的圆标，是不是认准了单子上哪一种都没有（Play 填）
        self.others = 0             # 单子外的打倒过没有：不算只数，收场那句话要说清楚。血条闪一下同一只会数两遍，只当有没有用
        self.dry = False            # 左边今天不出「尤尼」了（Play.drops）：等不到掉落来补，精英不见了照血条的算
        self.helped = False         # 自己的奇波也在打：旁边冒出掉过血的，多半是它顺手打到的另一只

    def take(self, foes, t, lit=False, blow=-math.inf, led=False, wary=False, lock=None, hands=math.inf, since=math.inf, star=None, dark=0., prey=None, coins=None):
        """coins：左边的掉落数出几行了，来路看清、掉落也看得清的才给（STEADY_ELITE），空的就是老样子。lit：正闪着预警，光会盖住血条，这一会儿没看到不算不见了。blow 是最近一次出手的时刻。led：锁定可能正带着镜头转。wary：这里有不该打的种类。
        lock：最近这一刀是锁着谁挥的，真；没锁着谁、我们自己解开的，空的；锁着的挨了刀，星灭了，假：多半倒了，锁定正换到下一只身上，镜头跟着转。since：从什么时候起一直锁着。
        锁着打的，满着血不见了的里面只有锁着的那只、正对着的那只算倒了，别的多半是镜头转开了；没锁着谁的，刀落在谁身上说不准，都算。
        hands：最近一次出手，什么招都算；自己的奇波放出来过，它会接着打，就当一直在出手。从露面起没挨过我们一下的，血读成多少都不算倒。
        star：白星在哪，没有哪条血条认领它。锁着的那只血条到画面外面去了、没认出来，星却一直亮着：它还在，跟着星走。填假是星已经到了别的、没有血条的一只身上。dark：这一眼以前星灭了多久，从头一眼没看到它算起。
        prey：正盯着的那只刚才还顶着名牌，(从什么时候盯上的, 在画面上哪里横)：它那里冒出来的血条是它自己的，不是在那以前数成倒了的谁又活了。
        foes 是 None：说不准有没有，先不算不见了；一直说不准的（红绳、红花像血条）当没有，不然最后一只倒了也看不出来。"""
        def missed(row):
            if row.hit is None:
                row.hit, row.mine = -.4 <= row.seen - blow <= 1., lock is None or row.aimed_by(blow) or abs(blow - row.aimed) <= .5
                row.nailed = -.15 <= row.seen - blow <= .5 and row.aimed_by(blow)
        for row in self.rows:
            row.loose = None if lock is None else t if row.loose is None and lock is False and row.aimed_by(blow) and row.hp >= 95 else row.loose
        self.away = t if star is False else self.away
        for row in self.rows if star else ():
            along = row.lone == self.last
            if t - row.held_at <= .4 + dark and row.held_at > self.away and abs(row.x - along * row.lean - star[0]) < 160:
                row.lean = row.lean if along else row.x - star[0]
                row.x = row.was = row.turn = star[0] + row.lean
                row.seen = row.there = row.held_at = row.lone = t
                row.loose = None
        if foes is None:
            for row in self.rows:
                missed(row)
            if t - self.last <= GONE:
                return
            foes = ()
        some = [f for f in foes if f.kind != "首领"]
        bars = [((f.box[0] + f.box[2]) / 2, f.box[1], f.box[0] < 210 or f.box[2] > 1600 or f.box[1] < 90, where(f)[1] > OTHERS, f.hp.value, f.kind) for f in some]
        guess, led = lock is False and not led, led or lock is False        # 只是猜镜头在转
        last, self.last, still = self.last, t, not led and not self.own
        moved, lift, alone = self._follow([(_side(x), y) for x, y, *_ in bars], next((where(f)[0] for f in foes if f.locked and f.kind != "首领"), None), led, last, guess)
        # 血多出一截的是另一只，挨得再近也不是它；一直锁着的除外，那是刚才挡住了没看清。不见了一会儿又冒出来满血的，也不认作原来那只：可能是一下打死了它，又来了一只。从画面边上出去又回来的才算。
        # 正挥着刀，满血的忽然高低差出一大截：是它倒了，旁边那只刚好顶上血条；锁定带着镜头转的时候也会抬头低头，一眼最多五十点。往左右窜出去的多半还是它，这里有别的种类才不敢这么说
        plates = [(960 + 960 * math.tan(math.radians(_side(x) + moved)), y + lift, bool(more and more[0])) for x, y, *more in self.plates(t)]
        apart, pairs = {}, [(30 + far + 250 * (at[2] and (bar[4] is None or bar[4] >= 95)), len(self.rows) + j, k)           # 刚倒的那只不会再顶着一条满血的冒出来
                            for j, at in enumerate(plates) for k, bar in enumerate(bars) if (far := math.dist(at[:2], bar[:2])) < (80 if wary else 160)]
        for i, row in enumerate(self.rows):
            for k, (x, y, edge, _, hp, kind) in enumerate(bars):
                back = some[k].locked and row.lone == row.seen and t - row.held_at <= .4 + dark and dark < DIZZY         # 刚才只看得到星，这一眼星在这条血条底下：它的血条回来了，头抬着、低着都是它
                far, tall, wait = (0. if back else gap for gap in (max(0., min(row.x, row.turn, row.was) - x, x - max(row.x, row.turn, row.was)), abs(y - row.y), min(1., t - row.seen)))
                leap = not back and t - blow < 1. and min(row.hp, 100. if hp is None else hp) >= 95 and (
                    abs(y - row.top) > 60 + 100 * wait or wary and still and math.hypot(far, 2 * tall) > 60 + 300 * wait)
                if ((hp or 0) <= max(row.hp, row.prev) + 10 or some[k].locked and t - row.held_at <= .4) and math.hypot(far, 2 * tall) <= 160 + 900 * wait:
                    # 左右差得再多也只算一百五：有一只差很多、别的全对得上，好过每只都差一截。镜头转的时候高低不变，人走近了才慢慢变，所以高低不一样的多半不是它。
                    # 偶尔会把精英认成普通的，所以种类不一样只是不大可能
                    side, rest = far + abs(x - row.x) / 2, min(250., 8 * max(0., tall - 4 - 90 * wait)) + 500 * (kind != row.kind)
                    apart[i, k] = side + rest
                    if not leap and (row.there >= last or t - row.there <= BLINK or row.edge and edge or (100 if hp is None else hp) < 95):
                        other = row.loose is not None and t - row.loose > .2 and not some[k].locked and (hp is None or hp >= 95)          # 星灭了好几眼了，刀光盖不住这么久：它多半倒了，满着血的先当成别人的
                        pairs.append((min(150., side) + rest + 250 * other, i, k))
        same = {i: k for i, k in assign(pairs, 700.).items() if i < len(self.rows)}         # 第几行 → 这次的第几条。归了名牌的算新冒出来的
        same, apart = self._fallen(same, apart, some, bars, lock, t, dark)
        slack = 120 + 300 * max(0., t - last - .3)          # 一阵没在看，都走动过了
        self._unclear(apart, same, slack)
        torn = [(k, self.rows[i]) for (i, k), far in apart.items() if self.rows[i].barred and k not in same.values() and i in same and far <= apart[i, same[i]] + slack]          # 让名牌领走了的，说是不该打的那只也差不多说得通
        if wary and not still and not alone and any(apart[i, k] - 500 * (bars[k][5] != self.rows[i].kind) > 250 for i, k in same.items()):         # 镜头在转，有一条差得离谱：这一眼整个对乱了，谁是谁都说不准
            for row in self.rows:
                row.skip, row.alien = True, False
        moved_on = [row for i, row in enumerate(self.rows) if row.barred and i not in same and t - row.there <= BLINK]        # 刚才还在、这一眼没对上号的不该打的
        if coins is not None and (pair := self._still_large(some, same, t, coins)):
            same[pair[0]] = pair[1]
            self.rows[pair[0]].kept = t
        for i, row in enumerate(self.rows):
            row.solo = row.solo or row.lone == t and i not in same
            if i in same or lit and (row.there >= last or t - row.there <= BLINK):
                row.there = t
            else:
                missed(row)
        for i, k in same.items():
            row = self.rows[i]
            alone_star, row.solo = row.solo and not some[k].locked, False
            if alone_star or row.kept < t and row.seen < last and row.lone < last and min(abs(bars[k][0] - x) for x in (row.x, row.turn, row.was)) > 120:         # 漏看了一眼，再露出来已经往旁边挪了一大截：可能是它倒了，另一只正好在旁边冒出来。上面写没写 SPECIAL 从头看。只看得到星的时候冒出来一条、星却不在它底下，也是另一只
                row.clean, row.again = min(1, row.clean), 0
                row.trust, row.doubt = None, False
            row.hit = None
            row.hold(some[k].locked, t, since if row.seen < last else math.inf)        # 一直看得到、没锁着的，从现在才锁上
            row.x, row.y, row.edge, row.near, hp, row.kind = bars[k]
            size, row.size = row.size, where(some[k])[1]
            if size and not some[k].locked and row.hp >= 95 and (hp is None or hp >= 95) and 0. <= t - blow < .5 and row.aimed >= blow - .5 and abs(row.size - size) > .13 * size:
                row.clean, row.again, row.trust, row.doubt = min(1, row.clean), 0, None, False          # 没锁着它、对着它挥了一刀，血一点没掉，远近却一下变了一截：多半是它倒了，后面另一只满血的正好在这一列。上面写没写 SPECIAL 从头看
            row.big, row.meek = min(9, row.big + 1) if row.kind == "精英" else max(0, row.big - 1), row.meek + (row.kind != "精英")
            row.was, row.turn, row.top, row.seen = row.x, row.x, row.y, t
            row.real = t
            if coins is not None and row.large:
                if coins > row.coins and row.coins and t - row.kept < 2.:          # 刚认回来的，掉落却多了一行：倒过一只，这一条是又冒出来的
                    row.born, row.clean, row.again, row.trust, row.doubt = t, 0, 0, None, False
                row.marks, row.coins = row.marks | frozenset(some[k].elements.value or ()), coins
                if hp is not None:
                    row.highs = (*(one for one in row.highs if t - one[0] <= HIGH_S), (t, hp))
                    hp = max(one[1] for one in row.highs)
            if hp is None or t - hands >= 2. and some[k].hp.sure <= TRUST and hp < row.hp - 5:       # 看不到槽的尽头，血是照圆标大小推的。这两秒没出过手，血却少了一截：右边那截被自己的身子挡着，不作数
                continue
            low, row.hp, row.prev = max(hp, row.hp), hp, row.hp         # 连着两眼都低才作数：读数允许差三点五
            if row.drop and (hp >= row.drop[1] - 1.5 or row.skip):          # 弹回去了：刚才是读错
                row.drop = None
            elif row.drop and t - row.drop[0] >= HOLDS:
                self.hurt_at, row.drop = t, None
                self.worn_at = self.worn_at if row.extra else t
            row.marked = max(row.marked, min(row.hp, row.prev))
            if low < row.marked - 1.5:          # 攒够了才算：血厚的一下只掉一点点。不该打的掉了血，不算打着了
                if not row.skip and not HOLDS:
                    self.hurt_at = t
                elif not row.skip:              # 「打着了」要站得住才说；别的照旧当场记，不然残血的等得短，会多数一只
                    row.drop = row.drop or (t, row.marked)
                self.drew |= not row.skip
                row.marked, row.since = low, row.since or t
                lost = 0. if row.skip else max(0., min(row.first, row.least) - low)
                self.shed, self.bite, row.least = self.shed + lost, max(self.bite, lost), min(row.least, low)
        for k, (x, y, edge, near, hp, kind) in [(k, bar) for k, bar in enumerate(bars) if k not in same.values()]:
            hp = 100. if hp is None else hp
            back = next((one for one in reversed(self.gone) if t - one[0] < 8 and hp < 95 and hp <= one[1] + 3 and not (prey and one[0] < prey[0] and abs(x - prey[1]) < 160)), None)
            if self.helped and back is not None and back[1] >= 95 and (t - back[0] > HELPED[0] or math.dist(back[2:], (x, y)) > HELPED[1]):          # 不在原地冒出来的，不当成刚才那只没倒：蝴蝶打倒了，旁边的蛙被奇波打掉半管血，数就扣了回去，又找了十一秒、还多跑一趟（20261229_191356 第 6 场）
                back = None
            if back is not None and hp >= ALIEN_HP and self.strange(some[k]):          # 圆标都不一样，不会是刚倒的那只：四只蝴蝶都倒了，跳过来一只蛙，数就扣了一只，又找了四十秒、圈末还白跑一趟（20261231_122121 第 29 场）
                back = None
            here = back is not None and t - back[0] < 1.5 and math.dist(back[2:], (x, y)) < 160         # 刚数成倒了的那只就在这里，顶着掉过血的血条：多半是它没倒
            twin = max((row for row in self.rows if row.there < last and row.kind == kind and hp <= row.hp + 10 and math.hypot(row.x - x, row.y - y) < 160),
                       key=lambda row: row.barred, default=None)          # 刚才就在这里，被刀光、被旁边那条血条盖住了零点几秒。正好这一眼才不见的，已经说了不是它
            twin = None if twin and (twin.loose is not None or twin.hit and twin.seen - twin.aimed < .5) else twin          # 锁着它、正对着它挥的刀，血条没了：多半是倒了，露出来的是后面那只
            head, other = self.whose(x, y, t, kind, "没倒" if here else twin is not None and not twin.barred)
            old = [row for row in moved_on if row.kind == kind and math.hypot(row.x - x, row.y - y) <= 160 + 900 * min(1., t - row.seen)]           # 正好挪到一块名牌底下，也还是它
            old += [row for at, row in torn if at == k] + ([twin] if head is None and twin is not None and twin.barred else [])
            peered = max((row.peered for row in (*old, twin) if row is not None), default=0.)
            other |= bool(old)
            back = None if head or other and not here else back
            if back:                                # 冒出来一只掉过血的，不是刚被招惹的那几只，就是刚才当成打倒了的那只
                self.gone.remove(back)
                self.kills -= 1
            twin = None if head or back else twin
            if twin is not None:                    # 就是它，没倒：这会儿说不准、改成不打它的，也不能算打倒了一只。那以后没挥过刀，就不可能换了一只，不用再等两秒
                self.rows.remove(twin)
            born = head.born if head else twin.born if twin is not None and not other and blow < twin.seen - 1. else t
            self.rows.append(_Bar(x, y, 100. if back else hp, hp, hp, t, edge, near, born, t, t, other, kind, head, was=x, turn=x, top=y,
                                  known=any(row.known for row in old), peered=peered))
            self.rows[-1].hold(some[k].locked, t, since)
            if coins is not None:
                own = self.rows[-1]
                own.size, own.marks, own.highs, own.coins = where(some[k])[1], frozenset(some[k].elements.value or ()), ((t, hp),), coins
        for row in [row for row in self.rows if t - row.seen > row.rest()]:
            self.rows.remove(row)
            if row.skip:
                self.shunned_at = self.shunned_at if row.kind == "精英" else t
                self.lost.append(row)
                continue
            # 从画面边上出去的不算。挨了刀才冒出来的，那一刀在它露面以前。一露面就只剩一口气的，血条认不出来以后又挨过刀，也算。
            # 不见以前四秒里没出过手的，不是我们打倒的：血条早认不出来、只剩星，星又被树叶挡了一下（12-23 14:11 那趟第 3 场，凭空多数一只）
            worn = row.first - max(row.hp, row.prev) >= 20 and hands >= row.born - .3           # 远处的小血条读数会乱跳，没挨过刀也会从一百跳到四十：露面以后真出过手、接连两眼都读得这么低才算
            worn |= self.helped and max(row.hp, row.prev) < 95 and row.held_at >= row.seen - .8          # 自己的奇波先隔空打掉一大截，血条才露出来：头一眼就只剩四成，再一刀倒了的，看不出掉了二十。锁着它、它掉过血、不见了，就是倒了（20261229_202422 第 14 场，两只都打倒了，数成零）
            if row.extra:
                self.others += worn or bool(row.hit and row.mine)
                continue
            if coins is not None and not self.dry and row.large and row.high() >= HIGH_HP and coins <= row.coins and not (row.hit and row.mine):          # 刚才还剩四成以上、又没正挨着我们的刀的精英：多半只是读不出来，真倒了会多一行掉落（Play._loot 补上）。正挨着刀的照旧当场算：两只前后脚倒的，掉落那边常常只数得到一行
                self.strays.append(t)
                continue
            # 那一刀不是冲着它去的，剩的血还多，或者不见以前一秒里没出过手：转出了画面，不是倒了。眼前就有一条血一样多的，是同一条忽大忽小、记成了两条。自己的奇波在打的说不准，照数
            if worn and (hands < math.inf or self.helped) and not (row.hit and row.mine):
                away = row.hp > 50 or row.hp > FAINT and hands < row.seen - 1.
                self.owing = t if away and row.hp > FAINT else self.owing
                if away or any(o.seen == t and o.born < row.seen and abs(o.hp - row.hp) < 2. for o in self.rows):
                    self.alike += [] if away else [round(row.hp)]
                    self.strays.append(t)
                    continue
            # 贴着画面最上边没了的：锁着挨了一刀、星也一起没了，是倒了。只是飞出去的，星低一截，还要在画面里留一会儿
            over = row.edge and worn and row.nailed and row.lone < row.seen and abs(row.x - 960) < 600
            if row.edge and not over or hands < max(row.born - 1., row.seen - 4.) or not (worn or row.near and (row.hit and row.mine or row.hp <= FAINT and blow > row.seen)):
                if not row.hit or abs(row.x) >= 1e4 or row.edge and not row.mine:          # 刚挨过刀的，说不准是倒了还是走了：别处再冒出来的，不能当成是它。照镜头转了多少算已经甩出画面的，在画面边上、刀又不是冲着它去的，除外
                    self.strays.append(t)
                continue
            self.kills, self.owing = self.kills + 1, -math.inf
            self.gone.append((t, row.hp, row.x, row.y))
            self.remember(row.head)

    def remember(self, head):
        if name := getattr(head, "named", None):
            self.fallen_names[self.gone[-1]] = name

    def unsure(self, blow):
        """中间有一阵没在看。刚锁着挨过一刀、还满着血的那只，可能倒了、原地换了一只：说不准，不数，也不再记着它，回来看到的从头认。"""
        self.rows = [row for row in self.rows if row.hp < 95 or not row.aimed_by(blow) or row.seen - blow > 1.]
        for row in self.rows:
            row.loose = None

    def _fallen(self, same, cost, some, bars, lock, t, dark):
        """锁着挨了一刀、星灭了的那只，这一眼又对上了一条满血的：是它没倒，还是它倒了、这一条是正好挪到它位置上的另一只。看星：灭一两眼又回来的，没倒；
        灭了快半秒才回来的、一直不回来的、到别的身上去了的，倒了，算一只，这一条当新冒出来的从头认。倒了的拿掉以后行号变了，对上号的和差多少都换成新的返回。"""
        gone = []
        for i, k in tuple(same.items()):
            row, locked = self.rows[i], some[k].locked
            if row.loose is None:
                continue
            if bars[k][4] is not None and bars[k][4] < 95 or locked and (dark or t - row.held_at) < DIZZY - .01:
                row.loose = None
            elif locked or t - row.loose > .35 or lock and t - row.held_at > .3:
                del same[i]
                gone.append(row)
        gone += [row for i, row in enumerate(self.rows) if i not in same and lock and row.loose is not None and t - row.held_at > .3 and not any(row is it for it in gone)]
        for row in [row for row in gone if not row.extra]:
            self.kills += 1
            self.gone.append((t, 100., row.x, row.y))
            self.remember(row.head)
        left = {i: n for n, i in enumerate(i for i, row in enumerate(self.rows) if not any(row is it for it in gone))}
        self.rows = [self.rows[i] for i in left]
        return {left[i]: k for i, k in same.items()}, {(left[i], k): far for (i, k), far in cost.items() if i in left}

    def _still_large(self, some, same, t, coins):
        """精英的血条断了一下、读数又高低乱跳，照老办法对不上号：眼前、账上都只有这么一条大的，前后隔得不久、挪得不远、圆标有两种一样、血刚才还多、掉落没多出一行，就还是它。返回 (第几行, 第几条)。
        20261230_071853 第 87 场，一只剩八成血的精英一直没倒，三十秒里数到了八只。"""
        big = [k for k, foe in enumerate(some) if foe.kind == "精英" or where(foe)[1] >= BIG_PX]
        old = [i for i, row in enumerate(self.rows) if row.large]
        if len(big) != 1 or len(old) != 1 or old[0] in same or big[0] in same.values():
            return None
        row, foe = self.rows[old[0]], some[big[0]]
        if (row.skip or row.rare or row.extra or t - row.seen >= BIG_GAP_S or coins > row.coins or row.high() < HIGH_HP
                or min(abs(_middle(foe) - x) for x in (row.x, row.turn, row.was)) >= BIG_PX_OFF or len(row.marks & frozenset(foe.elements.value or ())) < 2):
            return None
        return old[0], big[0]

    def _unclear(self, cost, same, slack):
        """要打的和不该打的对调一下也差不多说得通（镜头刚转过，一阵没在看，或者一只倒下、另一只凑了过来），就分不清谁是谁了：都不打。"""
        for i, k in same.items():
            for j, other in enumerate(self.rows):
                m = same.get(j)
                if other.barred and not self.rows[i].skip and cost.get((j, k), math.inf) + (700. if m is None else cost.get((i, m), math.inf)) < (
                        cost[i, k] + (700. if m is None else cost[j, m]) + slack):
                    self.rows[i].skip = True

    def _follow(self, news, locked, led, last, guess=False):
        """镜头转了、人横着走，画面上的会一起挪：先算出一起挪了多少，再一条一条对，不然挨着的会对串。news 是这一眼的都在哪里。返回 (往右几度, 往下多少, 是不是只有它)。
        自己转的知道转了多少，可镜头绕着人转，挨着人的挪不了那么多；锁定带着转的不知道转了多少，只知道锁着的那只是往正中挪。guess：只是猜它在转，要两条都这么说才信。
        只有它：猜的时候画面上就这一条，高低又没变，挪得再远也多半还是它，不是对乱了。"""
        own, self.own = self.own, 0.
        olds = [(_side(row.was), row.y) for row in self.rows if row.there >= last and row.loose is None and row.lone < self.last]
        moved, lift = shift(olds, news, lambda a, b: led and abs(b - a) <= 45 and (b != locked or abs(b) <= abs(a) + 3), min(0., own), max(0., own)) if (
            led or own or len(olds) > 1) else (0., 0.)          # 镜头没转、又只有一条，说不上「一起」：它忽然挪开，也可能是换了一只
        alone = guess and len(news) == 1 and abs(lift) < 15
        if guess and sum(any(abs(a + moved - b) < 3 and abs(y + lift - z) < 30 for b, z in news) for a, y in olds) < 2:
            moved = lift = 0.
        self._slide(moved - own)
        for row in self.rows:
            row.y += lift if row.there >= last else 0.
        return moved, lift, alone

    def keeps(self, foes, t, dark):
        """上一眼锁着的那只，血条这一眼看不到了（出了画面，或者正要倒），星却一下没灭过：还是它的，只是正好落在别的血条底下。
        它的血条一秒多没真看到过，星又一直在另一条底下的，记进 ghost：多半是两条挤在一起认混了。"""
        self.ghost, own = None, max(self.rows, key=lambda row: row.held_at, default=None)
        if own is None or dark > .25 or t - own.held_at > .4:
            return False
        spot = lambda foe: min(self.rows, key=lambda row: math.dist((row.x, row.y), (_middle(foe), foe.box[1])))
        kept = not any(spot(foe) is own and math.dist((own.x, own.y), (_middle(foe), foe.box[1])) < 160 for foe in foes)
        self.ghost = own if kept and t - own.real > 1. and own.y > EAVES else None          # 贴着画面上边的，血条多半在画面外面，锁着的真是它
        return kept

    def turned(self, degrees):
        """自己把镜头往右转了这么多度。记着的都跟着挪，不然转完认不出是同一只。"""
        self.own -= degrees
        self._slide(-degrees)
        for row in self.rows:
            row.turn = row.x

    def _slide(self, way):
        """都往右挪这么多度，负的往左。挪出画面的，算从边上出去的；在那以前就不见了的不算。只看得到星的跟着星走，不用猜。"""
        for row in [row for row in (*self.rows, *self.lost) if row.lone < self.last] if way else ():
            side = math.atan(row.x / 960 - 1) + math.radians(way)
            row.x, row.edge = (960 + 960 * math.tan(side), row.edge) if abs(side) < .7 else (math.copysign(1e4, side), row.edge or row.hit is None)

    def newest(self, t):
        """够得着、一点血没掉的里面，最晚露面的那只是什么时候露面的。"""
        return max((row.born for row in self.rows if row.seen == t and row.near and row.hp >= 95), default=-math.inf)

    def shunned(self, t):
        """不该打的，看得到的、三秒内看到过的。"""
        return [row for row in (*self.rows, *self.lost) if row.skip and t - row.seen < 3.]

    def stray(self, t):
        """新冒出来一条血条，是不是刚才走出画面的那几只里的一只。认领一次少一只。不该打的也走出去过的，回来的说不准是谁。"""
        while self.strays and t - self.shunned_at > 60:
            if t - self.strays.popleft() <= 60:
                return True
        return False

    def felled(self):
        """跟前是不是有一条满血的，挨了一下整条就不见了：多半一下就倒了，等着看清，别对着原地接着挥。"""
        return any(row.near and row.hit and row.hp >= 95 for row in self.rows)

    def bar(self, foe):
        """这一眼看到的这条血条，记在哪一行。没记着是 None。"""
        return next((row for row in self.rows if row.y == foe.box[1] and row.x == (foe.box[0] + foe.box[2]) / 2), None)

    def skipped(self, foe):
        """这条血条是不是不该打的那只。"""
        row = self.bar(foe)
        return row is not None and row.skip

    def extra(self, foe):
        """这条血条是不是单子外的。"""
        row = self.bar(foe)
        return row is not None and row.extra

    def faint(self, t):
        """跟前这只是不是只剩一口气、血条已经认不出来了。"""
        return any(row.hp <= FAINT and 0 < t - row.seen <= row.rest() and abs(row.x - 960) < 420 for row in self.rows)

    def spent(self, t, blow, smash):
        """跟前血条不见了的那只，最后看到它以后又挨过一刀，剩的血还不够一刀打的：那一刀多半就打倒了。blow 是最近一刀的时刻，smash 是一刀最多打掉百分之几。"""
        return SPENT and any(row.hp < .8 * smash and 0 < t - row.seen < 2. and row.aimed >= blow - .5 and blow > row.seen - .05 for row in self.rows)


# ---- 记录 ----

class Diary:
    """每场一个文件夹：log.jsonl，加上每秒一张小图。写盘在自己的线程里，写不了、写不及就丢掉，绝不拖住循环。"""

    def __init__(self, root=ROOT):
        root = Path(root)

        def old():
            return sorted((p for p in root.iterdir() if p.is_dir() and re.fullmatch(r"\d{8}_\d{6}", p.name)), key=lambda p: p.name)[:-KEEP]
        self._begin(root / datetime.now(BEIJING).strftime("%Y%m%d_%H%M%S"), "log.jsonl", "", old)

    def _begin(self, folder, log, name, old=tuple):
        """log 是文件名，name 是图片名的开头（可以带子文件夹），old() 是可以删掉的旧文件夹。"""
        self.folder, self.name, self.jobs, self.thread, self.clips = None, name, Queue(maxsize=601), None, Counter()
        self._sending, self._closed = Lock(), False
        self._pictures, self._bytes = Counter(), 0
        try:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            folder.mkdir(parents=True, exist_ok=True)
            gone = old()
            self.file = (folder / log).open("a", encoding="utf-8", newline="\n")
        except OSError:
            logger.warning("这一场的记录存不了，照样打", exc_info=True)
            return
        self.folder = folder
        self._storage = run_pictures.share(folder)
        self.thread = Thread(target=self._write, args=(gone,), daemon=True, name="fight-diary")
        try:
            self.thread.start()
        except RuntimeError:
            self.thread = self.folder = None
            self._finish_diary()
            logger.warning("战斗记录线程没能启动，这一场照样打", exc_info=True)

    def row(self, **fields):
        if self.folder is not None:
            if "marked" in fields or fields.get("special"):
                self._storage.note(marked=True)
            elif "say" in fields or "end" in fields or "fell" in fields or "job" in fields:
                self._storage.note()
        self._put(json.dumps(fields, ensure_ascii=False, default=str))

    def picture(self, frame, t):
        self._put((frame, round(10 * t)))

    def clip(self, frame, box, why, what="没打"):
        """把画面上这一块照原样存一张，以后对着改：没打的那一只头上那一块，像是特殊奇波的那一块。box 是 1920×1080 坐标。"""
        if self.clips[what] < CLIPS and getattr(frame, "ndim", 0) == 3:
            name = f"{self.name}{what}_{self.clips[what] + 1:02d}_{why}.png"
            if self._put(partial(self._cut, frame, box, name), clip=frame):
                self.clips[what] += 1

    def _cut(self, frame, box, name):
        left, top, right, _ = frame_box(frame) or (0, 0, frame.shape[1], 0)
        k = (right - left) / 1920
        x0, y0, x1, y1 = (max(0, round(start + v * k)) for start, v in zip((left, top) * 2, box))
        part = frame[y0:y1, x0:x1].copy()
        low, wide = round(top + .955 * 1080 * k) - y0, round(left + .3 * 1920 * k) - x0          # 左下角写着 UID：玩家打包日志时这些小块会带上，存的时候就涂黑
        if low < y1 - y0 and wide > 0:
            part[max(0, low):, :wide] = 0
        done, data = cv2.imencode(".png", part)
        if done:
            self._storage.write(self.folder / name, data.tobytes(), marked=True)

    def _put(self, job, *, clip=None):
        # 生产者与收工共用这把锁，写盘不拿锁。留最后一格给收工信号，队列满也能退出。
        with self._sending:
            if self.thread is None or self._closed or self.jobs.qsize() >= self.jobs.maxsize - 1:
                return False
            # 一张画面可能又存整张又裁几块。任务本身拿着原图，最后一份写完以前编号不会被复用。
            frame = job[0] if isinstance(job, tuple) else clip
            if frame is not None and not self._storage.ready():
                return False
            key, size = None, getattr(frame, "nbytes", 0)
            if size:
                base = getattr(frame, "base", None)       # 只切了一小块的视图，也会留住整张底图
                if getattr(base, "nbytes", 0) >= size:
                    frame, size = base, base.nbytes
                key = id(frame)
                if not self._pictures[key]:
                    if self._bytes + size > PICTURE_BYTES + (CLIP_RESERVE if clip is not None else 0):
                        return False
                    self._bytes += size
                self._pictures[key] += 1
            self.jobs.put_nowait((job, key, size))
            return True

    def _save(self, job):
        if isinstance(job, str):
            self.file.write(job + "\n")
        elif callable(job):
            job()
        else:
            frame, name = job
            done, data = cv2.imencode(".jpg", cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA), [cv2.IMWRITE_JPEG_QUALITY, 75])
            if done:
                self._storage.write(self.folder / f"{self.name}{name:06d}.jpg", data.tobytes())

    def _write(self, old):
        try:
            self._drain(old)
        finally:
            self._finish_diary()

    def _finish_diary(self):
        self._storage.release()
        try:
            self.file.close()
        except OSError:
            logger.warning("战斗记录最后几行可能没存上", exc_info=True)

    def _drain(self, old):
        told = False
        for folder in old:
            shutil.rmtree(folder, ignore_errors=True)
        while (item := self.jobs.get()) is not None:
            job, key, size = item
            try:
                self._save(job)
                if self.jobs.empty():               # 闲下来就落盘：电脑蓝屏过，不能等到结束
                    self.file.flush()
            except (OSError, cv2.error, ValueError):
                logger.log(logging.DEBUG if told else logging.WARNING, "战斗记录有一条没写上", exc_info=True)
                told = True
            finally:
                if size:
                    with self._sending:
                        self._pictures[key] -= 1
                        if not self._pictures[key]:
                            del self._pictures[key]
                            self._bytes -= size
                del item, job                 # 等下一条期间不留着刚写过的原图

    def close(self):
        if self.thread is not None:
            with self._sending:
                if not self._closed:
                    self._closed = True
                    self.jobs.put_nowait(None)
            self.thread.join(timeout=3.)


# ---- 一场 ----

@dataclass(slots=True)
class _Prey:
    """正朝着去的那一只，还没招惹过：身上有锁定的白星，头上有名牌，没有血条。"""
    x: float                        # 星在画面上哪里
    y: float
    seen: float                     # 最近一次看到
    born: float                     # 什么时候露面的
    held: bool                      # 真锁上了；锁不上、照着名牌走的是假
    head: object = None             # 它的名牌
    gap: float = 0.                 # 星比名牌低多少，越大越近
    grown: float = -math.inf        # 上次变近是什么时候
    went: float | None = None       # 从什么时候开始朝它走
    near: bool = False
    swings: int = 0                 # 走到跟前那一刻一共按过几下
    opened: float = math.inf        # 这一回走到跟前以后，头一刀是什么时候挥的
    push: float = -math.inf         # 没打着，再往前走到什么时候
    rounds: int = 0
    over: bool = False              # 不打它，等着解开
    sure: bool = False              # 走到跟前以后，名字又认过一遍了
    puzzled: float = 0.             # 星的上方没有名牌，不知道是谁，一共等了多久；上一次是什么时候
    puzzled_at: float = -math.inf
    around: float = -math.inf       # 有东西挡着，横着绕到什么时候
    blink: bool = False             # 星灭了一下，还没再看到
    back: float | None = None       # 从什么时候起够不着了
    since: float = -math.inf        # 从什么时候起锁着它
    capped: float = -math.inf       # 它的名牌最近一次就在星的正上方，是什么时候。个子高的名牌在画面外面，记着的可能是后面那只的
    topped: float = -math.inf       # 名牌、血条最近一次就在它头上，是什么时候：头伸在身子前面的，走近了会偏开一些
    sky: float | None = None        # 星在画面高处、名牌一眼没见过，从什么时候起
    remote: tuple | None = None     # 锁上了、名牌一眼没见过，从什么时候开始朝它走的，那时候星在哪一行
    backing: float | None = None    # 名牌看不到，从什么时候开始往后退的
    stood: tuple | None = None      # 那时候人站在哪（世界米）
    drawn: bool = False             # 真退开过，名牌还是没露出来（_drew_back）
    sounded: float | None = None    # 放手以前先弄清它是谁（KEEP_ON），从什么时候起、最晚到什么时候；那时候左边的掉落数出几行
    sound_by: float = 0.
    coins: int = 0
    beside: bool = False            # 个子高的，认到它头上的那块名牌偏开太多：多半是旁边那只的（_its_own）
    left: float = math.inf          # 个子高的，还要走几米才到跟前：照名牌抬得最高的时候算，走多少减多少
    dark: float = 0.                # 上一次看到它的星以后，星灭了多久
    let: bool = False               # 名字没认清，照资料放行的
    row: object = None              # 早就顶着血条、只是这会儿看不到的，是哪一条：倒没倒，由那边数
    looked: bool = False            # 看清过它的名牌没有：看清了才知道上面有没有写着 SPECIAL。不挑种类的要认出过名字，只露一下、字没认出来的不算
    asked: float = -math.inf        # 上一次因为哪一眼的 SPECIAL，说过要重新看
    shoot: bool = False             # 在场的这位从这里就打得着它，或者正拿它试两下
    shot: bool = False              # 隔着远打过它
    hopped: bool = False            # 锁着的倒了，锁定自己跳过来的
    blank: tuple = (-math.inf, 0., 0.)          # 星最近一次灭了好几眼才回来：什么时候回来的，灭以前在哪
    fars: deque = field(default_factory=lambda: deque(maxlen=3))        # 最近三次反推出来的：(哪一张画面, 离镜头几米)
    high: bool = False              # 飞得太高，够不着
    soar: float | None = None       # 从什么时候起一直太高
    alien: int = 0                  # 接连几眼都说它在别的群那边
    hung: float = 0.                # 因为太高不许挥，一共等了多久
    backed: float | None = None     # 离得太近，从什么时候开始往后退的
    dashed: bool = False            # 为它闪过一下了
    tall: float = 0.                # 它的名牌挂多高，不知道是零
    why: str | None = None          # 上一次记的：到了跟前为什么不挥，空的是挥了
    vouched: object = None          # 名字怎么都认不出、认够五遍就放行的是哪一块名牌
    lost: float = 0.                # 星隔了 BLOTTED 以上才又亮，最近一次是什么时候亮的；看清还是能打的以后归零
    sought: float = 0.              # 为这个从什么时候起在重新认
    cap: float = CAP_HIGH           # 离脚底超过几米就当太高：在 CAP_SURE 以上挥空过两刀的，降到 CAP_SURE
    risen: float | None = None      # 从什么时候起一直过了线
    vague: float | None = None      # 看着过了线，可还隔得远、说不准，从什么时候起：只管走过去，不挥
    big_at: float = -math.inf       # 它的名牌最近一次放大到 NIGH 倍以上，是什么时候
    crept: float = 0.               # 离得还远、多走了几步，一共多久
    odd: object = None              # 正好在星上方、可一定不是它的那块名牌
    amiss: int = 0                  # 星底下没有名牌、单子上的名牌却在画面别处，接连几眼了；数过的是哪一张
    amiss_at: float = -math.inf


@dataclass(slots=True)
class _Round:
    """眼前没有，正转着找。"""
    began: float
    side: int                       # 往哪边转：1 是右，-1 是左
    spun: float                     # 上一次转完是什么时候
    face: int = 0                   # 正对着第几面，从开始那一面数起
    turns: int = 0
    seen: set = field(default_factory=set)      # 真看清过有没有名牌的是哪几面
    bitten: bool = False            # 这期间挨没挨打
    asked: int = 0                  # 让锁定帮忙找过几次
    came: int = 0                   # 上一次转之前正对着第几面
    base: float = 0.                # 第 0 面在哪个方向（照 heads.pan 算）
    short: int = 0                  # 眼下这一面，没转够又补转过几回
    fixes: int = 0                  # 一共补转过几回：不算在 turns 里，可也有个头


def _leapt(star, at, gap, dark):
    """白星从 at 到了 star，隔了 gap 秒、灭了 dark 秒：是不是换到别的一只身上去了。锁着的时候镜头跟着它，同一只的星只会慢慢挪：灭得够久、一眼就到了老远的地方，都是换了；
    刀光盖住两三眼，人又扑到了跟前，星是往下挪的，往旁边、往高处去了一大截的才是。"""
    x, y = star[0] - at[0], star[1] - at[1]
    return dark >= DIZZY or math.hypot(x, y) > 160 + 900 * min(1., gap) or dark > .25 and (abs(x) > 200 or y < -80)


@lru_cache(maxsize=8)
def _eye(lean):
    """镜头低着 lean 度：(余弦, 正弦, 比脚底高几米, 在人后面几米)。"""
    cos, sin = math.cos(math.radians(lean)), math.sin(math.radians(lean))
    return cos, sin, PIVOT_M + ORBIT_M * sin, ORBIT_M * cos


def _spot_at(z, row, lean=LEAN):
    """离镜头 z 米、在画面第 row 行的，离脚底几米、离人几米。"""
    if not TILT:
        return EYE_M + (540 - row) / 960 * z, z - BOOM_M
    v, (cos, sin, lens, behind) = (540 - row) / FOCAL, _eye(lean)
    return lens + z * (cos * v - sin), z * (cos + sin * v) - behind


def _row_of(up, ahead, lean=LEAN):
    """离人 ahead 米、离脚底 up 米的，在画面第几行：_spot_at 倒过来算。"""
    cos, sin, lens, behind = _eye(lean)
    up, ahead = up - lens, ahead + behind
    return 540 - FOCAL * (up * cos + ahead * sin) / (ahead * cos - up * sin)


def _depth(tall, gap, row, lean=LEAN):
    """名牌挂得比身子高 tall 米，在画面上隔开 gap 个像素，身子在第 row 行：离镜头几米。"""
    cos, sin, *_ = _eye(lean)
    return FOCAL * tall * (cos + sin * (540 - row) / FOCAL) / gap if TILT else 960 * tall / gap


def _over(star, x, y):
    """(x, y) 那块名牌、那条血条，是不是就在这颗星那只的头上：走得越近隔得越开，头伸在身子前面的，偏开的也跟着变大。"""
    return 20 <= star[1] - y <= 480 and abs(x - star[0]) <= max(75., .7 * (star[1] - y))


def _murky(row):
    """来历不明：没见过它的名牌、字也没认清，圆标又没说它是别的种类。"""
    return row.skip and not row.known and row.kind == "小怪" and row.odd < 2 and (row.head is None or row.head.ours is None)


def _badge(foe):
    """血条上的圆标认成了什么，写进记录用。没认出来是空的，把握不大的带个问号。"""
    return "".join(ELEMENTS[i] for i in foe.elements.value or ()) + "?" * bool(foe.elements.value and foe.elements.sure < TRUST)


def _plain(one):
    """去掉合击：F 键同时是「对话」和「采集」（见 KEYS）。"""
    one = one or basic()
    return replace(one, order=tuple(slot for slot in one.order if slot != "coop"), moves={slot: move for slot, move in one.moves.items() if slot != "coop"})


class Play:
    """run() 从头打到尾；群落循环要的是 scout（只找、只走近，不打）、strike（打一小段）、cease、release、retreat，可以分开叫。

    team 按 1 到 3 号位给角色档案，不认识的填 None。level 是队伍大约几级，不知道就不拿它和敌人比。
    没招惹过的奇波没有血条，靠名牌和锁定的白星认：names 判断名牌上的字是不是要打的（heads.Names），不给就是谁都行。
    alone：这附近照资料只有要打的那几种，没看到过名牌的血条也算它们的；不是就不打，血条上不写名字。grand：要打的里面有本来就是精英的；sole：附近别的精英圆标都和它们不一样，精英的血条也能照圆标认。
    badges：不挑种类的时候，这一处单子上的几种血条上各是什么圆标：对不上的精英是别人家的，不打它，它咬得疼了才还手。不给就是不知道，那就都打。
    elements：要打的那几种各是什么属性（hud.ELEMENTS 的下标），不知道就不给。血条上有属性圆标，对不上的不是它们。telling：照资料这附近别的种类属性都不一样，对得上的就是它们。
    count 是这一群有几只，打够了只在原地转一圈，没有就走；exact：刷新点就这么几个，不会多出来，数够了不用等那一秒多，马上转。goals 是要依次走到、各转一圈找的站位，每一个是一个问法：还差几米、要往右转多少度（不知道往哪转的是 None）。
    homes 是这一群全部的刷新点，问法和 goals 一样：离它们太远的不追，在那边打倒的不算这一群的。不给就照 goals 量，放宽五米：站位只是刷新点里挑出来的几个。
    who 是单子上写的几号位上场打，0 是谁在场谁打；tell(哪一种, 话) 是要让用户知道的一句。
    roused：只打已经顶着血条、追着人咬的小怪，没招惹过的不去惹，锁到了也解开；精英一律不打，也不为它还手。捡东西被缠上的时候用。
    clear(往镜头的哪边几度, 几米) 问那边走不走得过去：没有坎、没有水、也没离这一群太远；不给就不知道，那就不闪着跑。post() 问人在哪、朝哪、每个刷新点在哪边，只写进记录。
    """

    def __init__(self, port, team=(None, None, None), policy=None, *, minutes=3., level=None, lookout=None, reader=None, diary=None,
                 seed=None, hesitate=(.02, .06), names=None, alone=False, grand=False, sole=False, elements=(), telling=False, count=0, goals=(), tall=None, aloof=False,
                 exact=False, clear=None, path=None, spot=None, unseen=None, scattered=True, post=None, homes=(), badges=None, arms=None, who=0, tell=lambda key, text: None, roused=False, scouted=False, lean=LEAN, gaze=None, pet=False, loyal=False, mine=0, late_until=-math.inf, hatch_until=-math.inf, lulled=lambda seconds: None, drops=None):
        policy = replace(policy or preset("稳妥"), lag_ms=LAG_MS, max_s=1800)       # 打多久由这里管
        self.port, self.level, self.diary, self.policy, self.alone, self.grand, self.sole, self.count = port, level, diary, policy, alone, grand, sole, count
        self.late_until, self.lulled, self.lull_at = late_until if FROM_FIRST and count > 0 else -math.inf, lulled, -math.inf          # 上一批最后倒下的那只，这一刻该重生了；站在跟前等它们等了几秒，报给流程
        self.hatch_until = max(self.late_until, hatch_until if count > 0 else -math.inf)         # 到这一刻都还可能有新的冒出来（_late）。还没到重生的点就打起来的，只收紧，不为它们留下
        self.sicced = self.sicced_at = -math.inf                 # 正让奇波打着的是哪一只（锁上它的时刻）；从什么时候开始打它的
        self.kibo_lit, self.sic_at = False, -math.inf           # 奇波技的图标亮不亮；最近一回隔空挥一下、让奇波去打是什么时候
        self.reared = 0                         # 打倒第几只以后，为头顶上那只往后退过了
        self.pet, self.stowed_at = pet, -math.inf              # 自己的奇波跟在身边、会自己打；什么时候把它收回去的
        self.loyal = loyal                      # 带着的是星云伊欧：人挥一下它才打一下，三十米、头顶上都够得着
        self.gaze, self.north, self.gazed, self.doubt, self.slip_at, self.spun_at = gaze, None, None, -math.inf, -math.inf, (-math.inf, 0.)          # gaze(画面)：小地图上量出来的镜头方向；一度没转的时候朝哪边；最近一回量到的 (时刻, 几度)；差得多、只看了一眼的那一刻；最近一回发现转了没转成；自己最近一回转 (转完的时刻, 几度)
        self.lean, self.sunk = lean, ROW_DEG * (LEAN - lean)            # 这一场镜头低几度；镜头抬高了的，画面上边那几条线跟着往下挪几个像素
        self.elements, self.telling, self.tall, self.aloof = {frozenset(one) for one in elements}, telling, dict(tall or {}), aloof
        self.lookout, self.reader, self.brain = lookout or Lookout(), reader or BattleHud(), Controller([_plain(one) for one in team], policy)
        self.fingers = Fingers(port, self.brain, random.Random(seed), hesitate, log=self._note)
        self.heads = Heads(names, rare=self.lookout.written, level=lambda level: self.roused or self.levels.append(level))         # 只打顶着血条的：旁边没招惹过的几级不算数
        if getattr(port, "asks", None) is not None:             # 日服打了汉化的：名字没读懂的那几只不打（_Quick.read_name）
            self.heads.plain, self.heads.strange = lambda: port.plain, port.odd_name
        self.heads.high = {name for name, metres in self.tall.items() if metres >= TALL}
        self.tally, self.end, self.said = Tally(self._whose, lambda t: [(head.x, head.y + 20, self.jumping and self.prey is not None and head is self.prey.head)
                                                                       for head in self.heads.steady(t, .35)]), None, ""
        self.tally.strange = self._strange
        self.scouted, self.pops = SCOUT and scouted and not roused, {}          # 来的路上看清了这里没有特殊奇波；(哪块名牌, 什么时候露面的) → 是不是刚在眼前冒出来的
        if self.scouted:
            self.lookout.vouch(port.now() - SETTLE)
        self.roused, self.blood = roused, None              # blood：在场的那个人最近一次看清还剩百分之几的血
        self.prey, self.peace, self.most = None, False, 0       # 正朝着去的那只；只看不打；一共见过几只
        self.empty = self.unread = False    # 只看不打时转满了一圈：一只也没有；有名牌，字一直认不出来
        self.counted = self.spares = 0      # 上次清零时打倒了几只；锁上了又解开过几次
        self.puzzled = 0.                   # 对着认不出的名字，前前后后一共花了多久
        self.centred = {}                           # 为了先打近的那只，朝哪块名牌对正过几回
        self.riled_at = -math.inf                   # 流程说挨打了，最近一回是什么时候
        self.tries = 0                              # 放手以前先弄清是谁（_sounds），一处为几只这样过
        self.vex_at, self.vexes = None, 0           # 从什么时候起有凭据说还有一只在打我们，为它退开又找过几圈
        self.flown = False                  # 有没有飞着的：锁着量出来过太高、后来没看到它降下来，或者名牌在高处看清过
        self.beyond = self.shied = 0        # 怎么走都够不着、放过了几回；名字、圆标认不清，没敢打的有几回
        self.exact, self.clear, self.post, self.post_at = exact and count > 0, clear, post, -math.inf
        self.path = path                    # path(右边几度, 几米)：对着碰撞网格，走到那里先朝哪边迈。(右边几度, 到拐弯几米, 一共几米, 走到头还差几米)；走不近了头一样是 None；认不出自己在哪整个是 None
        self.spot = spot                    # spot()：人这会儿在哪（世界米），认不出是空的。按着走、位置却老不变，就是顶着石头
        self.scattered = scattered          # 刷新点散得开、或者中间有东西挡着：数够了也要一个个核对过才走
        self.unseen = unseen                # unseen(转完一圈站过的地方, 打倒时站的地方)：哪个刷新点还没看过，返回走过去的问法（和 goals 一样）；都看过了是空的
        self.views = deque(maxlen=6)        # 小地图上最近几眼量出来的镜头方向：(什么时候, 几度)
        self.last_far = -math.inf, 3., 0.   # 最近一眼锁着的那只：(什么时候, 离人几米, 在镜头右边几度)
        self.fars = deque(maxlen=60)        # 上面那个的老账：(什么时候, 几米, 在哪个方向（照 heads.pan 算）)
        self.stood_at, self.felled_at, self.rechecks = [], [], 0          # 转完一圈时站在哪；打倒时站在哪；为没看过的刷新点多走过几回
        self.nooks = None, False            # 够数以后问过的：那时候转完几圈、打倒几只，还有没有没看过的角落
        self.sicno = None                   # 这一眼为什么没让奇波隔空打，记一笔
        self.skirts, self.skirt_at = 0, -math.inf          # 有东西挡在中间、横着绕开过几回；什么时候才能再绕
        self.anchor, self.anchor_at, self.trod_at = None, -math.inf, -math.inf          # 按着走的时候最近一次真挪开的地方、时刻；最近一眼还按着
        self.snags, self.snag_at, self.bide = 0, -math.inf, (-math.inf, "", -math.inf)          # 顶住过几回、最近一回；(到什么时候, 往哪边挪；空的是站着让奇波打, 从什么时候起)
        self.road, self.wing = None, ""     # 最近问到的：(什么时候, 朝哪边, 几米, 问到的)；绕着走的时候一起按着的那个横键
        self.nearer = math.inf, -math.inf, -math.inf          # 绕着走：剩下最少几米、什么时候又近了、什么时候起在绕
        self.amisses = 0                    # 锁到别的身上去、换回来过几回
        self.perches, self.forsaken = 0, []         # 走不到跟前、锁定它让自己的奇波去打，用过几回；还不行、先不管的几条血条
        self.lofty, self.hung = 0, 0.       # 飞得太高、放过了几只；为这个一共等了多久
        self.ready = self.free = False      # 这一眼许不许往前走、许不许出手
        self.swaps, self.freed_at = 0, -math.inf        # 锁着的飞得太高，换去打低的：倒下一只以前换过几回；最近一次特意解开是什么时候
        self.many, self.count_at, self.shown = 0, -math.inf, 0      # 一眼里同时看得到的加上打倒的，最多几只；最近数的是哪一张画面、数出几只
        self.crowd = self.close = 0         # 同上，只数近处的（STAYS_SIZE）：最多几只；最近那一张数出几只
        self.gain_at = math.inf             # 最近一次有进展：倒了一只、血真的往下掉了。头一次碰上谁也从这里算起
        self.glimpse = -math.inf, 0.        # 最近一回看到还能打的，是什么时候、在哪个方向
        self.chase, self.chased_at = None, -math.inf    # 没打完、都看不到了，从什么时候起朝它们那边追着找；最近一次还在找是什么时候
        self.pursued = False                # 追着找过了，还没再打着谁：不再追一回
        self.nameless, self.foreign = 0, 0  # 飞得太高、放过了，又没看到过名牌的有几只；离站位太远的地方打倒了几只：不算这一群的
        self.shunned, self.returned, self.recalled = 0, False, False         # 锁到别的群里去、解开过几回；走回站位再看过一圈了没有，打起来以前、以后各一回
        self.heads.limit = self.level + TOO_HIGH if self.level else math.inf
        self.gaps = deque(maxlen=7)         # 最近几张画面各隔了多久
        self.trail = deque(maxlen=12)       # 星最近一秒多在哪：(什么时候, 横, 竖)。名牌看得慢，要拿同一张画面上的星来比
        self.fell_at = -math.inf            # 数出来的打倒几只，最近一次变是什么时候
        self.dim = 0                        # 这一圈里，一眼最多有几只是认了很久还认不准的。镜头一转同一只会像换了一只，不能一只只加起来
        self.shot = None                    # 正在看的这一张
        self.sidle = -math.inf, ""          # 往旁边挪到什么时候、往哪边
        self.detours = ["left", "right"]    # 往站位走卡住了，还能往哪边挪
        self.tugs = 0                       # 没打着，为这个按过几次锁定
        self.met, self.company_at, self.other_at = math.inf, -math.inf, -math.inf        # 头一次看到要打的；不该打的最近还在旁边；最近一次真看到它的血条
        self.badges, self.sore, self.whole = None if badges is None else {frozenset(one) for one in badges}, False, 0.        # 对单子外的精英还手了没有；这一场血最多的时候
        self.wary_at = -math.inf            # 碰都不能碰的，最近还在旁边
        self.arms, self.called, self.stuck, self.shy = arms, (None, -math.inf), Counter(), -math.inf        # 队里谁够得着远处；最近一回叫了谁上场、什么时候；每个人叫了几回没上来；隔着远打不中，先走近，到什么时候
        self.who, self.tell, self.there, self.stood, self.waited, self.afar_at = who, tell, 0, 0., 0., -math.inf         # 单子上写的是谁上场；连着几眼看到她在场；没看清、还没开打，为她站了多久；能叫了，等她上来等了多久；眼前最近一回有顶着血条、离得远的
        self.toil, self.brain.absent = 0., who                # 上回打倒一只以后，挥了多久
        self.volley = -math.inf, -math.inf  # 对着顶着血条的，从什么时候起隔着远打的、最近一眼
        self.held_up = 0.                   # 够得着却不许出手，连着多久了
        self.within = True                  # 上一眼够不够得着
        self.nudge, self.yoked, self.yoked_at = None, 0, -math.inf          # 刚推过镜头：(推完的时刻, 推了几度, 推以前名牌都在哪)；连着几回推了、名牌却没动，最近一回是什么时候
        self.balks = self.balked = 0        # 旁边有单子外的精英、怕打到它：先放下过几回；到最后也没敢打的有几只
        self.sought = 0                     # 从头找过几回了，一直没打着
        self.full_at, self.full_kills, self.settled = None, 0, True         # 只数够了以后，从什么时候起在找旁边还有没有；那时候数到几只；头一圈还没转完，数的还没定
        self.peel, self.peels = -math.inf, 0            # 往后退、让名牌上面那一行露出来，退到什么时候；退过几回
        self.held, self.jumping = -math.inf, False          # 从什么时候起一直锁着谁；锁着的刚倒，锁定可能正换到下一只身上去
        self.blow, self.out = (-math.inf, False), None      # 最近一刀什么时候挥的、是不是锁着谁挥的；星从哪一眼起不见的，正亮着是空的
        self.dark = 0.                                      # 这一眼以前，星灭了多久。中间没在看的不算灭
        self.unlit = 0.                                     # 最近一回看到星亮着，离再前面一回隔了多久。中间没在看的也算在里面
        self.eyed = -math.inf, 0., -math.inf            # 盯着的那只还顶着名牌的时候：从什么时候盯上的、在画面上哪里横、最近一眼是什么时候
        self.lit_at = -math.inf             # 星这一回灭以前，最后一眼亮着是什么时候
        self.hailed, self.clipped = (-math.inf, None), -math.inf         # 最近一次按「锁定它」：(什么时候说要按, 哪一块名牌)；哪一下锁定没认出星、存过图了
        self.swept = -1                         # 上一回每一面都按过锁定的时候，打倒了几只
        self.probed, self.smash = False, 0.     # 够数以后那一下锁定按过没有；这一场一刀打掉过的血，最多是百分之几
        self.lit, self.hop = None, False                    # 星最近一次亮在哪里、什么时候；这一眼是不是换到别的一只身上去了
        self.fresh, self.bars = False, getattr(self.reader, "bars", lambda frame, t: look(frame, t, fast=False, names=False).foes)          # 有没有血条还没看够；只看血条在哪
        self.star, self.foes = None, ()                     # 这一眼星在没招惹过的、血条看不到的那只身上：在哪；看到的血条，锁没锁着照这个改过
        self.rounding = -math.inf           # 最近一回照碰撞网格绕着走是什么时候
        self.astray = -math.inf             # 最近一次看到一颗说不清来历的星（_stray）是什么时候
        self.led, self.mark, self.swing = False, (0., -math.inf), 0.        # 锁定是不是正带着镜头转；锁着的那只最近一次看到时在镜头的哪边（度）、什么时候；这一转里最快的一眼挪了几度
        self.homes, self.roam = tuple(homes) or tuple(goals), ROAM_M if homes else ROAM_M + 5.
        # 来的路上看清了没有特殊奇波、又带着自己的奇波的：单子外的精英贴上来、锁定挑中了它，也照打，不解开、不绕。照样不专门去找它，不算只数。
        # 主人 12-29：「宁愿错杀也不要漏杀」。以前不打它，它贴着人挡住路，四只蝴蝶就在十米外，人站在原地走不动，判成卡住走人（20261229_162557 第 4 场）
        self.brawl, self.hewn, self.jams = BRAWL and HASTE and self.scouted and pet, -math.inf, 0           # hewn、jams：最近一回打挡路的是什么时候、让挡住过几回
        self.mine, self.guests = mine, []       # homes 里头几个是这一群自己的，后面是挨着的那几群的（0 是全都算自己的）；在挨着的那几群跟前打倒的，各是 homes 里第几个
        self.trace = deque(maxlen=12)       # 最近一秒多，人离最近的刷新点几米：(什么时候, 几米)
        self.outsider_at = -math.inf        # 最近一次看到一块认准了是单子外的名牌，是什么时候
        self.aloft_at = -math.inf, 0.       # 最近一回放过一只飞得太高、名牌一直没看到的，是什么时候、它在哪个方向。和上面那个分开：同一个方向低处的照打
        self.shun_at = -math.inf, 0.        # 最近一回解开别的群里的，是什么时候、它在哪个方向
        self.bites = math.inf               # 跑开的时候挨了几口就不跑了（外面填，群落循环的「挨打就还手」）。不填就跑满
        self.pinned = "unsure"              # 上一回没跑开是哪一种：chased 真有谁追着打；unsure 说不准
        self.posts = tuple(goals)           # 要去看的站位。goals 是还没去的，heading 是正往头一个那里走
        self.goals, self.heading = list(goals), bool(goals)
        self.way, self.again_at = None, -math.inf       # 往站位那边走：[最近时还差几米, 什么时候, 上一眼是什么时候, 转过几回大弯]；没找到，什么时候再找一遍
        self.began = self.ui_at = self.got_at = port.now()       # 开始；最近一张认得出战斗界面的画面；最近一次拿到新画面
        self.until = self.began + 60 * minutes
        self.seen_t = self.slow_at = self.foe_at = self.turn_at = self.picture_at = -math.inf
        self.quiet_at = self.fresh_at = self.began      # 最近一次看清没有特殊奇波；这一段从什么时候起一直在看
        self.healthy = self.bosses = 0      # 连着几次看清了主控的血；连着几次看到首领血条
        self.newest = -math.inf             # 跟前最晚露面的那只，什么时候露面的
        self.known, self.passed = {}, {}    # 见过的每一块名牌；打起来以后才看到、不用等两秒的，和它们那时候的露面时刻
        self.bare_at = self.bare_mark = -math.inf       # 说不出是哪块名牌的（血条、只有一颗星的）最晚一只什么时候露面，要等的、见过的
        self.drifted = 0.                   # 等单子上那一位上场的时候，往前走了多久
        self.fit_at = self.came_at = self.round_at = -math.inf          # 最近一次看到够得着的（没说它太高的），是什么时候；最近一次走到一个站位；最近一次转完一圈
        self.lofts = deque(maxlen=8)        # 先放下、放过的几只：(什么时候, 在哪个方向)
        self.missed = None                  # 定位断了、没走到就算到了的那个站位：走以前再去一趟，只补一回（补过是 False）
        self.later = []                     # 嫌太高、先放下的几只各在哪个方向，走以前再看一眼
        self.homing = False                 # 打完离得远了，正走回这一群：只数够了也要走到
        self.calm, self.crowd_at = 0, -math.inf         # 接连几眼跟前的血条头上都没写 SPECIAL；最近一次围着一堆是什么时候
        self.peeks, self.holds = 0, []          # 为高处那只多看过几回；这一眼不许挥的缘故
        self.skied, self.rear = [], (0., 0.)            # 在高处看清过、还没打的那几块名牌；为了看它们，从什么时候到什么时候往后退
        self.nipped = -math.inf             # 转着找、眼前没有谁，却挨了一口：最近一次是什么时候
        self.cut, self.sums, self.alive_at, self.cut_from = 0, deque(maxlen=60), -math.inf, -math.inf         # 照掉落往下改了几只；最近几秒每一眼数的是几只；最近一次看到单子上的还剩三成血以上；改以前最后一只是什么时候倒的
        self.owed = self.even = 0           # 照掉落补数了几只；从血条数到几只的时候起，对着掉落数
        self.glanced = -math.inf, -1        # 走以前回头再看先放下的那只：什么时候看的、那时候打倒了几只
        self.askew = -math.inf              # 它就在跟前、偏到一边去了，停脚等镜头跟过来，等到什么时候
        self.shove = -math.inf              # 顶着血条的老打不中，往前走到什么时候
        self.asides = []                    # 单子外的血条最近在哪几个方向：(什么时候, 方向)
        self.confused = 0                   # 血条挤在一起、说不清锁着谁，解开过几回
        self.loosed = 0                     # 锁定跳到远处单子外的小怪身上，解开过几回
        self.levels, self.downs, self.says = [], set(), NONE
        self.calm_at, self.battling, self.bars_at = self.began, False, -math.inf     # 最近一眼没在打是什么时候；是不是打起来了；最近一次看到血条
        self.near, self.reach, self.step = False, NEAR, None        # 够不够得着；多大算够得着；(从什么时候, 多大) 起没有再变近
        self.tried = -math.inf              # 什么时候开始站着打的
        self.swung, self.thought, self.lapse = 0., self.began, 0.       # 上次掉血以后，真在打的时间一共多久；上一次看其余的是什么时候，离这一眼多久
        self.leg = self.search = self.toward = None     # (往哪走, 什么时候按下的)；正转着找的这一轮；这一只从什么时候开始朝它走
        self.rested = -math.inf             # 走路键松开以后，什么时候才能再按
        self.strode_at = None               # 从什么时候起一直往前走着、没转过弯
        self.square_at = -math.inf          # 最近一次往前走满了 SQUARED_S、没转过弯：那时候人脸和镜头朝着一边
        self.forth_at = self.bent_at = -math.inf        # 最近一次按着往前走；最近一次转了大半个弯、横着走、往后退
        self.struck_at = None               # 第一次出手
        self.reader.tallest = max((self.tall.get(name, 0.) for name in (getattr(names, "first", None) or getattr(names, "wanted", ()))), default=0.)
        self.reader.tallest *= ON_US and self.reader.tallest >= TALL
        port.aside(.05, self.lookout.far)
        port.aside(.12, lambda frame, t: self.heads.take(frame, t, self.reader))
        port.aside(.12, lambda frame, t: self.heads.read(self.reader, getattr(port, "read_name", port.read)))
        port.aside(.7, self._words)
        self.hung_up, self.extra_at = False, -math.inf                  # 开打以前就挂在左边的掉落认过没有；最近一次看到单子外的血条
        self.drops, self.drops_told = drops or Drops(), False           # 左边今天还出不出「尤尼」；这一场算过没有
        self.purse, self.coins, self.short = Purse(), 0, None           # 左边的掉落；从第几行起算；从什么时候起血条数的比掉落的少
        if LOOT and (spoils := getattr(self.reader, "spoils", None)):
            port.aside(.2, lambda frame, t: self._pocket(spoils(frame), t))
        self._trace = _FightTrace(self) if TRACE_FIGHT and self.diary else None
        if self._trace:
            self.fingers.trace, self.fingers.log = self._trace, self._trace.action

    # ---- 对外 ----

    def run(self):
        try:
            while self.end is None:
                self._beat()
            chased = self.chased()
            if self.end.why in AWAY and (chased or self.struck_at or self.near or self.reader.hurt or self.end.why == "boss") or (
                    self.end.why in ("won", "fled", "none") and chased):
                gone = self.retreat()
                why, more = self.end.why, ("已经跑开了。" if gone else "没能跑开，人可能还在挨打，请看一眼。" if self.pinned == "chased" else
                                           "没看清是不是都甩开了，请看一眼。")
                more = "旁边还有别的在追你，没去打它。" * chased + more
                if self.lookout.sure:
                    why, more = "special", more + "路上看到了特殊奇波，没有碰它。"
                if halted := self.port.stopped():
                    why, more = "halted", halted
                self.end = replace(self.end, why=why, text=self.end.text + more)
                self._note(away=gone, then=why, text=self.end.text)
            return self.end
        finally:
            self.release()
            if self.diary:
                self.diary.close()

    def scout(self, seconds=.1):
        """只找、只走近、只认名字，一下都不打。返回眼前这一群有几只：转满一圈都没有是 0，还没弄清是 None。"""
        self.peace = True
        try:
            self.strike(seconds)
        finally:
            self.peace = False
        return self.sight()

    def sight(self):
        """看得到的、记着没倒的一共几只。刚冒出来的精英怪多半是路过的，不算。"""
        passing, prey = "" if self.grand or self.heads.free else "精英", self.prey
        held = prey is not None and prey.held and not prey.over and (self.heads.free or prey.let or prey.head and prey.head.ours)       # 别的都没有，只剩正锁着的那只：字认不清、照资料放行的，名牌高出画面的，还没看到名牌的
        return sum(not row.skip and not row.extra and row.kind != passing for row in self.tally.rows) + self.heads.there(self.seen_t) or (1 if held else 0 if self.empty else None)

    def left(self):
        """还剩几只，没打完就至少是一只：走出镜头的不算打倒。"""
        return max(self.most - self.tally.kills, self.sight() or 0, 1)

    def full(self):
        """该有的只数已经打够了：再打的都是旁边多出来的。"""
        return self.tally.kills > 0 and self._enough()

    def more(self):
        """够数以后，转圈又找到、打倒的有几只。"""
        return max(0, self.tally.kills - self.full_kills) if self.full_at is not None else 0

    def chased(self):
        """有没有不该打的正顶着血条在旁边：招惹过的，或者自己冲上来的精英怪。它贴着脸的时候血条常常认不出来，所以三秒内看到过就算。"""
        return self.seen_t - self.company_at < 3.

    def rile(self):
        """自己真的挨了咬（battle/blows.py）：单子外的精英也马上还手，不等血掉一成半。单子上那一位还没上来、已经等了一会儿的，不等了，用在场的打。
        主人 2026-12-30：「挨打了就要还击不然会死，除了特殊奇波」。特殊的、说不清的照旧一下不打：那几道检查不归这里管。"""
        self.riled_at = self.seen_t
        self._turn_on()
        if self.who and self._awaits() and self.stood + self.waited >= RILED_S:
            self._pass_over("bitten", "正在挨打，等不及换她上来")

    def strike(self, seconds=.3):
        """打一小段，返回时手上没有攻击键；正走着的接着走，由下一段或者 cease() 来松。还没完返回 None；完了返回 End，以后一直是它，不会再出手。"""
        now = self.port.now()
        if now - self.got_at > BLIND:
            self.ui_at = self.got_at = now
            self._back(now)
        until = now + seconds
        while self.end is None and (self.port.now() < until or self._swapping() or self._about_to(until + LAST)):
            self._beat()
        for _ in range(3):                          # 刚点下去的那一下按够了再松：以前一段正好到点就当场松开，五下里约有一下按得太短，游戏收不到
            if self.fingers.held and self.fingers.held[0] == "attack" and (left := self.fingers.held[1] - self.port.now()) > 0:
                self.port.shot(math.inf, left)
        self.fingers.drop("target", "dodge", "jump")        # 等着按的锁定、闪避留到下一段：它们不伤人，每段都作废就老也按不下去
        return self.end

    def _about_to(self, by):
        """这一段到点了，刚定下来的那一刀正好排着队：多等它一下。段末一律作废的话，碰巧每段都在刚定下来的时候到点，就一刀都挥不出去。等的时候照样一眼一眼看着。"""
        due = self.fingers.next
        return due is not None and due[1].action == "attack" and due[0] <= by and self.port.now() < by

    def cease(self):
        """立刻停手、站住：还没按下去的作废，按着的松开。"""
        self.fingers.drop()
        self._go(None)

    def release(self):
        self.cease()
        self.port.release()
        if self._trace:
            self._trace.flush()
            if self.end is None:
                self._trace.write(t=round(self.port.now() - self.began, 3), trace_stop=True)
        self._tell_drops()                      # 先松开键再记账

    def _tell_drops(self):
        """这一场收手了：倒了几只、左边一行「尤尼」都没有的，告诉一整趟共用的那一份。最后几秒没看清的不算。"""
        if self.drops_told or not LOOT:
            return
        self.drops_told = True
        looks = self.purse.looks
        kills = self.tally.kills + self.cut         # 照掉落改少了、还没改回来的也算
        if kills and not self.purse.count and looks and self.purse.sees(looks[-1][0]):
            self.drops.none(kills)
            if self.drops.dry:
                self._note(dry=self.drops.kills)

    def retreat(self, seconds=25.):
        """往镜头这边跑，跑到三秒没有敌人跟着。成了返回 True。这期间只躲，不出手。
        跑着挨了 bites 口的不接着跑：往后退着跑甩不掉它，二十几秒血能掉掉大半（20261231_040905 从满血跑到三成），pinned 说 bitten。
        没成的，pinned 说是哪一种。血条、预警、掉血、首领血条，看到过两样的才算真有谁追着打：没打起来的时候，路边的灯、别人在旁边打的那只，也会像其中一样（玩家 2026-12-24）。"""
        self.cease()
        self._say("正在跑开")
        self.brain.end, self.pinned = Intent("retreat", "先撤"), "unsure"
        began, calm, looks, signs, way = self.port.now(), None, 0, set(), None
        lit = dark = None                           # 预警从什么时候起一直没歇过；从什么时候起没亮
        blows, bit = Blows(), set()
        until = began + seconds
        self.ui_at = self.got_at = began            # 以前那一阵没在看，不算看不到：不然一眼都没看就说跑不开
        try:
            while (now := self.port.now()) < until and not self.port.stopped():
                shot = self._next(now)
                if shot is None or not shot.ui:
                    if shot is not None or self.port.now() - self.got_at > BLIND:       # 跑的时候不出手，等下一张不用马上松：电脑卡到一秒一两张，一张一松就等于站着不动
                        self.cease()
                    elif way and self.leg is None:
                        self._go(way)                       # 换个方向、松一下再按的，别等到下一张才按下去
                    if self.port.now() - self.ui_at > 3 * BLIND:
                        return False
                    continue
                self.ui_at = shot.t
                self.lookout.glance(shot.frame, shot.t)
                gone = shot.t - began                       # 退了三秒半还没甩开，多半是背后也站着一只：横着挪一秒多再退
                way = "back" if gone % 5 < 3.5 else "left" if gone % 10 < 5 else "right"
                self._go(way)
                reading = self.reader.read(shot.frame, shot.t)
                blows.take(shot.t, reading.active, reading.hp)
                bit |= {tuple(blows.bites[-1][:1])} if blows.bit == shot.t else set()
                if len(bit) >= self.bites:
                    self.pinned = "bitten"
                    return False
                intent = self.brain.react(reading)
                if intent is not None and intent.action == "dodge":
                    self.fingers.take(intent, shot.t)
                foes = self.reader.hud.foes or ()
                if (self.reader.hud.star or any(foe.locked for foe in foes)) and shot.t - self._pressed() > PRESS:
                    self.fingers.take(Intent("target", "解开锁定再跑"), shot.t)         # 锁着的时候往后走是一步步退，跑不开
                near = [foe for foe in foes if where(foe)[1] > NEAR / 2]
                fresh = {name for name, seen in (("血条", near), ("首领", any(foe.kind == "首领" for foe in near)), ("预警", reading.alerts),
                                                 ("掉血", self.reader.hurt), ("界面", not foes and reading.in_battle)) if seen}
                signs |= fresh
                calm, looks = (None, 0) if fresh else (calm or shot.t, looks + 1)
                if calm and shot.t - calm >= CALM_S and looks >= CALM_LOOKS:
                    self.pinned = ""
                    return True
                if not reading.alerts:
                    dark = dark or shot.t
                    continue
                lit, dark = shot.t if lit is None or dark and shot.t - dark >= 1. else lit, None          # 歇过一秒的是有谁一下一下在打，只是血条在镜头外面、每下都闪开了：照旧跑到甩开
                if signs <= {"预警", "界面"} and shot.t - lit >= ALERT_S:
                    return False
            self.pinned = "chased" if len(signs - {"界面"}) > 1 and not self.port.stopped() else "unsure"          # 「界面」说在打，本来就是照另外那几样推出来的，不算一样
            return False
        finally:
            self.cease()
            self._note(ran=round(self.port.now() - began, 1), signs=sorted(signs), looks=looks, pinned=self.pinned)

    # ---- 一拍 ----

    def _back(self, t):
        """隔了一阵没在看（过场，或者群落循环两段之间），各样计时从现在起重新算。"""
        self.quiet_at = self.fresh_at = t
        self.foe_at = t if self.foe_at > -math.inf else self.foe_at
        self.search, self.step = self.search if self.peace else None, None

    def _next(self, now):
        """到点的先按、先松，再等下一帧。等的时候不会睡过下一次该按该松的时刻，也不会睡过该松手的时刻。"""
        self.fingers.tick()
        fresh = self.got_at + STALE - now
        shot = self.port.shot(self.seen_t, max(0., min(.05, self.fingers.wake() - now, fresh + .001 if fresh > 0 else .05)))
        if shot is not None:
            self.gaps.append(shot.t - self.seen_t)
            self.seen_t, self.got_at = shot.t, self.port.now()
            if self.diary and shot.t >= self.picture_at:
                self.picture_at = shot.t + 1
                self.diary.picture(shot.frame, shot.t - self.began)
        return shot

    def _beat(self):
        if why := self.port.stopped():
            return self._finish("halted", why)
        shot = self._next(self.port.now())
        if shot is None or not shot.ui:
            return self._dark(shot)
        t = shot.t
        if t - self.ui_at > BLIND:
            self._back(t)
        self.ui_at = t
        # 先看有没有特殊奇波，再谈别的：这一帧看到了，这一帧就不会再出手
        says = self.lookout.glance(shot.frame, t)
        changed, self.says = says != self.says, says
        if changed:
            self._tell(says, shot.frame)
        if says in (MAYBE, FOUND):              # 来路看清了的那句话，从这一眼起不作数
            self.scouted, self.brawl, self.calm = False, False, 0
            self._stow(t)
        if says == FOUND:
            self.brain.react(Reading(t, special=True))
            return self._finish("special", "" if self.struck_at else "附近有特殊奇波，没有开打。")
        if says == NONE:
            self.quiet_at = t
        elif t - self.quiet_at > 5 and not self.peace:          # 只看不打的时候，等多久由群落循环定
            return self._finish("unsure")
        if changed and says != NONE:        # 像有、看不清：手上的当场松开，站住。以后只许闪开
            self.fingers.halt()
            if says == MAYBE or not HASTE:
                self._go(None)
        ready = says == NONE and self.healthy >= 3
        free = ready and (self.lookout.clear_for(t) >= SETTLE or self._eased(t)) and t - self.heads.at < 1.         # 名牌一秒没查过：旁边冒出来的看不到
        intent = self.brain.react(self.reader.read(shot.frame, t, slow=False))
        if intent is not None:
            if intent.action != "dodge" and (not free or not self.free or not self.within or self.peace or self._awaits() or self._mixed(t) or self._unseen(t)):       # 现在不许出手，那就躲。旁边有不该打的、锁着的还没看过名牌的也一样：反制会打到它。够不着、正要走近的也躲：反制跟着那一刀一起作废，就两样都没按，白挨一下
                intent = replace(intent, action="dodge", at=intent.hit - self.policy.dodge_lead_ms / 1000)
            self.fingers.take(intent, t)
            self.fingers.tick()
        if t >= self.slow_at:
            self.slow_at = t + SLOW
            if self._trace:
                self._trace.mode = self._trace.at = None
            self._think(shot, free, ready)
            if self._trace and self.end is None and self.tally.kills:
                self._trace.report()
        elif self.fresh:
            self._peep(shot.frame, t)

    def _eased(self, t):
        """来的路上小地图一路看清了没有特殊奇波、刚落地这几秒：眼前的本来就在这里，不为「又多出来一只」从头等两秒。真是在眼前冒出来的、露面还不满两秒的，照旧等。
        12-29 实机（20261229_183808）十六场里十一场，锁上以后还白站一秒多，头一刀都在第 2.5 秒。"""
        return (SWIFT_AIM and HASTE and self.scouted and self.pet and t - self.began <= EASE_S and self.lookout.clean_at >= t - .3 and not self.heads.lurking(t)
                and not any((self._popped(head, t) or self._late(head.born)) and not self._ripe(head, t) for head in self.heads.fresh(t)))

    def _peep(self, frame, t):
        """有血条还没看够，两次细看中间的那一张也看看它头上有没有 SPECIAL：看够眼数只用一半的工夫。对得准是哪一条的才算看过一眼。"""
        bars = [((_middle(foe), foe.box[1]), self.heads.look(frame, foe, t, self.reader), self._legible(foe)) for foe in self.bars(frame, t) or () if foe.kind != "首领"]
        for row in self.tally.rows:
            near = [(said, plain) for at, said, plain in bars if math.dist(at, (row.x, row.y)) < 80] if row.seen == self.thought else ()
            row.rare |= any(said for said, _ in near)
            if near == [(False, True)]:
                row.clean, row.again = row.clean + 1, row.again + 1
            elif near == [(False, False)]:
                row.dim += 1
        if any(said for _, said, _ in bars):
            self.fingers.halt()
            self._stow(t)
            self._go(None)
            if self._trace:
                self._trace.tail("unclear")

    def _stow(self, t):
        """像有特殊奇波：先把自己的奇波收回来，它在外面会自己接着打，特殊的那只会被它打死。只按这一下，再按又出来了；虚惊一场的，下一处开打前再召。"""
        if not self.pet:
            return
        self.fingers.drop()
        if self.port.down("pet"):               # 当场按，不排队：排着队的会让 halt()、drop()、紧急躲招作废，那时候又已经当成收好了，奇波就一直在外面打（2026-12-29 审查）。没按成的下一眼接着按
            self.port.shot(math.inf, STOW_S)
            self.port.up("pet")
            self.pet, self.stowed_at = False, t
            self._note(press="pet", why="像有特殊奇波，先把自己的奇波收回来")

    def call(self):
        """自己的奇波没在外面：召出来。和收回去的那一下一样当场按。按成了返回真；出来没有要再看右边那行字才算，这之前 pet 是 None：说不准的不能再按，按反了就把它又放出来。"""
        if not self.port.down("pet"):
            return False
        self.port.shot(math.inf, STOW_S)
        self.port.up("pet")
        self.pet = None
        self._note(press="pet", why="自己的奇波没在外面，召出来")
        return True

    def _tell(self, says, frame):
        """有没有特殊奇波，说法变了，记一笔。说像有、说有的，写上是哪个信号、几分像、在画面上哪里，再把小地图那一圈和看到的那一块存下来：认错了好找原因。"""
        clue = getattr(self.lookout, "clue", None) if says in (MAYBE, FOUND) else None
        signs = {name: round(at - self.began, 2) for name, at in self.lookout.firsts().items()} if clue else {}         # 图标、标记、头上的字各是第几秒头一次看到的；眼前那几块名牌露面多久了
        self._note(special=says, **{} if clue is None else dict(**signal(says, clue), signs=signs, plates=[(round(head.x), round(head.born - self.began, 2)) for head in self.heads.fresh(self.seen_t)]))
        if clue and self.diary:
            keep_signal(self.diary, clue, frame, self.lookout.circle)

    @property
    def faint(self):
        """这一场说「有」，只凭头上像写着 SPECIAL，一眼都没看清楚，从那一眼起也一刀没再挥过：回去看了没有，就不用叫他来。挥过的，说不准就是给打没了。"""
        words = tuple(self.lookout.words) if self.lookout.faint else ()
        first = next((t for t in words if words[-1] - t <= self.lookout.AGAIN), -math.inf)
        return bool(words) and max(self.fingers.last.get(name, -math.inf) for name in HURTS) <= first + .3          # 看这一眼的工夫里，前一刀可能正好按下去

    def _halt_s(self):
        """多久没有新画面就站住。慢电脑两张画面本来就隔两三百毫秒，照 STALE 算就是走一步停一步：还没打起来、正往前走、放哨说没有的时候，放宽到平常间隔的一倍三，最多 STRIDE_BLIND。攻击键不放宽，照旧只认 STALE。
        打起来以后不放宽：试过，会一直走进怪堆里，血条进进出出，慢电脑每回看满十八眼要四五秒，看到最后一只都没打，反而多漏。"""
        usual = statistics.median(self.gaps) if len(self.gaps) > 3 else 0.
        return max(STALE, min(STRIDE_BLIND, 1.3 * usual)) if self.ready and not self.battling and self.says == NONE and self.leg and self.leg[0] == "forward" else STALE

    def _dark(self, shot):
        """这一拍没有能用的画面：新画面没来，或者认不出战斗界面。先松手，再站住，太久就停。"""
        now = self.port.now()
        if shot is not None or now - self.got_at > STALE:
            self.fingers.drop()
        if shot is not None or now - self.got_at > self._halt_s():
            self._go(None)
        if self._trace and (shot is not None or now - self.got_at > STALE):
            self._trace.tail("blind", round(now - self.began, 3))
        started = self.seen_t > -math.inf
        hidden = max((at + HIDES[name] for name, at in self.fingers.last.items() if name in HIDES), default=0.)
        if now > max(self.ui_at + (BLIND if started else 3 * BLIND), hidden) and not self.peace:
            if shot is not None:
                self._unread(shot.frame)
            self._finish("blind")

    def _unread(self, frame):
        """认不出战斗界面，这一场不打了：写下是哪一样没认出来、差多少，再把那两块存成小图。
        12-30 玩家的璐璐卡就是这样，日志里只有一句看不清，猜了半天才知道是键边上多一圈环、没带奇波少一格。"""
        self._note(blind=unread(frame))
        if self.diary:
            for name, box in UNREAD.items():
                self.diary.clip(frame, box, name, "认不出")

    def gazing(self):
        """镜头朝哪边（度）：小地图上量出来的，加上量完以后自己转的。没量到过、好一阵没再量到的是 None。"""
        return None if self.north is None or self.port.now() - self.gazed[0] > GAZE_S else (self.north + self.heads.pan) % 360

    def _bearings(self, shot):
        """量一眼镜头真的朝哪边，和自己记着转了多少的对一对，差了就改过来。刚下坐骑那一秒、锁着谁的时候推镜头，游戏都不理，自己却以为转过去了
        （12-29 实机：十场里七场头一下白转，人先朝反了走一秒；第 4 场转着找剩下的那只，五面一面都没转成）；锁定带着镜头转了多少，也只有这样才知道。"""
        t = shot.t
        if self.gaze is None or (pan := self.heads._pan(t)) is None or (yaw := self.gaze(shot.frame)) is None:
            return
        self.views.append((t, yaw))
        if self.north is None:
            self.north, self.gazed = yaw - pan, (t, yaw)
            return
        was, self.gazed, off = self.gazed, (t, yaw), (yaw - self.north - pan + 180) % 360 - 180
        if abs(off) >= LEAP_DEG and (t - was[0] > .6 or _apart(was[1], yaw) > 8.):          # 一下差得多的，连着两眼都这么说才信
            self.doubt = t
            return
        self.doubt = -math.inf
        if abs(off) < OFF_DEG:
            return
        ended, asked = self.spun_at
        mine = t - ended < 1. and abs(asked) >= 15.
        if mine and abs((asked + off + 180) % 360 - 180) <= .3 * abs(asked):          # 真转过去的不到三成：没转成
            self.slip_at, off = t, off if off * asked < 0. else -asked
            self.yoked, self.yoked_at = self.yoked + 1 if t - self.yoked_at < 2. else 1, t
            self._note(unturned=round(asked))
        if mine and abs(off) >= 15.:            # 没转成的、只转了一半的：马上可以再转
            self.turn_at = min(self.turn_at, t)
            self.tally.turned(off)
        self.heads.true(off, t, ended if mine else math.inf)

    def _unsettled(self, t):
        """刚转了个大弯，还没量到真的转过去了：先别迈步，不然多半朝反了走。"""
        ended, asked = self.spun_at
        return self.north is not None and abs(asked) >= 60. and t - ended < SWING_S and (self.gazed[0] <= ended + .06 or t <= self.doubt or self.slip_at >= ended)

    def _think(self, shot, free, ready):
        """其余的看一遍，决定打、走、找，还是该结束了。free 是许不许出手，ready 是许不许往前走。"""
        self._bearings(shot)
        t, reading, self.shot = shot.t, self.reader.read(shot.frame, shot.t, fast=False), shot
        foes = self.reader.hud.foes
        self.bars_at = t if foes else self.bars_at
        if reading.in_battle is False or foes is not None and t - self.bars_at > 1.:         # 血条没了一秒，游戏就不算在打了，图标又会亮；读数的要等四秒才肯说没在打
            self.calm_at, self.battling = t, False
        elif reading.in_battle and not self.battling:
            self.battling = True
            self.lookout.hidden(self.calm_at)
        said = [(foe, self.heads.look(shot.frame, foe, t, self.reader)) for foe in foes or () if foe.kind != "首领"]
        if any(one for _, one in said):        # 顶着血条的，头上写着是特殊奇波：这一眼就停手，下一眼还是就下结论
            for row in self.tally.rows:         # 记着的那条当场记成不打：下一眼它可能整条让树枝挡住，过半秒多再露出来就对不上了
                row.rare |= any(one and math.dist((row.x, row.y), (_middle(foe), foe.box[1])) < 160 for foe, one in said)
            self.calm = 0
            self.fingers.halt()
            self._stow(t)
            self._go(None)
            if self._trace:
                self._trace.mode = "unclear"
            return
        close = [one for foe, one in said if where(foe)[1] >= BADGE / (SWEEP_M + BOOM_M)]
        self.calm += bool(close) and all(one is False for one in close)         # 那一行在画面外面的、跟前还一条血条都没有的，这一眼不算
        blow, wary = self.fingers.last.get("attack", -math.inf), self.heads.lurking(t)
        self.heads.stirred_at = max(blow, self.fell_at)
        if blow != self.blow[0]:            # 这一刀是不是锁着谁挥的，挥完第一眼就定下来：过一会儿星在别处亮了，不能回头说成是锁着挥的
            self.blow = blow, self.mark[1] >= blow - .3
            self.heads.struck = self.prey.head if self.prey is not None and not self.prey.held else None
            if self.prey is not None:
                self.prey.opened = min(self.prey.opened, blow)
            if self.arms and blow != self.fingers.idle and self.blow[1] and ((metres := self._metres() or 0.) >= FAR_M or self.prey is not None and self.prey.shoot):         # 走到跟前挥空的不说明什么
                self.arms.swung(self.brain.active, metres, blow)
                if self.prey is not None:
                    self.prey.shot |= self.prey.shoot
        bare = self.prey is not None and self.prey.held and self.prey.row is None
        if t - self.thought > HOLE:         # 没在看的那一阵，星不算灭着
            self.out = None
            self.tally.unsure(blow)
        if self.prey is not None and self.prey.held and self.prey.head is not None and self.prey.row is None and not self.prey.over:
            self.eyed = self.prey.since, self.prey.x, self.prey.seen
        settled = self._lead(foes, t)
        self.star, bare = self._mark(foes, t)
        # 锁着它挥了一刀，锁没了，又不是我们自己解的：多半倒了，锁定正换到下一只身上，镜头跟着转过去，转了多少不知道
        ours = self._pressed() < self.mark[1] - .15
        self.jumping = 0 < t - self.mark[1] <= 1.2 and blow > max(self.mark[1] - 1., self.held - .1) and ours
        if self.jumping:
            self.heads.jumped_at, self.heads.out_at, self.heads.fallen = t, self.out, self.prey.head if self.prey and self.prey.held else None
        elif self.dark and not self.hop and self.mark[1] == t:         # 星又回到它身上：没倒，刚才是被刀光盖住了
            self.heads.fallen = None
        self.heads.bars = (*(bar for bar in self.heads.bars if t - bar[3] < 1.), *((*foe.box[:2], foe.box[2] - foe.box[0], t, foe.kind) for foe in foes or ()))
        self.foes = foes and [replace(foe, locked=False) if self.star and foe.star == self.star else foe for foe in foes]       # 星在旁边那只身上，只是正好落在这条血条底下：这条没锁着
        self.tally.helped, self.tally.dry = bool(HASTE and self.scouted and self.pet), self.drops.dry
        self.tally.take(self.foes, t, t - self.reader.flash_at < .2, blow, self.led or t - self._pressed() <= LIT + .1, wary,
                        not self.jumping if self.blow[1] and (ours or self.mark[1] == t) else None,
                        math.inf if "command_kibo" in self.fingers.last or self.pet and self.struck_at is not None else max((self.fingers.last[name] for name in HURTS if name in self.fingers.last), default=-math.inf), self.held, self.star and not (bare or self.hop) and self.star, self.dark,
                        self.eyed[:2] if t - self.eyed[2] < WAKES else None, self.purse.count if STEADY_ELITE and LOOT and self.scouted and self.purse.sees(t) else None)
        if self.tally.alike:
            self._note(alike=self.tally.alike)
            self.tally.alike = []
        self.smash = max(self.smash, self.tally.bite, *(100. - row.first for row in self.tally.rows if row.came == t and row.first >= 40. and t - blow < 2.))          # 刚冒出来就少一截的，是刚才那一刀打掉的；只剩一点的说不准挨过几刀，不算
        for _, left, *_ in self.tally.gone[-(self.tally.kills - self.counted):] if self.tally.kills > self.counted else ():
            self.smash = max(self.smash, left)          # 不见以前还剩这么多血，是一下打没的：连段最后一下常常最重，不能漏了
        new, aimed = False, any(foe.locked for foe in foes or ())
        holds = []
        why = lambda said, on: bool(on and (said in holds or holds.append(said) or True))         # 不许挥的缘故，记下来好查：混着十几只的地方，光看「还没看清」不知道卡在哪一样
        for row in self.tally.rows:         # 血条出了画面，星却一直停在它身上、没灭过半秒：没断开
            row.shown = t if row.lone == t and t - row.shown <= .5 else row.shown
        for foe, one in said:
            if not (row := self.tally.bar(foe)):
                continue
            if self.dark and foe.locked:
                row.trust, row.doubt = None, False
            same, caught = self._same_bar(row, foe), row.again >= min(GLANCES[0], row.clean)
            if t - row.shown > .55:
                row.trust, row.doubt, same = None, False, False
            if not same and row.kept < t and t - row.shown > (.25 if row.edge and row.shown < self.thought or self.heads.free and foe.locked and self.unlit > BLOTTED else .55):          # 断开过：可能是另一只正好在它原来的地方冒出来，看过几眼的不能算在它头上。画面边上的进进出出，断开一小会儿就算，上一眼还看得到的不算（电脑慢，两眼本来就隔这么久）；星也跟着灭过的，多半是锁定换了一只，一样算
                row.doubt = row.trust is not None and (row.doubt or caught)
                row.again, row.clean = 0, row.clean or int(row.shown > -math.inf)
            elif same and row.doubt:            # 又看得出就是它：前面那几眼看的都是它，不用重来
                row.again, row.doubt = row.clean, False
            if any(o is not row and o.seen < t <= o.seen + .5 and not o.clean and not self._vetted(o.head) and math.dist((o.x, o.y), (row.x, row.y)) < 160 for o in self.tally.rows):
                row.again, row.doubt, row.trust, row.clean = 0, False, None, max(1, row.clean)         # 旁边刚有一条没看清过的，这一眼只剩一条：分不清留下的是哪一只
            row.shown = t
            row.cut = one is None
            if foe.locked and not row.doubt and foe.hp.value is not None:
                row.trust = _middle(foe), foe.box[1], foe.hp.value
            new |= why("血条头上那行看不到", row.cut and not row.skip and row.near and self._blind(row))          # 血条看得到，头上那一行却在画面外面：等于还没看过。旁边的也算，刀会带到它
            new |= why("五米内血条不满两秒", not row.skip and t - row.born < SETTLE and (row.hp >= HURT_HP or not self.scouted) and where(foe)[1] >= BADGE / (5. + BOOM_M) and not (self.scouted and not self._late(row.born) and (self._vetted(row.head) and self._ripe(row.head, t) or HASTE and row.clean >= GLANCES[2])))         # 五米以内、露面不满两秒的不挥，和 NEWLY 管名牌一样：十八眼一秒就看完了，头上那行字可能还没出来
            if one is False and not self._legible(foe):         # 九米以外，头上本来就不写 SPECIAL：看了不算，走进来从零数起。正锁着一只看清了的、就在跟前的，它不挡刀；没有的，照旧看够这么多眼
                row.dim += 1
                new |= why("远处那条没看够", not row.skip and row.dim < GLANCES[0] and not self._steady(foe))
            elif one is False:
                row.clean, row.again = row.clean + 1, row.again + 1
                row.doubt &= row.again < min(GLANCES[0], row.clean)
                new |= why("血条没看够几眼", not row.skip and not (self.scouted and where(foe)[1] < BADGE / (SWEEP_M + BOOM_M) and self._steady(foe)) and (row.clean < self._enough_looks(row) or (foe.locked or not aimed and where(foe)[1] > BADGE / 9) and row.again < min(GLANCES[0], row.clean)))
        firm = self._firm()
        gone = any(not row.skip and row.seen < t and t - row.shown <= LOST and row.near and row.clean < self._enough_looks(row) and (not self.scouted or self._lingers(row, firm)) for row in self.tally.rows)         # 还没看够几眼，血条就出了画面、让什么挡住了：它多半还在跟前，不挥
        self.fresh = new or gone
        flash, x, y = self.heads.flagged
        for row in self.tally.rows if t - flash < .6 else ():       # 刚才这里的血条上面写着 SPECIAL，这一眼又没有了：不打它
            row.rare |= row.seen == t and math.dist((row.x, row.y), (x, y)) < 160
        if settled and not (SWIFT_AIM and HASTE and self.scouted and not self._mixed(t)):                         # 对完血条才抹掉名字：正好这一眼顶上血条的，还认得出是谁。旁边全是要打的，已经甩出画面的不抹：没法再认，和旁边的认混了也还是要打的
            mixed = self._mixed(t)
            if some := [head for head in self.heads.fresh(t) if mixed or head.seen >= self.heads.at]:
                self.heads.again(t, *some)
        odd = False
        for foe in foes or ():              # 血条上不写名字，镜头转来转去可能认串；圆标认得出、又和单子上的都对不上，那就是别的种类。对上过的、旁边没有别的种类的，看错一眼不算，只是这一眼先不出手
            row, said = self.elements and self.tally.bar(foe), frozenset(foe.elements.value or ())
            if row and said and foe.elements.sure >= TRUST and not any(said < one for one in self.elements):       # 两个圆标的只认出一个，不算数
                row.odd = min(0, row.odd) - 1 if said in self.elements else max(-1, row.odd) + 1
                row.known |= self.heads.foreign(row.head)
                row.skip = row.odd > (0 if wary else 1) or row.skip and not (self.telling and row.odd < -1 and not row.known)
                odd |= row.odd >= 0 and not row.skip
            if self.badges is not None and said and foe.elements.sure >= TRUST and (one := self.tally.bar(foe)):         # 只认出一个的说不准
                one.whole |= any(said >= own for own in self.badges)
                one.part += any(said < own for own in self.badges) and where(foe)[1] >= PART_PX
                one.foreign = -math.inf if any(said & own for own in self.badges) else one.foreign + 1
                one.kin = max(-2, min(2, one.kin + (1 if any(said >= own for own in self.badges) else 0 if any(said & own for own in self.badges) else -1)))
        for row in self.tally.rows:         # 巡逻的精英怪会自己冲上来咬人，不打它。没有单子的，一开始眼前就有精英，才算「眼前这一群」里的
            anyone = self.heads.free
            other = anyone and self.badges is not None and row.big > 1 and row.kind == "精英" and (row.kin < -1 or row.kin < 1 and self.heads.extra(row.head))
            guest = COUNT_KIN and self.exact and self.badges is not None and not row.whole and (row.kin < -1 or row.part >= PARTS)          # 圆标离得很近也一直对不上：旁边别种的，打倒了不算这一群的只数（20261229_171455 第 11 处：打倒一只蛙、一朵花就当够数了，蝴蝶还在）
            row.extra = other or guest or self.heads.extra(row.head) and (row.kind == "精英" or row.head.named not in self.heads.names.big) or self._left_aside(row, t)
            if ASIDE and row.extra and row.seen == t:
                way = self.heads.pan + _side(row.x)
                self.asides = [*(one for one in self.asides if t - one[0] < SHADY and _apart(one[1], way) >= 12), (t, way)]
            if other and not (self.sore or self.brawl) and not row.skip:
                row.alien = row.skip = True
            elif row.alien and not other and row.hp > FAINT:           # 看错了几眼。只剩一丝血的一律报成小怪，说不准是不是精英：照原来的，不能因为这个就去打它
                row.alien = row.skip = False
            self.grand |= anyone and not self.roused and row.big > 1 and row.meek < 6 and row.born <= self.met + SETTLE          # 当小怪看了好多眼的，是小怪倒了、冲上来的精英正好顶替了它那条血条：不能算一开始就在
            row.skip |= row.big > 1 and not (self.grand and (anyone or row.head and row.head.ours or self.sole and row.odd < -1 and not row.known))
            prey, own = self.prey, row.head
            if own is None and prey is not None and not prey.held and prey.head is not None and t - prey.head.seen < .5 and math.dist((prey.head.x, prey.head.y), (row.x, row.y)) < 80:
                own = prey.head             # 照名牌打着的那只，星正好这一眼才认出来：当成镜头在转，名牌对不上号，可就是它
            sure = (own is not None and (own.named or self.heads.names is None) and self.heads.mine(own) and not self.heads.extra(own) and 0. <= t - blow < WAKES and not self.hop
                    and not (prey is not None and prey.held and (prey.over or self.unlit > BLOTTED and self.dark > 0.)))         # 真看到星灭了一阵的才说不准；电脑慢、两眼隔得久的不算
            if row.came == t and row.first < SLIVER and t - self.company_at < (3. if sure else SHADY):            # 一露面就只剩一丝血，刚才旁边又有过不该打的：多半是它，血条断了一阵又认出来。名牌早认准是单子上的、刚挨了我们一刀的（sure）除外：锁着打、照名牌打的都一样，是谁早就知道，精英这三秒里还在旁边的才不敢打
                row.skip, row.alien = True, False
            if row.rare:                        # 单子外的精英也一样：不许因为它咬人就还手
                row.skip, row.alien = True, False
            self.alive_at = t if row.seen == t and row.hp >= 30 and not (row.skip or row.extra) else self.alive_at
            if row.skip and row.seen == t:
                self.company_at = self.other_at = t
                self.wary_at = self.wary_at if row.alien else t
        if self.reader.hurt and t - self.company_at < 3:         # 它贴着脸的时候血条认不出来，人却一直在掉血：还当它在
            self.company_at, self.wary_at = t, t if t - self.wary_at < 3 else self.wary_at
        blood = reading.hp[reading.active - 1] if reading.active and len(reading.hp) >= reading.active else None
        self.whole, self.blood = max(self.whole, blood or 0.), self.blood if blood is None else blood
        if blood is not None and blood < self.whole - SORE:
            self._turn_on()
        if self.heads.free and self.heads.names and self.battling:           # 打起来了：小地图图标不显示，再等两秒也等不来什么
            calm = HASTE and self.scouted              # 来的路上小地图一路看清了没有特殊奇波：离得还远的名牌，不为它停手（12-29 实机第 11 场，坡上又露出一块，眼前这只等了三秒多）
            close = lambda head: head.size >= (NEAR_SIZE if calm else NEWLY)
            new |= why("名牌没看够几眼", any(head.clean < GLANCES[1] and (close(head) or not calm) for head in self.heads.fresh(t)))          # 那一行在画面外面、一直看不到的也不挥：等它挪进来，等太久就按「一直没法动手」走人
            new |= why("刀口边名牌不满两秒", any(close(head) and not self._ripe(head, t) for head in self.heads.fresh(t)))          # 就在刀口边上刚冒出来的，满两秒：头上那行字也可能晚一会儿才有。远处的不等
            new |= why("名牌露一下就让挡住", any(FRESH < t - head.seen and (close(head) or not calm) and not self._ripe(head, t) and _apart(head.way, self.heads.pan) <= VIEW and not any(row.head is head for row in self.tally.rows) for head in self.heads.all))          # 只露了一两眼就让前面那只的血条盖住的：还在那里，也数满两秒。自己顶上血条的不算
            new |= why("血条没了还有字", t - self.heads.hazy_at < .25)         # 血条不见了一阵，那里还有字：说不定倒了，原地刚冒出来一只
            self.passed.update({id(head): head.born for head in self.heads.fresh(t) if self._ripe(head, t)})          # 名牌要认出过名字，由 _unsure 管。不满两秒的不记：血条没了一秒就算打完，剩下的那点时间照样要等
            self.known.update({id(head): head for head in self.heads.fresh(t)})
            self.bare_mark = max(self.bare_mark, self._bare(t))
        else:
            new = self._one_more(t)
        if CROWD and self.scouted and self.battling and ready:
            self.crowd_at = t if sum(not row.skip and t - row.seen <= 1. for row in self.tally.rows) >= CROWD else self.crowd_at
            if t - self.crowd_at <= 2. and self.calm >= CALM and t - self.heads.at < 1. and t - self.began >= SETTLE:
                holds.clear()
                gone, free, new = False, True, why("刀口边名牌没看清", any(head.size >= NEWLY and (head.clean < GLANCES[1] or not self._ripe(head, t)) for head in self.heads.fresh(t)))
        unclear = t - self.astray <= LOST       # 边上亮着一颗说不清的星，也可能真锁着谁：刀会跟着锁走，不挥
        unranked = self.roused and self.level and len(self.levels) < 2 and t - self.met < RANKS          # 守着大蛋巢的有八十多级：认清几级再挥头一刀，不能先惹上
        for said, on in (("血条没看够就不见了", gone), ("还没看清周围", not free), ("圆标对不上", odd), ("边上有颗星", unclear), ("认等级", unranked)):
            why(said, on)
        free = not (new or gone) and free and not odd and not unclear and not unranked
        if holds != self.holds:
            self.holds = holds
            self._note(hold=holds)
        self._loot(t)
        if self.tally.kills != self.counted:
            self.nameless = max(0, self.nameless - max(0, self.tally.kills - self.counted))         # 没见过名牌就放过的，多半就是它降下来了：别算成两只
            self._note(fell=self.tally.kills, coins=self.purse.count)          # coins：这时候左边的掉落一共数出几行，实机拿来对
            if self.spot is not None and self.tally.kills > self.counted and (here := self.spot()) is not None:
                self.felled_at.append(self._fell_where(here, t))
            self.fell_at, self.toil, self.tally.shed, self.tally.bite = t, 0., 0., 0.
            self.calm = min(self.calm, CALM - FELL)          # 刚倒下一只：原地可能正冒出来一只，再看几眼
        self.ready, self.free = ready, free
        self.outsider_at = t if any(map(self.heads.extra, self.heads.fresh(t))) else self.outsider_at
        self.most = max(self.most, self.tally.kills + (self.sight() or 0))
        self._count(t)
        self.dim = max(self.dim, sum(row.seen == t and row.peered >= PEER and _murky(row) for row in self.tally.rows)
                       + sum(head.seen >= self.heads.at and self.heads.mine(head) is None and (head.out or head.reads >= 5) for head in self.heads.fresh(t)))
        self.met = min(self.met, t) if self.most else self.met
        if self.peace or self.tally.hurt_at == t or self.tally.kills > self.counted or self.gain_at == math.inf and (self.prey or foes or self.heads.here(t)):
            self.gain_at = t
        if self.tally.kills > self.counted and ((guest := self._next_door()) is not None or self._afar(0., 0.) > self.roam):
            self.foreign += self.tally.kills - self.counted
            self.guests += [guest] * (self.tally.kills - self.counted) if guest is not None else []
        self.foreign = min(self.foreign, self.tally.kills)
        self.guests = self.guests[:self.foreign]
        if self.arms:
            self._judge(foes, t, bare)
        if self.tally.hurt_at == t or self.tally.kills != self.counted:
            self.vex_at, self.vexes = None, 0
            self.puzzled = self.puzzled if self.tally.kills == self.counted else 0.         # 打倒了一只，认字花的时间从头算
            self.swung, self.counted, self.tugs, self.sought, self.swaps, self.pursued, self.skirts = 0., self.tally.kills, 0, 0, 0, False, 0
        self.lapse, self.thought, self.kibo_lit = min(.5, t - self.thought), t, reading.kibo is True
        self.gain_at += 0. if ready else self.lapse             # 等着看有没有特殊奇波的时候，本来就不能动手
        poised = self.prey is not None and self.prey.near       # 没招惹过的不算在打，到了跟前要自己先动手
        self.brain.mash = self._sturdy()
        intent = self.brain.decide(replace(reading, special=False, in_battle=poised or self.tally.faint(t) or reading.in_battle))
        self.downs.update(self.brain.down())
        self._note(hp=reading.hp, active=reading.active, battle=reading.in_battle, ready="".join(
            word for word, on in (("鸣", reading.skill), ("决", reading.ultimate), ("奇", reading.kibo), ("合", reading.coop)) if on),
            foes=None if foes is None else [(foe.kind, foe.hp.value, round(where(foe)[0]), round(where(foe)[1], 1), foe.locked, _badge(foe),
                                             "不打" if self.tally.skipped(foe) else "打") for foe in foes],
            star=self.reader.hud.star, tags=[(round(head.x), round(head.y), head.ours, round(t - head.born, 1), head.size) for head in self.heads.fresh(t)])
        if self.post is not None and t >= self.post_at:         # 只记不用：对过方向以后，才好照刷新点直接转过去
            self.post_at = t + .5
            self._note(post=self.post(), pan=round(self.heads.pan))
        if self._over(reading, foes, intent, t):
            return
        self.within = True
        if self.arms and not self.pet and self.struck_at is None and not self.who:            # 趁还隔着十几米，先换成够得着远处的
            self._call(self.arms.best(self._able()), "她够得着远处的", t)
        if self.arms and self.who and self.struck_at is not None and self._lent(t) and not (self.prey is not None and (self.prey.high or self.prey.shoot)) and t - self.called[1] > 2.:
            self._call(self.who, "天上的打完了，换回她", t)
        if self.who and self.struck_at is None and not self._lent(t) and self._put_up(reading.active, t):
            self.fingers.drop("dodge", "swap", f"swap{self.who}")
            self._go("forward" if self._drifts(t) else None)
        elif not self._legs(foes, t, ready):
            self.within = False
            self.fingers.drop("dodge", "target", "swap", "jump", *("attack", "command_kibo") * (t - self.sic_at < .2))        # 够不着、倒下了、正在找：排着队的那一刀不能再出去，原地可能刚冒出来一只特殊的
        elif free and not self.peace:
            if self._awaits():
                self._pass_over("doubt", "旁边有说不准的奇波，没敢换人")
            self._say("正在打")
            if self.struck_at is None and intent.action not in ("wait", "target", "swap"):
                self.struck_at = t
            self.swung += self.lapse if self.struck_at else 0.
            self.toil += self.lapse if self.struck_at else 0.
            if self.toil >= SLOG:
                self._sluggish()
            self.held_up, self.peels = 0., 0
            self.fingers.take(self._click(intent, t), t)
            if self._trace:
                self._trace.mode = "combat"
            self._because("")
        elif not self.peace:                # 够得着，却还不许出手
            self.fingers.hush()             # 连点会提前约好下一刀：这一眼不许了，约好的也不算数
            self.held_up += self.lapse
            if self._trace:
                self._trace.mode = "unclear"
            if unclear:
                self._lock(t, "边上有颗星，说不清锁没锁着谁，按一下就清楚了")
            self._because("还没看清两秒有没有特殊奇波，或者刚冒出来一只")
            if self.held_up > HELD_UP:
                self._finish("busy")
            elif (self.battling and self.held_up > PEEL_S and t > self.peel + PEEL_S and self.peels < PEELS and ready and self._veiled(t)
                  and (self.clear is None or self.clear(180., 3.))):            # 背后有坎、有水、不许去的、离这一群太远的、说不准的，都不退
                self.peel, self.peels = t + SIDLE, self.peels + 1

    def _pocket(self, rows, t):
        """左边的掉落。头一眼就挂着的是上一场的（半路画面断过、重新拿起手的），不算这一场打倒的。"""
        if rows is not None and not self.hung_up:
            self.hung_up, self.purse.rows = True, sorted([y, t, 2] for y in rows)
        else:
            self.purse.take(rows, t)

    def _loot(self, t):
        """照左边的掉落补数：一刀倒两只的，血条常常只数得到一只。掉落晚到、血条也晚说，等 OWED_S 秒还对不上才补；补过以后血条那边又数出来的，是同一只，减掉。
        单子外的倒了也出这一行：眼前刚有过单子外的、不该打的，那几行都不算，只留着血条数的。"""
        rows = self.purse.count
        self.extra_at = t if any(row.extra for row in self.tally.rows) else self.extra_at
        others = t - max(self.outsider_at, self.company_at, self.extra_at) < (10. if t - self.fell_at > 2. else 12.)            # 刚倒下的，掉落要晚半秒多才数得到
        if rows:
            self.drops.flows()
        elif self.drops.dry:                        # 今天拿满了：左边一行都没有，不说明没倒
            self.short = None
            return
        base = self.coins
        if rows and others:                         # 从这以后再数
            self.coins, self.short = rows, None
            self.owed, self.even = 0, self.tally.kills
            self.sums.clear()
            return
        won = self.tally.kills - self.even - self.owed         # 血条自己数的
        if self.owed and won + self.owed > rows - base:       # 补过的那只，血条那边也数出来了
            back = min(self.owed, won + self.owed - (rows - base))
            self.tally.kills, self.owed = self.tally.kills - back, self.owed - back
        if rows - base <= won + self.owed or self.tally.faint(t):
            self.short = None
        elif self.short is None:
            self.short = t
        elif t - self.short >= OWED_S:
            more, self.short = rows - base - won - self.owed, None
            self.owed, self.tally.kills, self.cut = self.owed + more, self.tally.kills + more, max(0, self.cut - more)
            self._note(loot=more)
        self._loot_down(t, rows - base, others)

    def _loot_down(self, t, rows, others):
        """数够了、正要走，掉落却一直少几行：精英的长血条读数乱跳，一只能数成好几只（20261230_071853 第 87 场数了七只、掉落一行，跟前还站着两只）。照掉落改回没够，转圈时每一面按一下锁定。
        掉落也会漏认，所以只换来多找一圈，见 _conclude。每一眼都少才算：刚倒下的，掉落晚半秒多才冒出来。"""
        self.sums.append((t, self.tally.kills))
        long = [kills for at, kills in self.sums if t - at <= DOWN_S + .3]
        if not LOOT_DOWN or self.cut or others or self.peace or not self.exact or t - self.sums[0][0] < DOWN_S or not self.purse.sees(t):
            return
        over = min(long) - self.even - rows
        if over <= 0 or not self._enough() or self.tally.kills - self.foreign - over + max(self._waived(), self.lofty) >= self.count:
            return
        self.cut, self.owed, self.tally.kills = over, max(0, self.owed - over), self.tally.kills - over
        self.cut_from = self.fell_at            # 数一变，fell_at 就成了现在：最后一只真是这时候倒的
        del self.tally.gone[-over:]             # 留着的话，等下冒出一条掉过血的，又要减一遍
        self._note(loot=-over)

    def _sturdy(self):
        """锁着的这只再挨一刀肯定不倒：才连着点。游戏会记住提前按的那一下，它正好倒了，记着的那一刀就挥到锁定刚跳过去的那只身上，可能是一只没看过的特殊奇波。
        所以快倒的、还不知道一刀掉多少血的（没冒出血条的），照旧等看到挨了那一刀以后的画面再点，隔约 0.4 秒：游戏自己的普攻一段约 0.6 秒，这么点也接得上，不少打。"""
        foe = next((foe for foe in self.foes or () if foe.locked), None)
        row = foe and self.tally.bar(foe)
        if self.scouted and self.free and not any(map(self.heads.vague, self.heads.fresh(self.seen_t))) and (foe is not None or self.prey is not None and self.prey.held and self.prey.looked):           # 旁边的都看清过了：换到谁身上都打得，跟主人一样一路点
            return True
        return bool(row and self.smash > 0. and foe.hp.value is not None and min(foe.hp.value, row.hp) > max(FAINT, 2. * self.smash) + 5.)

    def _click(self, intent, t):
        """连点的节拍。每一下都要有上一下以后截的画面作证：锁还在它身上、眼前没有冒出来没看清的。不然点得比画面还快，等于闭着眼打。"""
        last = self.fingers.last.get("attack", -math.inf)
        if intent.action != "attack" or not self.brain.mash or t - last > CLICK:
            return intent
        return replace(intent, at=last + CLICK) if t > last + .02 else Intent("wait", "等上一下以后的画面")

    def _count(self, t):
        """同一张画面上一共看得到几只能打的，最后一回是在哪个方向。镜头一转，记着的同一只会变成两只，所以不能照记着的数；名牌换血条的那一眼两样都在，要连着两张都有才算。"""
        some = [head for head in self.heads.here(t) if head.seen >= self.heads.at and self.heads.mine(head) and not self._nobody_yet(head, t)]
        ways, low = [head.way for head in some], any(not head.waived and not (self.prey is not None and self.prey.high and self.prey.head is head) for head in some)
        ways += [self.heads.pan + where(foe)[0] for foe in self.foes or () if (foe.kind == "小怪" or foe.kind == "精英" and self.grand) and where(foe)[1] > OTHERS and not self.tally.skipped(foe) and not self.tally.extra(foe)]
        self.fit_at = t if low or len(ways) > len(some) else self.fit_at
        if self.heads.at > self.count_at:
            self.many = max(self.many, self.tally.kills + min(self.shown, len(ways)))
            close = sum(head.size >= STAYS_SIZE for head in some) + len(ways) - len(some)
            self.crowd = max(self.crowd, self.tally.kills + min(self.close, close))
            self.count_at, self.shown, self.close = self.heads.at, len(ways), close
        for head in some:
            self.skied = [one for one in self.skied if one is not head][-7:] + [head] * (head.y < SKIED + self.sunk)
        if ways:
            self.glimpse = t, min(ways, key=lambda way: abs(way - self.heads.pan))

    def _ripe(self, head, t):
        """这块名牌看够了没有，能不能对它动手。来的路上看清了没有特殊奇波、它又是早就在这里的：上面看清三眼没写 SPECIAL 就行；刚在眼前冒出来的，露面满两秒。
        刷新要十分钟，一只里两千只才有一只特殊的：正好在我们到的这几秒里冒出来一只特殊的，算下来二十万处才有一处，冒在眼前的还照旧等满。"""
        if t - head.born >= SETTLE:
            return True
        return self.scouted and head.clean >= GLANCES[1] and not head.rare and not self._popped(head, t) and not self._late(head.born)

    def _late(self, born):
        """后面几只还没出来的这一阵里才露面的：最可能就是刚冒出来的，来路看清了的不管它。转身才看到的也分不出来，一样算。"""
        return self.began + HERE_S < born < self.hatch_until + LATE_GAP_S

    def _raw(self, prey, t):
        """锁着的这只是不是那一阵里才露面、还不满两秒：别让自己的奇波隔空打它。看不到名牌的，照锁上它的时候算。"""
        born = prey.since if prey.head is None else prey.head.born
        return t - born < SETTLE and self._late(born)

    def _popped(self, head, t):
        """它是不是刚在眼前冒出来的：镜头没转、没在画面边上，一露面就已经在跟前。露面那一眼就定下来。"""
        if (key := (id(head), head.born)) not in self.pops:
            turned = self.heads.turns[-1][1] if self.heads.turns else self.began
            moved = self.heads.began is not None or head.born - max(turned, self.heads.led_at, self.heads.jumped_at, self._pressed(), self.began) < POPS_S
            looks, long = self.heads.watched(head) if moved and WATCHED else (0, 0.)
            self.pops[key] = (not moved or looks >= WATCHED > 0 and long >= WATCHED_S) and head.size >= (NEAR_SIZE if HASTE and self.scouted else NEWLY) and RIM[0] <= head.x <= 1920 - RIM[0] and head.y >= RIM[1] and not self._same_one(head, t)
        elif self.pops[key] and head.size < (NEAR_SIZE if HASTE and self.scouted else NEWLY) and t - head.born <= STEADY_S:          # 头一眼的大小常常偏大一档：接着一看其实还远，是走着走着进了看得到名牌的距离，不是在眼前冒出来的
            self.pops[key] = False
        return self.pops[key]

    def _same_one(self, head, t):
        """锁着的那只，名牌飞出画面上边、又落回来：星一直亮着没断过，就正好在这块名牌底下，那就还是它，不是新来的（12-29 实机第 3 场，为它又站着等了两秒多）。"""
        prey, star = self.prey, self.star
        return (HASTE and star is not None and prey is not None and prey.held and prey.looked and not self.hop and not self.dark and prey.since < head.born - .5
                and abs(head.x - star[0]) < 60. and head.y < star[1])

    def _one_more(self, t):
        """跟前又多出来一只，多半是刚重生的。特殊奇波的图标要比它晚一会儿才亮：先停手，它露面满两秒、一直看得清才动手。
        后来认出来只是站在旁边的单子外的（_bystander），为它重新数的就不算了，照剩下的里面最晚露面的那只数。"""
        self.known.update({id(head): head for head in self.heads.fresh(t)})
        for head in self.heads.fresh(t) if self.scouted else ():
            if not self._popped(head, t) and (self._ripe(head, t) or HASTE and (head.size < NEAR_SIZE or not EDGE_X <= head.x <= 1920 - EDGE_X)):          # 本来就在那儿、刚转进来的：小地图一路看着没有特殊的，离得还远就不为它停手。靠着画面边的只露一角，大小也量不准
                self.passed[id(head)] = head.born
        if (bare := self._bare(t)) > self.bare_mark:
            self.bare_at = self.bare_mark = bare
        born, was = max((head.born for key, head in self.known.items() if self.passed.get(key) != head.born and not self._bystander(head)), default=-math.inf), self.newest
        self.newest = born = max(born, self.bare_at)
        if born < was:
            self.lookout.settle(born)
        if born <= was or t - born >= SETTLE:
            return False
        self.lookout.again(born)
        self.fingers.halt()
        self._note(one_more=sum(row.seen == t for row in self.tally.rows))
        return True

    def _bystander(self, head):
        """只是站在旁边的单子外的：名字认准了，上面看清过几眼、没写着 SPECIAL，离得还远，刀碰不到。不为它让全场重新等两秒。它凑到跟前了就不算了，照它露面的时刻数满。"""
        return ASIDE and self.heads.extra(head) and self._vetted(head) and self.heads.mine(head) is True and not head.veiled and head.size < NEWLY

    def _elsewise(self, foe):
        """顶着血条的这只是别的种类，又还隔着六七米以上（FAR_KIN）。再近的顺手打掉：绕过去反而慢。"""
        row = self.tally.bar(foe)
        return not self.roused and self.exact and row is not None and row.foreign >= FAR_KIN and foe.kind == "小怪" and where(foe)[1] < FAR_PX

    def _harried(self, t):
        """正有谁在咬我们：自己刚掉过血、流程说挨打了（rile）、有凭据说还有一只在打（_on_us）。那就不分是不是单子上的，都打。"""
        return self.reader.hurt or t - max(getattr(self.reader, "bitten_at", -math.inf), self.riled_at) <= BITES or self.vex_at is not None

    def _strange(self, foe):
        """这条血条的圆标认准了，可单子上哪一种都没有这一样：别的种类。认了两样、有一样对得上的，说不准，不算。"""
        said = frozenset(foe.elements.value or ())
        return bool(said) and bool(self.badges) and foe.elements.sure >= TRUST and not any(said & own for own in self.badges)

    def _left_aside(self, row, t):
        """只数够了以后，转一圈又看到一条说不出是谁的血条：刚才那个方向就有一条单子外的，多半还是它。打倒了不算数，照样去打：只数是估的，会数多，猜错了也不能把单子上的漏下。没够数的时候不这么猜。"""
        return ASIDE and row.head is None and self.heads.free and self._enough() and any(t - at < SHADY and _apart(way, self.heads.pan + _side(row.x)) < 20 for at, way in self.asides)

    def _bare(self, t):
        """说不出是哪块名牌的里面，最晚露面的是什么时候：顶着血条的，锁着、只看得到一颗星的。"""
        return max(self.tally.newest(t), self.prey.born if self.prey and self.prey.head is None and not self.scouted else -math.inf)          # 来以前就看清了的，只看到星的不用等：没看过名牌本来就不许挥（_unseen）

    @staticmethod
    def _legible(foe):
        """这条血条够不够近，头上写没写 SPECIAL 看得出来：十米以内才有这一行，照九米算。"""
        return where(foe)[1] >= BADGE / (LEGIBLE + BOOM_M)

    def _steady(self, far):
        """正锁着的不是 far 这条，是一只看清了的，就在跟前（离人五米以内）：刀跟着锁走，九米外的那条碍不着。用得着远处的那一套时不算：打得到那么远。"""
        return not far.locked and self._firm()

    @staticmethod
    def _lingers(row, firm):
        """看不到了、又没看够几眼的这一条，要不要当它还在跟前、先不挥。掉过血的（头上没写过 SPECIAL，不是新来的）、只闪过一眼的（多半是红花、特效）不算；锁着的那只看清了的，刀口以外的也不算。"""
        if SWEEP_M == math.inf:
            return True
        return row.hp >= HURT_HP and row.clean + row.dim + row.blind > 1 and not (firm and 0. < row.size < BADGE / (SWEEP_M + BOOM_M))

    def _firm(self):
        """正锁着的这只看清了，就在跟前（离人五米以内）。"""
        if self.arms and self.arms.reach(self.brain.active):          # 她打得到那么远
            return False
        foe, prey = next((foe for foe in self.foes or () if foe.locked), None), self.prey
        if foe is not None:
            row = self.tally.bar(foe)
            return bool(row) and not row.skip and where(foe)[1] >= BADGE / (5. + BOOM_M) and row.clean >= self._enough_looks(row)
        return prey is not None and prey.held and prey.near and prey.looked and not prey.lost

    def _drifts(self, t):
        """等着看清、好换单子上那一位上场的时候，离它们还远，先往前走几步。远处有顶着血条的、旁边有来历不明的、已经在叫她上场的，照旧站着等。"""
        if not LOOK_ON or self.peace or self.drifted >= DRIFT_S or t - self.afar_at < LOOK_S or t - self.called[1] < 2. or not self._open(0., 4., t):
            return False
        some = [head for head in self.heads.here(t) if abs(_side(head.x)) < 15]
        if not some or any(head.size >= 1. for head in self.heads.here(t)) or any(where(foe)[1] > OTHERS for foe in self.foes or ()):
            return False
        self.drifted += self.lapse
        return True

    def _over(self, reading, foes, intent, t):
        """该结束了没有。"""
        mine = reading.hp[reading.active - 1] if reading.active and len(reading.hp) >= reading.active else None
        self.healthy = self.healthy + 1 if mine is not None else 0 if self.healthy < 3 else self.healthy
        self.bosses = self.bosses + 1 if any(foe.kind == "首领" for foe in foes or ()) else 0
        level, times = Counter(tuple(self.levels)).most_common(1)[0] if self.levels else (0, 0)
        if self.healthy < 3 and t - self.fresh_at > 4 and not self.peace:
            self._finish("health")
        elif self.bosses > 1:
            self._finish("boss")
        elif times > 1 and level >= self.heads.limit and (self.roused or not any(map(self.heads.mine, self.heads.fresh(t)))):         # 只有一两只强得多的，绕开它们，别的照打
            self._finish("strong", f"这一群大约 {level} 级，队伍大约 {self.level} 级，高太多了，不打了。")
        elif intent.action == "stop":
            self._finish("blind")
        elif intent.action == "retreat":
            many = len(self.brain.down()) >= min(self.policy.stop_downs, len(self.brain.team))
            self._finish("downs" if many else "retreat", f"{intent.reason}，先撤。")
        elif t > self.until:
            self._finish("timeout")
        elif (foes or self.prey) and self.swung > MISS:
            held = next((foe for foe in self.foes or () if foe.locked), None)          # 锁着的这只怎么都打不着：先不管它，接着打别的。以前整处都不打了
            if held is None or len(self.forsaken) >= PERCHES or not self._perch(held, t):
                self._finish("miss")
            elif self.tally.bar(held) in self.forsaken:
                self.swung = 0.
        elif t - self.gain_at >= FUTILE and (t - self.fingers.last.get("attack", -math.inf) > 2. or t - self.gain_at >= FUTILE + 10.) and self._futile(t):          # 刚挥过刀的不切断，等看出打没打着；最多多等十秒
            self._waive(self.prey and self.prey.head)
            self._conclude()
        return self.end is not None

    def _futile(self, t):
        """眼前剩下的是不是都太高、打不中。离地低的、顶着血条又够得着的还有一只，就不算。"""
        prey = self.prey
        # 刚锁上时镜头还在转，下一眼才量得出距离。有名牌的等 _hovers 判高，不能光看星就放弃。
        # _over 在 _stalk 前面，prey.head 还是上一眼的。名牌晚一眼到也要给它测距的机会。
        sky = (prey is not None and prey.y < self._sky()
               and (UPCLOSE == math.inf or prey.head is None and not self.heads.under((prey.x, prey.y), t)))
        vain = sky or prey is not None and (prey.high or prey.rounds > 0) or any(
            foe.locked and self._up(foe) >= self._cap() and _spot_at(BADGE / where(foe)[1], foe.box[1], self.lean)[1] <= UPCLOSE for foe in self.foes or ())
        return vain and not any(head is not (prey and prey.head) and self.heads.mine(head) and not self._lift(head) for head in self.heads.here(t)) and not any(
            foe.kind != "首领" and where(foe)[1] > OTHERS and not self.tally.skipped(foe) and self._up(foe) < self._cap() for foe in self.foes or ())

    def _veiled(self, t):
        """眼前有没有还没看够几眼、写 SPECIAL 的那一行又让画面的边、图标挡着的名牌。"""
        return any(head.veiled and head.clean < GLANCES[1] for head in self.heads.fresh(t))

    def _stand(self, t, side=0., apart=False):
        """到了跟前。正往后退着看名牌的接着退，那一行看够了就停。还没贴着它的（apart），挥着刀也按着往前，脚下不停：它在镜头的 side 那边。别的站住。"""
        back = t < self.peel and self.ready and self._veiled(t)
        on = (PUSH if self.free else LOOK_ON) and apart and not self.peace and not back and not self._askew(side, 0., t) and self._open(side, 2., t)          # 还不许挥的时候也往前走，等看清了正好在跟前
        self._go("back" if back else "forward" if on else None)

    def _askew(self, side, metres, t):
        """离它不远、它又偏到一边去了：要不要停一下脚，等镜头转过来。说停就停够 SWING_ROUND 秒，不然走一步停一步，镜头还是跟不上。"""
        if PUSH and metres < CLOSE_BY and abs(side) > ASKEW:
            self.askew = t + SWING_ROUND
        return t < self.askew

    def _open(self, side, metres, t):
        """往那边走几步行不行：放哨说没有特殊奇波，旁边没有来历不明的、没有单子外的精英追着，前面没有坎、没有水。说不准前面怎么样的，照平常走。"""
        return self.ready and not self._mixed(t) and not self.chased() and not self._veiled(t) and (self.clear is None or self.clear(side, metres) is not False)

    def _finish(self, why, text=""):
        if self.end is None:
            if why in ("stuck", "miss", "busy", "mixed", "hidden", "timeout") and self.full():          # 该有的早打够了，是旁边多出来的那只没打成：不能把整处说成没打成
                why, text = "won", "这一群该有的都打倒了，旁边还有没打成的，没有管它。"
            self.cease()
            lags, folder = self.fingers.lags, self.diary and self.diary.folder
            fought = round(self.port.now() - self.struck_at, 1) if self.struck_at else 0.
            self.end = End(why, text or SAID[why], fought, self.tally.kills, tuple(sorted(self.downs)), self.fingers.count,
                           round(1000 * statistics.median(lags)) if lags else None, str(folder) if folder else "")
            if self._trace and self._trace.last_reason is None and self.tally.kills:
                self._trace.tail("confirm", self._trace.at)
            self._note(end=why, text=self.end.text, kills=self.end.kills, lag=self.end.lag_ms)

    def _lead(self, foes, t):
        """锁定会带着镜头转，一眼之间能转二十度：挨着的几块名牌这时候会认混，所以转停了名字都要从头再认一遍。返回是不是刚转停。锁着的自己跳一小步不算。"""
        star = self.reader.hud.star or next((foe.star for foe in foes or () if foe.locked), None)
        if star and self._stray(star, foes, t):         # 当没看到：照样转身、照样走。没弄清以前不挥刀，见 _think
            star, self.astray = None, t
        at = _side(star[0]) if star else next((where(foe)[0] for foe in foes or () if foe.locked), None)
        step = None if at is None or t - self.mark[1] > 1. else abs(at - self.mark[0])         # 被刀光盖住了一两眼的，和盖住以前比
        self.held = t if at is not None and t - self.mark[1] > .4 else self.held
        self.dark = 0. if self.out is None else t - max(self.mark[1], self.out - SLOW)
        struck = math.inf if "command_kibo" in self.fingers.last or self.pet and self.struck_at is not None else max((self.fingers.last[name] + LINGERS.get(name, 0.) for name in HURTS if name in self.fingers.last), default=-math.inf)          # 放出去的奇波会自己接着打，和数打倒几只时一样算
        self.unlit = self.unlit if at is None else t - self.mark[1] if struck > self.mark[1] - WAKES else 0.          # 没出过手，锁着的不会倒，锁定也就不会换人：只是电脑慢，两眼隔得久
        self.lit_at = self.mark[1] if at is None or self.dark else self.lit_at          # 灭以前最后一眼亮着是什么时候
        self.out = None if at is not None else t if self.out is None else self.out
        self.hop = star is not None and self.lit is not None and _leapt(star, self.lit[:2], t - self.lit[2], self.dark)
        self.lit = (*star, t) if star else self.lit
        self.trail.extend([(t, *star)] if star else ())
        self.mark = self.mark if at is None else (at, t)
        still = step is not None and (step < 1.5 or SWIFT_AIM and HASTE and self.scouted and self._steady_view(t))             # 锁着的不一定在正中，偏七八度是常事。小地图上量得出镜头没在转的，星还在动是它自己在飞
        if t - self._pressed() <= .35 and not self._freed() or at is not None and not still:
            self.led, self.heads.led_at = True, t
            self.swing = max(self.swing, step or 0.)
        elif self.led and (still or t - self._pressed() > LIT):
            settled, self.led, self.swing = self.swing > 5 or t - self._pressed() < 2, False, 0.
            return settled
        return False

    def _steady_view(self, t):
        """小地图上量出来的镜头方向，这小半秒里动没动过。量不出来的当在动。"""
        some = [way for at, way in self.views if t - at <= .3]
        return len(some) >= 2 and max(abs((a - some[-1] + 180.) % 360. - 180.) for a in some) <= STILL_DEG

    def _stray(self, star, foes, t):
        """这一场没按过锁定、也没见过真锁着谁，画面边上却亮着一颗星，底下没有血条、名牌：多半是一点白花、一盏灯。
        见过一回真的就都算真的：快手会半路新建（战斗界面一闪、暂停过），锁可能是那以前就有的。离中间二十度以内的也算真的：锁着谁，镜头会把它转到中间来。"""
        return (max(self._pressed(), self.mark[1]) == -math.inf and abs(_side(star[0])) > 20
                and not any(foe.locked for foe in foes or ()) and not self.heads.under(star, t))

    def _whose(self, x, y, t, kind, back):
        """新冒出来的血条，原来是哪一块名牌、是不是不该打的。血条上不写名字，来历不明的不打：
        名字没认清过的，这附近照资料只有要打的那几种才算；没见过名牌的，刚才走出画面的回来了、刚才就在这里（back），也算。
        认出过别的种类、这会儿又说不准它在哪，就都不算。
        路过的精英怪可能正好冲到一块名牌前面，不能当成就是它；要打的本来就是精英的，刚对着它挥过刀、这几秒又没见过别的精英，才算。"""
        wide = 420 if self.jumping or t - self.heads.led_at < .5 else 160           # 镜头正转着，一眼就挪出去几百点：旁边有可疑的，就分不清是谁的
        if kind == "精英" and not (self.grand and self.prey and t - self.company_at > 3 and self.fingers.last.get("attack", -math.inf) > max(t - WAKES, self.prey.since)):
            return None, self.heads.free and (self.heads.dubious(x, y, t, wide) or self.heads.lurking(t))
        head, prey = self.heads.gone(x, y, t, back != "没倒"), self.prey         # 旁边那块名牌好端端立着，不是刚才那只的
        if self.heads.free:                 # 不挑种类，可名字里认出过「异」「闪」「彩」的那只，换成血条也还是说不准
            return head, not self.heads.mine(head) or head is None and self.heads.lurking(t) or self.heads.dubious(x, y, t, wide)
        lit = head is None and self.star is None and self.lit is not None and self.lit[2] == t and abs(x - self.lit[0]) < 60            # 星就在这条血条底下
        still = lit and not self.dark and not self.hop and prey is not None and prey.held and prey.row is None and t - prey.seen < .3
        if still and prey.head and prey.head.ours and self.heads.pure(t):           # 锁着的那只，星一直没灭，头上冒出来一条血条：是它的，镜头还在转也不怕。旁边有别的种类的不行：盯着的那块名牌可能早认串了
            self.heads.drop(prey.head, t)
            return prey.head, False
        if head and head.ours is not None:          # 锁定正换人，镜头一眼转十几度：靠两边冒出来的多半是刚转进画面的，隔了两眼没看到的名牌也早不在原地了。旁边有别的种类就不敢认
            return head, not head.ours or self.jumping and (abs(x - 960) > 540 or t - head.seen > .15) and self.heads.lurking(t)
        if head is None and t - self.heads.jumped_at < 1. and (head := self.heads.missing(x, y, t)):
            return head, False
        if self.aloof and (lit and self.hop or still and prey.hopped) and self.heads.pure(t):         # 锁定自己跳过去的那只，刚被那一刀惊动：别的种类住得远，惊动不到
            return None, False
        return head, self.heads.lurking(t) or not (self.alone or head is None and (back or self.tally.stray(t)))

    # ---- 走和找 ----

    def _legs(self, foes, t, ready):
        """远了走过去，偏了转过去，不见了就找。返回现在够不够得着。"""
        crowd = self._mixed(t)                      # 旁边有不该打的：没看到要打的那只身上锁着，就不出手
        star = self.star
        if self._snagged(t, foes):
            if self._trace:
                self._trace.mode = "blocked"
            self.near, self.step = False, None
            return False
        if star is not None or self.mark[1] == t or any(foe.locked for foe in foes or ()):          # 看得到锁着谁了：推不动是应该的。留着不清，打到一半会把正打着的这只解开
            self.nudge, self.yoked = None, 0
        elif self._yoked(t) and self.north is not None and self.tally.kills > self.reared and (not self._enough() or self._on_us(t)) and not self._mixed(t):          # 刚打倒一只、还没够数：它自己跳到的那只多半就在头顶上。锁着往后退几步，看清是谁接着打；退开了还看不到，下一回再解开
            self.reared, self.yoked, self.rear, self.turn_at = self.tally.kills, 0, (t, t + BACK_OFF_S), max(self.turn_at, t + BACK_OFF_S)
        elif self._yoked(t) and self._lock(t, "镜头推不动，多半锁着谁、星没认出来，解开"):
            self.freed_at, self.turn_at = t, max(self.turn_at, t + LOOSE_S)
            self._go(None)
            return False
        # 只剩一口气的认不出血条，接着打完，别转去看别的。看得到星的不走这里：星可能已经到了一只没看过名牌的身上；血条认不出来以后一直只看得到星、星又灭了小半秒的，是倒了
        spent = self.tally.spent(t, self.blow[0], self.smash)
        if (self.near and self.tally.faint(t) and not spent and not crowd and star is None and not self.jumping and not any(foe.locked for foe in foes or ())
                and (self.dark < DIZZY or not any(row.hp <= FAINT and (row.lone > row.born or row.hp < SLIVER and row.seen - row.held_at <= .4) for row in self.tally.rows))):         # 照灰槽认的也是只有锁着、看得到星才有
            return not (self.heads.free and self.heads.unread(t) or self.chased())         # 这会儿看不到锁着谁，刀由游戏自己挑：单子外的精英顶着血条在旁边，会落到它身上
        if ASIDE and self.heads.free and star and (ghost := self.tally.ghost) and self.confused < LOOSED and self._lock(t, "血条挤在一起，说不清锁的是谁，解开重来"):          # 以前站着认它的名字，六七秒才算了
            self.confused, self.freed_at, self.prey, self.near = self.confused + 1, t, None, False
            self.tally.rows = [row for row in self.tally.rows if row is not ghost]
            self._go(None)
            return False
        hopped = self._hopped(star or self.lit[:2], t) if star or self.hop else self.prey is not None and self.prey.dark >= DIZZY          # 星到了一条血条底下的，也要看是不是换了一只
        if star and not (hopped and self._vanished(t, True)):
            if self.roused and self.heads.under(star, t):       # 锁定自己跳到一只没招惹过的身上：解开，不去惹它
                self.prey, self.near = None, False
                self._lock(t, "没招惹过的，解开")
                self._go(None)
                return False
            return self._stalk(star, t, ready)
        if star or self.prey and (self.prey.held or not self.heads.here(t)) and self._vanished(t, hopped):
            return False
        if self.jumping:                    # 是倒了还是被刀光盖住，半秒就知道。锁定正换人，镜头也在自己转：这会儿挥出去打到谁说不准，不挥；正前方有已经看清的，先往那边走着
            self._go("forward" if self._onward(t) else None)
            return False
        doubt = self._doubt(foes)
        if doubt and doubt[0].locked:
            return self._peer(*doubt, t, ready)
        if wrong := next((foe for foe in foes or () if foe.locked and self.tally.skipped(foe)), None):     # 锁定自己跳到不该打的那只身上去了
            if self.spares >= SPARES and self.tally.bar(wrong).alien:         # 解开了好几回，锁定还是往它身上跳：甩不掉。单子上的还在眼前才还手，不然走人
                self._turn_on() if t - self.glimpse[0] < STRAY else self._conclude()
                return False
            self._unlock(t, wrong)
            self._go(None)
            return False
        if ready and t < self.sidle[0]:
            self.near = False
            self._go(self.sidle[1])
            return False
        for head in self.heads.here(t) if t - self.shun_at[0] < 10. else ():
            head.out |= head.born > self.shun_at[0] - 1. and _apart(head.way, self.shun_at[1]) < 12         # 刚放掉的那只，走近几步才露出名牌：还是它，不去
        high = self.lofty > 0 and (self._enough() or HOVER < math.inf and self.lofty > 2)            # 只数够了、又放过了飞得高的：转头又看到高处的，多半还是它，不再从头等一遍。隔着七八米以外，飞得高的也会落到 240 行以下，所以只留说得准离地低的、贴近的
        heads = [] if self.roused else [head for head in self.heads.here(t) if t >= head.wait and (self.heads.mine(head) or not self._baffled(head)) and not (high and (any(t - at < 20. and _apart(head.way, way) < 20. for at, way in self.lofts) if UPCLOSE < math.inf else self._lift(head)) and head.size < BIG and t - self.glanced[0] > 3.)]
        ours = [foe for foe in foes or () if foe.kind != "首领" and (not self.struck_at or where(foe)[1] > OTHERS or foe.locked) and not self.tally.skipped(foe)]        # 锁着的再远也算：锁着它转不动镜头，不管它就只能干站着
        if HASTE and self.mine and (gone := [foe for foe in ours if self._strayed(foe)]):          # 自己的奇波一打，旁边的跟着冒出血条，一只接一只越追越远（20261229_164859 第 2 场：追出去三十米，打了六只，单子上的只有两只）
            if any(foe.locked for foe in gone) and self.loosed < LOOSED and self._lock(t, "离这一群太远了，不追"):
                self.loosed, self.freed_at = self.loosed + 1, t
                self._go(None)
                return False
            ours = [foe for foe in ours if foe.locked or foe not in gone]
        if self._outsider(ours, heads, t):
            return False
        if self.forsaken:                   # 走不到、奇波也打不着的那几只：先不管，除非它自己上来
            ours = [foe for foe in ours if foe.locked or self.tally.bar(foe) not in self.forsaken]
        if (away := [foe for foe in ours if self._elsewise(foe)]) and not self._harried(t):          # 别的种类，离得远、没在咬人：不去管它，眼前要是有单子上的名牌，先去打那只（20261230_025029 第 53 场，62 秒里一大半在打两只雷系小怪）
            if any(foe.locked for foe in away) and self.loosed < LOOSED:
                if self._lock(t, "单子外的，又没在咬人，放掉它"):
                    self.loosed, self.freed_at = self.loosed + 1, t
                    self._note(foreign=[_badge(foe) for foe in away if foe.locked], loosed=self.loosed)
                self._go(None)
                return False
            ours = [foe for foe in ours if foe.locked or foe not in away]
        if ASIDE and not self.roused:
            far = next((foe for foe in ours if foe.locked and self._beyond(foe)), None)
            if far and self.loosed < LOOSED and self._listed_nearer(far, heads, ours) and self._lock(t, "单子外的，又离得远，解开，去找单子上的"):
                self.loosed, self.freed_at = self.loosed + 1, t
                self._note(spare=[round(_middle(far)), round(far.box[1])], extra="小怪")
                self._go(None)
                return False
            ours = [foe for foe in ours if foe.locked or not self._beyond(foe)]          # 没贴到身上的不去管它，追上来了再说
            if any(self.heads.mine(head) and head.named for head in heads) and all(self.tally.extra(foe) and not foe.locked for foe in ours):
                ours = []                       # 单子上的就在眼前：先去打它。单子外的挤到跟前、锁定挑中了它，才顺手打
        if not ours:
            if heads:
                one = min(heads, key=lambda head: self._later(head, t))
                return self._greet(self._handier(one, heads, t), t, ready)
            if self._done(foes, t) or foes == () and not self.tally.rows and .3 <= t - self.fell_at < 3. and self.reader.hud.star is None and t - self.heads.at < .5 and self._recall(t) is not None:          # 刚倒了一只、眼前空了，别的方向还看清过一只：不等，转过去
                return self._search(t, ready)
            if t - self.foe_at < LOST:              # 特效盖住一下，不算不见了
                self._go(self.leg and self.leg[0])  # 走着的接着走，到两秒照样松
                return self.near and not crowd and not spent and not self.tally.felled() and not self.chased()          # 要打的已经看不到了，再挥就是打旁边那只精英
            return self._peer(*doubt, t, ready) if doubt else self._search(t, ready)
        if self._passing() and all(foe.kind == "精英" for foe in ours):         # 别转过去、别当成找到了，不然每转一面都从头找一遍
            self._go(None)
            return False
        if self.search:                     # 刚转到的，多半在画面边上：马上接着转过去，不等
            self.turn_at = t
        self.foe_at, self.search = t, None
        one = max(ours, key=lambda foe: (foe.locked, not (ASIDE and self.tally.extra(foe)), self._up(foe) < self._cap(), where(foe)[1]))         # 单子上的先打，再先打够得着的，再挑近的
        aim, size = where(one)
        held = one.locked and not self._doubtful(one, t)
        vain = t - max(self.tried, self.tally.hurt_at)      # 站着打了多久没打着
        if held:
            self.last_far = t, min(15., max(1., BADGE / size - BOOM_M)), aim
            self.fars.append((t, self.last_far[1], self.heads.pan + aim))
        leading = self.led or t - self._pressed() <= LIT    # 锁定正带着镜头转，或者马上要转：自己别再转
        parked = PARKED and t - self.mark[1] < 1. and abs(aim) >= 10 and not self._freed()         # 锁着的停在偏十来度，只是这一眼没认出星
        if turned := not one.locked and not leading and abs(aim) > (20 if self.near and vain < 1.5 or parked else 8) and t >= self.turn_at:
            if crowd and self._stop():
                return False
            self._turn(.8 * aim)            # 自己转了的这一眼不按锁定：两样一起转，画面上谁是谁就对不上了
            self.turn_at = t + .3
        if held and self.near and self.struck_at and min(vain, self.swung) > SKIRT_S and self.free and self._skirt(t, "顶着血条的老打不着"):
            self.tried = t
            return False
        if self.near and self.struck_at and vain > 1. and abs(aim) > 3 and not one.locked and not turned and self.tugs < 2:       # 挨着人、却不在正前方：锁定它，人会自己转过去
            self.tugs += self._lock(t, "没打着，锁定它")
        if self.near and self.struck_at and vain > 3.:      # 还是走近些
            self.reach, self.near = NEAR, False
            if SHOVE and self.free and not (row.cut if (row := self.tally.bar(one)) else True) and abs(aim) < 25 and self._open(aim, 2., t):          # 真的走：不然圆标够大，下面马上又算到了
                self.shove = t + SHOVE
        if t < self.shove and not self._askew(aim, 0., t) and self._open(aim, 2., t):
            self._go("forward")
            return False
        mixed = crowd and not held
        shoots = one.locked and t >= self.shy and self._shoots(t, self._up(one) >= self._cap() and (self._metres() or math.inf) <= TRY_M)          # 够得着远处的，不用走到跟前
        if shoots:
            self.volley = self.volley[0] if t - self.volley[1] < .5 else t, t
            if t - max(self.volley[0], self.tally.hurt_at) > 3.:            # 打了三秒没打着：先走近些
                self.shy, shoots = t + SHY, False
        if shoots or size >= (NEAR if crowd else self.reach) * (.8 if self.near else 1) * (1.2 if mixed else 1):
            self.tried = self.tried if self.near else t
            self.near, self.step = True, None
            self._stand(t, aim, size < HUG_PX and not shoots)
            if held and one.star and _spot_at(BADGE / size, one.star[1], self.lean)[0] > self._cap() - .5 and self._strangers(t):          # 锁对了，可它飞得高：刀会落到旁边不该打的那只身上。等它降下来，一直不降就不打它了
                self.hung += self.lapse
                if self.hung >= 1.5 * HANG and (row := self.tally.bar(one)):
                    row.skip = True
                    self._waive(None)
                return False
            if (row := self.tally.bar(one)) and self._blind(row):         # 不挥。一直看不到的，不打它
                row.blind += self.lapse
                row.skip |= row.blind > HANG / 2
                return False
            if row:
                row.aimed = t
            if mixed and one.locked:        # 说不准锁的是哪一只：名字都认清了还说不准，当锁错了
                if not self._unsure(t):
                    self._unlock(t)
            elif mixed and not turned:      # 旁边有不该打的：锁住要打的那只才出手，没锁着打到谁说不准
                self._lock(t, "旁边有不该打的，先锁定要打的这只")
            return not mixed and not (crowd and self._unsure(t) or self.heads.free and self.heads.unread(t))
        self.near = False
        if held:
            self._sic_bar(one, t)
        if not ready:                       # 血量、小地图还没看清，先别过去
            self.step = None
            self._go(None)
            return False
        if self.step is None:
            self.toward = t
        if self.step is None or abs(size - self.step[1]) > .08 * self.step[1]:      # 近了，或者它自己在动
            self.step = t, size
        if self.nearer[1] > self.step[0] and t - self.rounding < 1.:         # 正绕着走，剩下的路在变短：不算走不动
            self.step = self.nearer[1], size
        late = t - self.step[0] > (SHOVED_S if self._dead_end(t) else STUCK)
        if t - self.hewn < HEW_S or late and self.brawl and not held and self.jams < JAMMED and self._blocked(foes, one):          # 有谁挤在跟前挡着：打它两秒多，把路让出来，再接着走
            if late and t - self.hewn >= HEW_S:
                self.hewn, self.jams, self.step = t, self.jams + 1, None
                self._note(jammed=self.jams)
            self._go(None)
            return True
        if late and (crowd or self._hemmed(t)):                  # 多半是不该打的那只挡在中间：横着绕几步，不能对着它挥
            self.step = None
            if self.spares >= SPARES and not crowd:
                self._turn_on()
                return False
            self._around(t, "left" if self.spares % 2 else "right")
        elif late and (held or size >= NEAR * CLOSE) and not self._at_the_ring():         # 顶住了，可已经挨得很近，或者锁着它：挥一刀人会往前扑半米（真记录）。当走到了，打打看
            self.reach = (.75 if mixed else .95) * size
        elif (late or t - self.toward > CHASE) and self._perch(one, t):
            return False
        elif late or t - self.toward > CHASE:
            self._finish("stuck", "" if late else "追了一阵没追上，停下了。")
        else:
            self._say("正在走过去")
            if not (self._advance(aim, BADGE / size - BOOM_M, t) if abs(aim) < 30 and not self._askew(aim, BADGE / size - BOOM_M, t) else self._go(None)):      # 先转过去再走，不然走着走着它就出了画面。没在走的不算走不动
                self.step = self.step if self._at_the_ring() else (t, size)          # 再往前就进首领的圈：没在走，可也走不过去，照走不动算
            elif held and RUSH_S < math.inf and abs(aim) < 30 and self._up(one) < self._cap():
                self._rush(aim, BADGE / size - BOOM_M, t)
        return False

    def _at_the_ring(self):
        """最近一回问路，说再往前就进洞里首领的圈。"""
        return self.road is not None and self.road[3] is not None and len(self.road[3]) > 4

    def _strayed(self, foe):
        """顶着血条的这只，站的地方离这一群、挨着的那几群的刷新点都太远，人离它也还远：不是单子上的，或者追上去不划算。"""
        side, size = where(foe)
        metres = BADGE / size - BOOM_M
        return metres > 5. and self._afar(side, metres) > self.roam

    @staticmethod
    def _blocked(foes, one):
        """朝 one 走不动，是不是有谁挤在跟前（三四米以内）。"""
        return any(foe is not one and foe.kind != "首领" and where(foe)[1] >= BADGE / (3.5 + BOOM_M) for foe in foes or ())

    def _beyond(self, foe):
        """单子外的、还没贴到身上的：不追。单子外的精英另有规矩（skip），到不了这里。"""
        return self.tally.extra(foe) and not self._left_aside(self.tally.bar(foe), self.seen_t) and where(foe)[1] < BY_HAND

    def _listed_nearer(self, far, heads, ours):
        """锁定跳到了远处单子外的 far 身上：眼前有没有单子上的，比它还近。没有的不解开：解开再锁要一秒多，模拟里还不如顺着锁定过去一两刀打掉（200 场对照，一律解开的每只多花 0.3 秒，还多漏 5 只单子上的）。"""
        metres = BADGE / where(far)[1] - BOOM_M
        return (any(self.heads.mine(head) and head.named and head.size >= 1. for head in heads) and metres > 3.5
                or any(foe is not far and not self.tally.extra(foe) and self._vetted(self.tally.bar(foe).head) and where(foe)[1] > where(far)[1] for foe in ours if self.tally.bar(foe)))

    def _up(self, foe):
        """顶着血条的这只离脚底几米：圆标多大，说得出离镜头多远。"""
        return _spot_at(BADGE / where(foe)[1], foe.box[1], self.lean)[0] - TYPICAL

    def _lift(self, head):
        """光看名牌在画面哪一行，它飞得高不高：0 离地低，1 说不准，2 多半够不着。个子高的站在地上，名牌本来就高；放大了一倍半以上的就在跟前，在画面上头也不说明它飞得高。"""
        return 0 if head.y >= LOWLY + self.sunk or head.name in self.heads.high else 1 if head.y >= FAIRLY + self.sunk or head.size >= BIG else 2

    def _later(self, head, t):
        """先打谁，排在前面的先打：说得准能打的；没量出飞得太高的；离地低的；离镜头正中近的，少转一点。名牌走到跟前才变大，隔得远的都差不多，光看它说不出谁更近。"""
        return not self.heads.mine(head), t - head.soared < HANG, not (abs(_side(head.x)) <= 15 and self._hailed(head, t)), self._lift(head), abs(head.x - 960)          # 多半已经锁上的那只排前面：锁着的偏不出正中十五度：走近了名牌自己会升高，不能因为这个半路换成别的，又去按一下锁定

    def _handier(self, one, heads, t):
        """照老办法挑中了 one，可眼前还有一块单子上的名牌比它大三成以上：那只近得多，先打它。认准了名字、没说过太高的才算；已经朝 one 按过锁定的、照着它走的，不半路换。
        20261230_025029 第 8、45 场（237 那处）：近的 1.35 到 1.6 倍，在画面右边，远的 0.9 倍靠正中；先打了远的，追出去十来米到石壁底下，回头再没找到近的。"""
        prey = self.prey
        if NEARBY == math.inf or not HASTE or self._hailed(one, t) or prey is not None and prey.head is one:
            return one
        near = [head for head in heads if head is not one and head.seen >= self.heads.at and head.named and self.heads.mine(head) and not self.heads.extra(head) and not (head.out or head.waived or head.rare)
                and t - head.soared >= HANG and head.size >= NEARBY * one.size and EDGE_X <= head.x <= 1920 - EDGE_X]
        return max(near, key=lambda head: head.size, default=one)

    def _still_reading(self, head, t):
        """眼前是不是还有一块比 head 大三成以上、刚露面、名字还没读出来的名牌。最多等它半秒。"""
        return HASTE and NEARBY < math.inf and t - self.fell_at > 1. and any(
            one is not head and one.seen >= self.heads.at and not one.named and self.heads.mine(one) is not False and t - one.born < .5 and one.size >= NEARBY * head.size and EDGE_X <= one.x <= 1920 - EDGE_X for one in self.heads.all)

    def _off_centre(self, head, t):
        """按锁定，游戏挑靠正中的：有一块比 head 小得多、却更靠正中的名牌，这就按多半锁到它。对正过 CENTRE_S 回还这样的，照按。"""
        return HASTE and self.centred.get(id(head), 0) < CENTRE_S and any(
            one is not head and one.seen >= self.heads.at and head.size >= NEARBY * one.size and abs(one.x - 960) < abs(head.x - 960) for one in self.heads.all)

    def _passing(self):
        """刚看到一两眼精英怪的血条，还说不准是不是真的精英（Tally 里 big）：多半是路过的，等它再露一眼。单子上本来就有精英的不等。"""
        return not self.grand and any(row.kind == "精英" and row.big < 2 and not row.skip for row in self.tally.rows)

    def _done(self, foes, t):
        """刷新点有几个就打倒了几只，眼前也真的空了：不用等满 LOST，马上转一圈看旁边。半秒里数的还可能改回来，血条、名牌看不清的不算空。"""
        return (self.exact and self.tally.kills - self.foreign >= self.count and foes == () and not self.tally.rows and self.prey is None and self.reader.hud.star is None and not self.heads.here(t)
                and t - self.heads.at < .5 and not self.chased() and t - self.fell_at >= .5)

    def _doubt(self, foes):
        """来历不明的血条里最该先看清的：(血条, 记着的那条)。这一带属性都不一样的地方（telling），圆标认清了就知道是不是要打的，先别解开、别转去看别的。"""
        some = [(foe, row) for foe in foes or () if (row := self.tally.bar(foe)) and _murky(row) and row.peered < PEER] if self.telling else ()
        return max(some, key=lambda pair: (pair[0].locked, where(pair[0])[1]), default=None)

    def _peer(self, foe, row, t, ready):
        """锁着它走近，看清圆标再说，一下都不打。走到跟前还是认不出，就不去管它了。"""
        aim, size = where(foe)
        row.peered, row.peered_at = row.peered + min(.5, t - row.peered_at) * (1 if size < PLAIN else 2), t          # 已经够大了还认不出，多等也没用
        self.near, self.step = False, None
        self._say("正在认这是哪种奇波")
        if row.peered >= PEER:
            self._leave("圆标", foe.box)
        elif not foe.locked and abs(aim) > 20 and t >= self.turn_at and not (self.led or t - self._pressed() <= LIT):
            if not (self._mixed(t) and self._stop()):
                self._turn(.8 * aim)
                self.turn_at = t + .4
            return False
        elif not foe.locked:
            self._lock(t, "锁定它，走近了看它是哪一种")
        self._go("forward" if ready and foe.locked and not self.led and size < PLAIN and row.peered < PEER else None)
        return False

    def _leave(self, why, box, sure=False):
        """不打它，把那一块照原样存下来。sure 是假的，就是认不准才没打：最后要说出来，不能说成都打完了。"""
        self.shied += not sure
        if self.diary and self.shot:
            x0, y0, x1, y1 = box
            self.diary.clip(self.shot.frame, (x0 - 60, y0 - 60, x1 + 60, y1 + 40), why)

    # ---- 没招惹过的 ----

    def _pressed(self):
        """「锁定」最近一次是什么时候按的。"""
        return self.fingers.last.get("target", -math.inf)

    def _freed(self):
        """最近按的那一下「锁定」，是不是锁着的飞得太高，特意解开的：真记录里解开以后镜头不转，名牌都留在原地，可以马上转过去。"""
        return 0. <= self._pressed() - self.freed_at < .6

    def _doubtful(self, one, t):
        """说是锁着这一条血条，可那颗白星也可能是紧挨着的一只不该打的身上的：它的名牌、血条也在星的上方，横着差不多近，刚不见的也算。"""
        if one.star is None:
            return False
        off = abs((one.box[0] + one.box[2]) / 2 - one.star[0]) + 40
        return (any(row.y < one.star[1] and abs(row.x - one.star[0]) < off for row in self.tally.shunned(t))
                or any(not self.heads.mine(head) for head in self.heads.under(one.star, t)))

    def _mark(self, foes, t):
        """锁着的那只看不到血条，就返回 (白星在哪, 是不是没招惹过的)：没招惹过的只有名牌，早就顶着血条的可能是血条高出了画面。星的上方又有血条、又有名牌的时候，横着离星近的那个才是它的。"""
        if t - self._pressed() <= .35:          # 刚按过锁定：这会儿的星还是上一下的
            return None, False
        for foe in foes or ():
            if foe.locked and foe.star:
                bare = (under := self.heads.under(foe.star, t)) and abs(under[0].x - foe.star[0]) < abs(_middle(foe) - foe.star[0])
                if bare or self.tally.keeps(foes, t, self.dark):
                    return foe.star, bool(bare)
        star = None if self.astray == t else self.reader.hud.star
        under = self.heads.under(star, t, unread=False) if star is not None and self.dark > .25 else ()
        return star, bool(under) and under[0].born > self.lit_at or any(not head.ours and head.name not in self.heads.high for head in under)         # 灭过再亮，正上方立着一块别人的名牌，或者星灭以后才露面的名牌：多半换了一只

    def _lock(self, t, why, gap=PRESS):
        """按一下锁定，返回按没按。锁着的时候再按是解开，所以要隔够了、没看到星才按。"""
        if t - self._pressed() < gap:
            return False
        if self.fingers.next and self.fingers.next[1].action == "attack":
            self.fingers._cancel("lock")        # 排着队的那一刀让一让，不然锁定老也轮不上
        self.fingers.take(Intent("target", why), t)
        done = bool(self.fingers.next and self.fingers.next[1].action == "target")
        if done:                                # 锁没锁着变了，以前推不推得动不作数了
            self.nudge, self.yoked = None, 0
        return done

    def _unlock(self, t, foe=None, much=1.):
        """锁在不该打的那只身上：解开。它老挡在前面，就算了。foe 是它的血条，没有血条的已经存过图了。much：算几回；单子外的碰着没关系，多试几回。"""
        if t - self._pressed() < PRESS:
            return
        if foe is not None and (row := self.tally.bar(foe)).peered < PEER:
            self._leave("血条", foe.box, not _murky(row))
        self._lock(t, "这只不打，解开")
        listed = [head for head in self.heads.here(t) if self.heads.mine(head) and head.named and not head.waived] if STEER and much < 1. and self.heads.free else ()
        if listed:
            head = min(listed, key=lambda one: abs(one.x - 960))
            self.freed_at = self.turn_at = t        # 边走边等，走近了它就成了最近的，再锁：照名牌挥不锁的话，刀会扫到旁边，模拟里误伤多一倍
            self._note(steer=[round(head.x), round(head.y)])
            return self._around(t, None, much)
        ours = [head.x for head in self.heads.here(t) if head.ours] + [row.x for row in self.tally.rows if not row.skip and row.seen == t]
        self._around(t, ("left" if min(ours, key=lambda x: abs(x - 960)) < 960 else "right") if ours else None, much)         # 往要打的那只那一侧挪几步，它就成了最近的

    def _around(self, t, way, much=1.):
        """不该打的那只碍事：往旁边挪几步再试。老是不行，就不打了。"""
        self.spares += much
        if self.spares > 2 * SPARES:
            self._finish("mixed")
        elif way:
            self.sidle = t + SIDLE, way

    def _turn_on(self):
        """单子外的精英甩不掉、咬得疼：还手。打倒了也不算数。"""
        self.sore = self.sore or any(row.alien for row in self.tally.rows)
        for row in self.tally.rows if self.sore else ():
            if row.alien:
                row.alien = row.skip = False

    def _hemmed(self, t):
        """单子外的精英贴着人：走不动多半是它挡着。"""
        return any(row.alien and t - row.seen < 1.2 and row.near for row in self.tally.rows)

    def _wary(self):
        """碰都不能碰的在不在旁边。单子外的精英不算：刀碰着它没关系。"""
        return self.seen_t - self.wary_at < 3.

    def _mixed(self, t):
        """眼前有没有不该打的（自己冲上来的精英怪也算）、还没认清的；照资料这一处本来就混着别的，看没看到都算有：个子高的走近了，名牌高在画面外面。有的话，没锁准要打的那只就不能出手：游戏自己挑一只打，多半是最近的。"""
        return self._wary() or self.heads.mixed or any(t - head.seen <= 2. and not self.heads.mine(head) and not self._slipped(head) for head in self.heads.all)

    def _strangers(self, t):
        """旁边有没有来历不明的：正追着人的、这一处本来就混着别的种类、名字从来没认清过的。都没有，才边走边认、才闪着跑。能不能挥刀不看这个。"""
        return self._wary() or self.heads.mixed or any(t - head.seen <= 2. and not self.heads.mine(head) and not head.was and not self._slipped(head) for head in self.heads.all)

    def _slipped(self, head):
        """只在画面左右边上露过一角、字一遍都没读出来的：镜头跟着锁定一转，它就挪进画面、当成另一块重新认了。为这一角不用等，也不当成旁边有个来历不明的（12-29 实机第 9 场，等了两秒，蝴蝶飞高了）。"""
        return HASTE and head.reads == 0 and head.seen < self.heads.at and not EDGE_X <= head.x <= 1920 - EDGE_X

    @staticmethod
    def _vetted(head):
        """它还顶着名牌的时候看过没有：名字认出来过，上面也看够了几眼、都没写着 SPECIAL。换成血条以后就不用从头看那么久。"""
        return head is not None and head.told and head.clean >= GLANCES[1]

    def _enough_looks(self, row):
        """这条血条头上那一行要看清几眼，才算上面没写着 SPECIAL。"""
        return GLANCES[1] if HASTE and self.scouted else GLANCES[2] if self._vetted(row.head) else BARE          # 来的路上看清了没有特殊奇波的，看三眼就行

    def _same_bar(self, row, foe):
        """两眼隔得久，中间没看到锁定换没换人，还说得准就是原来那条：星一眼没灭过，血条差不多在原处，血不满、又没多出来。别的一只没挨过打，冒出来是满血的。"""
        if row.trust is None or self.dark or not foe.locked or foe.hp.value is None:
            return False
        x, y, hp = row.trust
        return foe.hp.value < 95 and foe.hp.value <= hp + 3.5 and math.dist((x, y), (_middle(foe), foe.box[1])) < 100

    def _blind(self, row):
        """不挑种类的时候，这条血条是谁的说不准：头上写没写 SPECIAL 那一行一直在画面外面（血条贴着最上边），名牌也没认过。"""
        if ON_US and self.scouted and not row.rare and row.hp < HURT_HP and row.y < EAVES and (row.clean or not self.pet):          # 来路看清了、挨过我们的刀、血条顶着画面上边的：个子高的走到跟前就是这样，不为看不到那一行停手
            return False
        half = (row.cut or row.lone == self.seen_t) and row.clean < GLANCES[0] and not self._vetted(row.head)          # 看过几眼、还没看够，那一行就出了画面，或者连血条都看不到了
        return self.heads.free and (half or not (row.again or not row.clean and self._vetted(row.head)))

    def _unseen(self, t):
        """不挑种类的时候，有没有还没看清名牌的：眼前的，或者正锁着的这一只。"""
        prey = self.prey
        return self.heads.free and (self.heads.unread(t) or prey is not None and prey.held and not prey.over and (prey.lost > 0. or prey.row is None and not prey.looked))

    def _unsure(self, t):
        """眼前还有名字没认清的：一动手旁边的都会顶上血条，血条上不写名字，所以先都认清再出手。
        不该打的那只刚才还看得到、这会儿认不出血条的也算：它多半贴着脸，白星在它身上也会当成在后面那只身上。"""
        return self.led or self.heads.unread(t, NEWLY if self._firm() else 0.) or self._hiding(t)          # 锁着的那只看清了、就在跟前：远处那几块还没认出名字的，碍不着这一刀

    def _hiding(self, t):
        """不该打的里面，有没有刚才还顶着血条、这会儿却认不出来的。锁定以后，看到过它们的血条、上面没有星，或者等满了三秒，才信锁着的不是它们。"""
        return (any(row.skip and not row.alien and row.seen < t and abs(row.x - 960) < 900 for row in self.tally.rows)
                or self._wary() and self.other_at < self._pressed() + LIT and t - self._pressed() < 3.)

    def _greet(self, head, t, ready):
        """看得到名牌、还没锁上：转过去对准，名字对得上就锁定。锁不上，就照着名牌走过去。"""
        kept = self._hailed(head, t)
        aim, locking = _side(head.x), t - self._pressed() <= LIT + .2 and not (self._freed() and self.mark[1] < t)          # 特意解开的，星一没就能转
        if turned := abs(aim) > (20 if kept else 8) and t >= self.turn_at and not locking:        # 刚按过锁定，镜头可能正自己转。锁着的常偏在七八度到十五度，鼠标转不动它，白推还会把朝向记错
            if self._mixed(t) and self._stop():
                return False
            self._turn(.8 * aim)
            self.turn_at = t + .4
        ours = self.heads.mine(head)
        if ours and self._nobody_yet(head, t):          # 旁边有单子外的，这一块也可能是：先认出名字再锁，不然锁上了又得解开。正转着的那一圈也留着
            head.asked_at = min(head.asked_at, t)
            if t - head.asked_at < NAMING:
                self._say("正在认这是哪种奇波")
                self._go("forward" if LOOK_ON and not self.peace and abs(aim) < 20 and not locking and head.size < NIGH and self._open(aim, 3., t) else None)
                return False
        if ours:                            # 没认清的不算找到了：转了几面照样接着数，不然旁边站着几只别的，永远转不完一圈
            self.foe_at, self.search, self.empty = t, None, False
        if ours and kept and self.diary and self.shot and t - self._pressed() >= 1. and self.clipped != self._pressed():         # 按过一秒还没认出星：存一块原图，以后照着校
            self.clipped = self._pressed()
            self.diary.clip(self.shot.frame, (head.x - 110, head.y - 20, head.x + 110, head.y + 360), "没认出星", "锁定")
        if ours and not locking and (head.asked >= 2 or kept and abs(aim) < 25):
            share = 1. if NIGH and head.size >= NIGH and not self._dicey(head, t) else .6 * max(1., head.size)          # 名牌放大到 NIGH 倍，就算到了跟前。以前要一倍七以上；旁边有打不得的，照旧
            return self._stalk((head.x, head.y + share * REACH * TYPICAL), t, ready, head)
        still = t - self.mark[1] < 2 * DIZZY and self._pressed() < self.mark[1] - .15          # 星刚灭，又不是自己解开的：锁多半还在，只是挡住了，或者正换到下一只身上。真记录里灭了不到 0.6 秒就按的 12 回，10 回成了解开
        early = self._misfired(t)
        if ours and abs(aim) < (8 if head.amiss else 38 if early or SWIFT_AIM and HASTE and self.scouted and t - self.began < 1.6 and sum(one.seen >= self.heads.at for one in self.heads.all) == 1 else 25) and not (turned or locking or still) and t - self._pressed() >= (EARLY[1] if early else PRESS + .4 * self._freed()):          # 特意解开的多走两步再锁：离这只近了，才不会又锁回天上那只
            if self._still_reading(head, t):           # 旁边还有一块大得多的，名字还没读出来：等半秒，别先锁了远的
                self._go(None)
                return False
            if abs(aim) > 3 and self._off_centre(head, t):         # 锁定挑靠正中的：先转到它
                if t >= self.turn_at:
                    self.centred[id(head)] = self.centred.get(id(head), 0) + 1
                    self._note(nearer=[round(head.x), round(head.y)], size=head.size)
                    self._turn(aim)
                    self.turn_at = t + .3
                self._go("forward" if ready and abs(aim) < 25 and not self._strangers(t) else None)
                return False
            head.asked += 1
            self._hide(aim)
            if self._lock(t, "锁定它，镜头会自己跟着", *((EARLY[1],) if early else ())):
                self.hailed = self.port.now(), head
        self._say("正在走过去" if ours else "正在认这是哪种奇波")
        on = ready and (abs(aim) < 25 and not self._strangers(t) if ours else abs(aim) < 30 and self._closer(head, t))         # 锁上要半秒多，这一会儿也走着：旁边只有要打的，走近了碍不着谁
        self._go("forward" if on else None)
        return False

    def _hailed(self, head, t):
        """按过「锁定它」、星却没认出来：锁多半在它身上，再按就是解开。12-24、25 八趟，水灵仔一系按了锁定，1.3 秒内认到星的不到一半，36 回两秒里又按了一下，等于自己解开。
        已经照着名牌走到跟前、正打着的也不再按；走近两回还没打着，就是锁在看不见的另一只身上了：过了时候照旧再按。只对按的时候那块名牌作数；让锁定帮忙找的不算，它能锁到三十米外，锁到谁说不准。
        锁也可能在旁边那只身上，刀跟着锁走。所以两秒内看到过的别的名牌，每一块都得是打了没关系的：不能打的、单子外的精英、还没认准是谁的，有一块就照旧再按，等于解开。单子外的精英追着的也一样。"""
        prey, pressed, (at, whom) = self.prey, self._pressed(), self.hailed
        if self._misfired(t):
            return False
        if self._strangers(t) or self._freed() or self.chased():
            return False
        if self._dicey(head, t):
            return False
        if prey is not None and not (prey.held or prey.over) and prey.head is head and (prey.near or prey.rounds) and prey.rounds < 2:
            return True
        on = NIGH and prey is not None and not prey.held and prey.head is head and prey.went is not None and head.size < HUG          # 正照着它走、还没到的，多等一会儿：现在要走到更近才挥
        return whom is head and 0. <= pressed - at < .6 and t - pressed < HAILED + NIGH_S * bool(on)

    def _misfired(self, t):
        """刚落地那一下按的锁定，过了一阵星还没亮：人还在半空，游戏没理。再按一次，不当成锁上了只是没认出星。
        12-29 十三圈，落地就按的 56 回里 10 回一秒内没星，8 回都是第二下才锁上，白等一两秒；有一回第二下来得晚，蝙蝠已经飞过石头不见了（20261229_200547 第 9 场）。"""
        pressed = self._pressed()
        return SWIFT_AIM and HASTE and self.scouted and pressed - self.began < EARLY[0] and t - pressed >= EARLY[1] and self.mark[1] < pressed

    def _dicey(self, head, t):
        """两秒内看到过的别的名牌里，有没有打不得的：不能打的、单子外的精英、还没认准是谁的。"""
        names = self.heads.names
        listed = self.heads.free and names is not None and names.first
        return any(not self.heads.mine(one) or listed and (not one.named or self.heads.extra(one) and one.named in names.big) for one in self.heads.all if one is not head and t - one.seen <= 2.)

    def _yoked(self, t):
        """推了两回镜头，名牌全都还在原地：一定锁着谁，只是星没认出来，锁的又不是要打的那只，不然用不着转。不解开，就一直推、一直转不过去。"""
        if self.north is not None:              # 镜头朝哪边量得出来：推没推动照量的说（_bearings）
            self.nudge = None
        elif self.nudge is not None and self.heads.at > self.nudge[0] + .06:
            (_, way, were), self.nudge = self.nudge, None
            now = [(head.x, head.y) for head in self.heads.all if head.seen == self.heads.at]
            stuck = abs(way) >= 10 and were and all(any(abs(x - a) < 50 and abs(y - b) < 30 for a, b in now) for x, y in were)          # 转十度，名牌要挪一百七十点以上
            self.yoked, self.yoked_at = (self.yoked + 1 if t - self.yoked_at < 2. else 1, t) if stuck else (0, t)
        held = self._pressed() > -math.inf              # 这一场按过锁定：打倒一只，它会自己换到别处的一只身上，画面里看不到星。量得出没转成的，头一回就算数
        return self.yoked > (not (held and self.north is not None)) and t - self.yoked_at < 2. and (self.gaze is None or held or t - self.began > SWING_S)          # 刚下坐骑那一秒推镜头，游戏也不理：没按过锁定的不会是锁着谁

    def _nobody_yet(self, head, t):
        """这一块还没认准是谁，旁边 20 秒内又有过单子外的，或者只数早够了：可能也是一只单子外的，先不算找到。"""
        return not head.named and (t - self.outsider_at < 20. or self._enough() and bool(self.heads.names and self.heads.names.first))

    def _hide(self, aim):
        """刚从天上那只身上解开，它还在画面里的：往另一边再转一点，让它出了画面，锁定就不会又挑它。要打的这只在 aim 度，得还留在画面里。"""
        for head in self.heads.all if self._freed() else ():
            side = (head.way - self.heads.pan + 180) % 360 - 180
            more = math.copysign(47. - abs(side), -side)
            if self.seen_t - head.soared < HANG and abs(side) < 47. and abs(aim - more) < 38.:
                self._turn(more)
                self.turn_at = self.port.now() + LIT + .1
                return

    def _closer(self, one, t):
        """名字认不出：站着认一会儿，走近两步，再站住认。还没看到名牌的，站着也认不出来：锁定能锁到三十米外，名牌十几米内才有，一直走过去。"""
        more = min(.5, t - one.puzzled_at)
        one.puzzled, one.puzzled_at = one.puzzled + more, t
        if one is self.prey:
            return one.puzzled > .6
        self.puzzled += more
        return one.puzzled > 1.2 and one.puzzled % 2 < .7

    def _baffled(self, one):
        """认了很久还认不出，以后就不去认它了，当没看到。连名牌都没看到的，多半还远，走过去要久一点。贴着人的那只，镜头一转就像换了一块名牌，所以加起来也有个数；刚说过从头再认的，总得先认几遍。"""
        return one.puzzled >= NAMELESS * (2.5 if one is self.prey else 1) or self.puzzled >= 1.5 * NAMELESS and (one.puzzled > 1.5 if one is self.prey else one.reads >= 5)

    def _peek(self, star, k):
        """锁着它，却只看得到一颗星，已经 k 秒了：多半还远，或者名牌、血条让树枝、石头挡住了。返回往哪边走：还远的往前走；在跟前的横着绕，换个角度看。"""
        if star[1] <= UNDERFOOT + self.sunk:
            return "forward"
        k %= 5.6
        return "left" if k < 1.6 else None if k < 2. else "right" if k < 5.2 else None

    def _reach(self, prey):
        """星比名牌低多少像素就算够得着。旁边有别的种类的再走近半米：差一点够不着，刀就落到站得更近的那只身上了。"""
        return REACH * self.tall.get(prey.head.name if prey.head else "", TYPICAL) * (1.12 if not self.heads.free and self._mixed(self.seen_t) else 1.)

    def _gap(self, star, head):
        """星比名牌低多少。名牌看得慢，要拿同一张画面上的星来比：它一飘一落，差一眼就差出一两米。"""
        at = min(self.trail, key=lambda row: abs(row[0] - head.seen), default=None)
        return (at[2] if at is not None and abs(at[0] - head.seen) <= .08 else star[1]) - head.y

    def _guess(self, prey, t):
        """它离脚底几米、离人几米。多远，取半秒多以内量的几次里中间那个；多高，照这一眼的星算。没量到是 None。
        镜头低几度是在一台电脑上量的，十米外差五度就差一米：远处的只拿来看还有多远，太不太高到了跟前再说（_aloft）。"""
        some = [far for at, far in prey.fars if t - at <= .7]
        return _spot_at(statistics.median(some), prey.y, self.lean) if some else None

    @staticmethod
    def _cap():
        """离脚底超过几米就够不着。"""
        return CAP_HIGH if UPCLOSE < math.inf else HIGH_M

    def _sky(self):
        """看不到名牌的，星高过画面上这一行就当太高、当飞出去了。"""
        if UPCLOSE == math.inf:
            return SKY + self.sunk
        return SKY_LOW + _row_of(CAP_HIGH, UPCLOSE, self.lean) - _row_of(CAP_HIGH, UPCLOSE)         # 镜头一抬高，自己也低了一米：照跟前刚好够得着的那个高度算，不照远处的算

    def _remote(self, prey, t):
        """锁着的这只，名牌一眼没见过、星又在画面高处：是不是还该朝它走。旁边有说不准的不去。"""
        if not (REMOTE_S and prey.held and prey.head is None and not prey.fars and REMOTE_Y <= prey.y < self._sky()) or self._mixed(t):
            return False
        prey.sky = prey.sky or t
        if t - prey.sky < BACKED_S:         # 先照旧往后退：在头顶上的，退一步名牌就露出来了
            return False
        prey.remote = prey.remote or (t, prey.y)
        return t - prey.remote[0] <= REMOTE_S and prey.y > prey.remote[1] - 30          # 坡上的走近了还在那一行；头顶的走一步就往上窜

    def _hovers(self, prey, t):
        """到了跟前，它是不是还过了线。远的不说：低着头看，十米外的差一两米说不准，走过去再看。名牌看不到了，可刚才量过还远着的，接着走，走到跟前以前也不说。"""
        close = lambda ahead: ahead <= UPCLOSE or prey.head is not None and prey.head.size >= UP_SIZE and t - prey.head.seen <= .5
        if guess := self._guess(prey, t):
            high, near = guess[0] > prey.cap - .5 * self._strangers(t), close(guess[1])           # 旁边有不该打的，再低半米才挥：够不着的那一刀会落到它身上
        else:
            high = prey.y < self._sky()
            near = (not prey.fars or prey.head is None) and not self._remote(prey, t) or bool(prey.fars) and prey.head is not None and (prey.head.y < BRIM or t - prey.fars[-1][0] >= (_spot_at(prey.fars[-1][1], prey.y, self.lean)[1] - UPCLOSE) / PACE)          # 名牌从画面上边出去的：够得着的，离人一米半以外名牌都还在画面里，它就是太高
        near |= prey.high and not (prey.remote and self._remote(prey, t))                       # 说过太高的，降到线以下才改口：不然退两步又说不准，来回走
        prey.vague = (prey.vague or t) if high and not near else None
        return high and (near or t - prey.vague > VAGUE_S)

    def _aloft(self, prey, t):
        """它是不是太高，刀够不着。名牌出了画面、星又在最上边的也算；星在中间、名牌只是被挡住了的，说不准，不算。"""
        if UPCLOSE < math.inf:
            high = self._hovers(prey, t)
            prey.risen = (prey.risen or t) if high else None
            if high and not prey.high and prey.near and prey.opened < math.inf and t - prey.risen < BOBS and not self._strangers(t):          # 正挥着，它往上飘了一下
                high = False
        else:
            guess = self._guess(prey, t)
            high = guess[0] > HIGH_M - .5 * self._strangers(t) if guess else prey.y < self._sky()         # 旁边有不该打的，再低半米才挥：够不着的那一刀会落到它身上
        prey.shoot = self._shoots(t, high and (prey.near or self._hard_by(prey, t)))
        prey.high = high and not prey.shoot
        return prey.high

    # ---- 够得着远处的 ----

    def _metres(self):
        """锁着的这只离人几米，连高低一起算。量不出来是 None。"""
        if foe := next((foe for foe in self.foes or () if foe.locked), None):
            return math.hypot(self._up(foe), max(0., BADGE / where(foe)[1] - BOOM_M))
        guess = self._guess(self.prey, self.seen_t) if self.prey is not None and self.prey.held else None
        return math.hypot(guess[0], max(0., guess[1])) if guess else None

    def _shoots(self, t, idle):
        """在场的这位从这里就打得着锁着的这只：不用走到跟前，也不用等它降下来。还不知道打不打得着远处的，飞得太高、反正要干等的（idle）拿它试，两下两下地试。
        旁边有不该打的、说不准的，一律照近战的来：隔得远，刀落在谁身上更说不准。"""
        if not self.arms or not (who := self.brain.active) or self._mixed(t) or not self._plain(t):
            return False
        reach, metres = self.arms.reach(who), self._metres()
        if metres is not None and metres > LEGIBLE and any(foe.locked for foe in self.foes or ()):
            return False
        if reach is None:
            return idle and metres is not None and FAR_M <= metres <= CAP_M and self.arms.trying(who)
        return metres <= min(reach, LEGIBLE + 1.) if metres is not None else reach > 0. and self.star is not None and self.star[1] < self._sky()          # 量不出来、星又在画面最上边：已经到它下边了

    def _plain(self, t):
        """隔着远打的，锁着的就是挨打的那只：它头上要真看清过几眼、没写 SPECIAL。锁定刚跳到别的身上的半秒里不打：可能正跳到刚冒出来的一只特殊的身上。"""
        if t - self.heads.jumped_at < HOPPED_S:
            return False
        if (foe := next((foe for foe in self.foes or () if foe.locked), None)) is not None:
            return bool(row := self.tally.bar(foe)) and (row.clean >= GLANCES[1] or self._vetted(row.head))
        prey = self.prey
        return prey is None or prey.head is None or prey.head.clean >= GLANCES[1]

    def _judge(self, foes, t, bare):
        """刚才隔着远挥的那几下打中没有。bare：上一眼锁着的那只还没有血条。"""
        if self.dark < SLOW:                # 星不见了的，可能就是这一下打倒的：等说清楚了再算
            self.arms.settle(t)
        if self.tally.hurt_at == t or self.tally.kills > self.counted or bare and any(foe.locked and foe.hp.value is not None and foe.hp.value < 95 for foe in foes or ()):
            known = self.arms.reach(self.brain.active)
            self.arms.landed()
            if not known and (reach := self.arms.reach(self.brain.active)):
                self._note(arms=self.brain.active, reach_m=round(reach, 1))

    def _call(self, slot, why, t):
        """换 slot 号位上场。上场的、下场的都可能甩一招，所以没看清有没有特殊奇波、旁边有认不出的，都不换。上没上来看画面：没上来的再叫一回，还不行（倒下了、没缓过来）这一场不再叫。"""
        last, at = self.called
        pressed = last is not None and self.fingers.last.get(f"swap{last}", -math.inf) >= at
        if pressed and self.brain.active != last and t - at > 1.5:
            self.stuck[last] += 1
            self.called = None, at
        if slot is None or slot == self.brain.active or self.stuck[slot] > 1 or t - at < (2. if pressed else .3) or not self.free or self.peace or self._mixed(t) or self._unseen(t) or self._unsure(t):
            return
        self.fingers.take(Intent("swap", why, slot=slot), t)
        if self.fingers.next is not None and self.fingers.next[1].action == "swap":
            self.called = slot, t

    def _swapping(self):
        """换人那一下排着队、正按着：等它做完再收手，不然一小段一小段地打，老也按不下去。"""
        waiting, held = self.fingers.next, self.fingers.held
        return bool(waiting and waiting[1].action == "swap" or held and held[0].startswith("swap"))

    def _awaits(self):
        """单子上写的那一位还没上来，也还没说过她上不来：一下都不打，反制也不行。打起来以后不再换。"""
        return bool(self.who) and self.there < 2 and self.struck_at is None and not self._lent(t=self.seen_t)

    def _lent(self, t):
        """为了打天上的，换了别人上来：这一阵不催单子上那一位上场，不然两个人换来换去。"""
        return bool(self.arms) and self.called[0] not in (None, self.who) and (t - self.called[1] < 8. or self.brain.active == self.called[0])

    def _put_up(self, active, t):
        """开打以前先换成单子上写的那一位，画面上连着两眼看到她在场才算。返回要不要站住等她。每一处都要看：骑一趟坐骑下来，在场的常常就换了人（hunt.md）。
        只看不打的时候不换，上场会甩一招；可看到它们了就先不往前走，等开打那一步离得还远时换。倒下了、叫两回没上来的，用在场的打。"""
        self.there = self.there if active is None else self.there + 1 if active == self.who else 0
        hp = self.brain.hp(self.who)
        if self.there > 1:
            self.brain.absent = 0
            return False
        if hp is not None and hp < FIT:
            return not self.peace and self._pass_over(*("weak", f"{self.who} 号位血太少，没换她上") if hp > 0 else ("down", f"{self.who} 号位倒下了"))
        if self.stuck[self.who] > 1 or self.waited > CALL_S:
            return not self.peace and self._pass_over("absent", f"{self.who} 号位上不来")
        if not self.ready or self.peace and not self.sight():
            return False
        # 顶着血条、离得远：头上写没写 SPECIAL 还看不到，打起来以后小地图图标也不亮。刚走到看得到的地方，也要从头看满一阵：在远处看的那些眼不算
        afar = any(foe.kind != "首领" and BADGE / where(foe)[1] - BOOM_M > LEGIBLE for foe in self.foes or ())
        self.afar_at = t if afar else self.afar_at
        closing = not afar and t - self.afar_at < LOOK_S
        if self.peace or afar or closing or not self.free or self._mixed(t) or self._unseen(t) or self._unsure(t):
            stand = self.stood < STAND_S + 3 * LOOK_S * closing and not self._wary() or t - self.called[1] < 2.
            self.stood += self.lapse * stand
            return stand
        self._say(f"先换 {self.who} 号位上场")
        self._call(self.who, "单子上写的是她上场", t)
        self.waited += self.lapse
        return True

    def _pass_over(self, key, why):
        """这一处不等单子上写的那一位了，说一声。倒下的那个不算进「倒下几个人就撤」，别的照旧。返回假：不用站着等。"""
        self.brain.absent = self.who if self.brain.hp(self.who) == 0 else 0
        self.who = 0
        self.tell(key, f"谁上场打：{why}，这一处用现在在场的打。")
        return False

    def _sluggish(self):
        """血一直在掉，可是照这样打倒一只要很久：说一声换个伤害高的。一滴没掉的、有一下就掉了一大截的不说：不是伤害低，是老打不中。"""
        if self.tally.bite < BITE and 0. < self.tally.shed < 100. * self.toil / SLOW_S:
            self.tell("slow", "打得很慢。想换一位伤害高的，先停下来，再在单子的「谁上场打」里选。")
            self.toil = -math.inf

    def _able(self):
        """还能打的是哪几个号位。血看不清的不算。"""
        return [slot for slot in (1, 2, 3) if (self.brain.hp(slot) or 0.) > self.policy.retreat_hp]

    def _surely(self, prey, t):
        """真的太高，不是隔得远算高了：六米以外每远一米多算两成。换去打别的只看这个。现在远的本来就不说太高。"""
        if UPCLOSE < math.inf:
            return True
        guess = self._guess(prey, t)
        return guess is None or guess[0] - .2 * max(0., guess[1] - DASH_M) > HIGH_M

    def _hard_by(self, prey, t):
        """是不是已经在它跟前了，或者跟不过去：前面有坎、有水，再走就离这一群太远。还远着的，照平常那样走过去，走不动、追太久也照平常的规矩。"""
        if UPCLOSE < math.inf:
            return True                         # 说得出太高的，就已经在跟前了
        guess = self._guess(prey, t)
        return guess is None or guess[1] < DASH_M * (1.6 if prey.head and prey.head.y <= EAVES else 1) or self.clear is not None and self.clear(_side(prey.x), 3.) is False         # 飞得高的，隔着八九米名牌就到了画面顶上

    def _from_afar(self, prey, t):
        """说它太高，可还隔着六米以上：远处的本来就会算高，多半是前面走不过去，或者早就当成到了。返回这一眼办完了没有，没有的照平常等它降下来。
        走不过去的：有低的就换；没有的等 BARRED_S 秒，先放下，过一会儿再来一次，还不行才放过它。走得过去、扣掉算远了的误差并不高的：接着走。"""
        guess = self._guess(prey, t)
        if UPCLOSE < math.inf or guess is None or guess[1] < DASH_M or prey.y < self._sky():
            return False
        if self.clear is not None and self.clear(_side(prey.x), 3.) is False and not self._wades(prey, t):
            if self._swap(prey, t):
                return True
            self._go(None)
            self._because("前面走不过去")
            prey.hung += self.lapse if self.free else 0.
            if prey.hung < BARRED_S:
                return True
            head = prey.head
            if head is None or head.again:
                self._waive(head)
                self._spare(prey, t)
            elif self._lock(t, "前面走不过去，先放下，回头再来"):
                self.freed_at, prey.over, head.again, head.wait = t, True, True, t + PUT_OFF
            return True
        if self._surely(prey, t) or prey.went is not None and t - prey.went > WALK or not self.ready:
            return False
        prey.near, prey.went = False, prey.went or t
        self._walk(prey, t)
        return True

    def _wades(self, prey, t):
        """眼前三米直着走不过去，可手上有脚下的网格、绕得过去，又带着自己的奇波、来路看清了：头几秒接着绕着走、让它隔空打，不站着等（20261229_192440 第 3 场，锁上不到一秒就放下，重新找花了五秒）。"""
        return self.path is not None and HASTE and (self.scouted or self._escorted()) and bool(self.pet) and not self._enough() and t - prey.since < HOVER_SHORT

    def _barred(self, prey, t):
        """还隔着老远、看着又高，前面却走不过去（有坎、有水）：多半飘在河面上，别跟着走进水里。眼前有低的就换；没有的，等 BARRED_S 秒先放下。返回这一眼办完了没有。"""
        guess = self._guess(prey, t)
        if not (prey.vague or guess is not None and guess[1] > UPCLOSE and guess[0] > CAP_HIGH) or self.clear is None or self.clear(_side(prey.x), 3.) is not False or self._wades(prey, t):
            return False
        if self._swap(prey, t):
            return True
        self._go(None)
        self._because("前面走不过去")
        if self.ready and not self.peace:
            prey.hung, self.hung = prey.hung + self.lapse, self.hung + self.lapse
            if prey.hung >= BARRED_S:
                self._put_off(prey, t)
        return True

    def _outside(self, prey, t):
        """锁着的这只是不是在别的群那边：离最近的刷新点太远，又没在跟前。还没看到名牌、星也没在脚边的，至少在十三米外。人走起来以后方向才准，走了半秒多才说。
        落地头几秒，镜头朝哪边常常报错一百多度：真的越走离刷新点越远了，才信。"""
        guess, home = self._guess(prey, t), self._afar(0., 0.)
        self.trace.append((t, home))
        far = _spot_at(prey.fars[-1][1], prey.y, self.lean)[1] if guess else 13. if not prey.looked and self._sky() <= prey.y <= UNDERFOOT + self.sunk else 0.
        roam = self.roam + LOOSE_M * (HASTE and self.scouted and self.exact and not self._enough())          # 只数没够、来路又看清了的：多半就是自己那只飘远了，再追远一点
        if HASTE and self.pet and not guess and home > roam and self.leg is not None and self.leg[0] == "forward" and t - self.leg[1] > .6 and home > min(was for at, was in self.trace if t - at < 2.) + 1.:
            return True                         # 名牌看不见、说不出它多远，可人自己已经走出去这么远、还在往外走（20261229_185650 第 2 场：跟着一颗星走出去四十九米，来回花了四十秒）
        return (far > 5. and home > min(was for at, was in self.trace if t - at < 2.) + 1. and self.leg is not None and self.leg[0] == "forward" and t - self.leg[1] > .6
                and self._afar(_side(prey.x), far) > roam)

    def _shun(self, prey, t):
        """在别的群那边：解开，不追过去。"""
        self._go(None)
        if self._lock(t, "它在别的群那边，不追"):
            self.shunned, self.freed_at, prey.over = self.shunned + 1, t, True
            self.again_at = min(self.again_at, t + .3)          # 转完一圈站着等的那八秒里才锁到它的：放下以后马上接着找，别站满（20261229_180201 第 7 场，白站六秒）
            self.glimpse = -math.inf, 0.            # 它不算「刚才还看得到的」，不然找的时候又往那边追
            self.shun_at = t, self.heads.pan + _side(prey.x)
            self._note(shun=[round(prey.x), round(prey.y)], afar=round(self._afar(0., 0.), 1))
            if prey.head is not None:
                prey.head.out = True
        return False

    def _lower(self, prey, t):
        """眼前有没有离地低、多半打得着的另一只。顶着血条的照大小算得出远近，高低也就算得出来；没招惹过的只看名牌：离地低的，或者比锁着的这只低一截的。旁边有来历不明的不换：锁定会挑谁说不准。"""
        own = prey.head.y if prey.head and prey.head.seen >= self.heads.at else 0.         # 自己那块看不到：高出画面了
        return not self._strangers(t) and (
            any(head is not prey.head and head.seen >= self.heads.at and self.heads.mine(head) and t - head.soared >= HANG and (
                not self._lift(head) or head.y >= max(FAIRLY + self.sunk, own + 60)) for head in self.heads.here(t))
            or any(not foe.locked and foe.kind != "首领" and where(foe)[1] > OTHERS and not self.tally.skipped(foe) and self._up(foe) < self._cap() - .5 for foe in self.foes or ()))

    def _swap(self, prey, t):
        """锁着的飞得太高，眼前又有低的：解开，转过去打低的，回头再来打它。返回换没换。再锁的时候挑谁由游戏定，可能又锁回它身上，所以有个数。"""
        if self.swaps >= SWAPS or not self.ready or not self._lower(prey, t) or not self._lock(t, "它飞得太高，先打旁边低的"):
            return False
        self.swaps, self.freed_at, prey.over = self.swaps + 1, t, True
        if prey.head is not None:
            prey.head.soared = t
        self._note(swap=self.swaps)
        self._go(None)
        return True

    def _sic(self, prey, t):
        """让自己的奇波去打锁着的这只，不用等走到跟前、等它降下来。跟着的奇波要我们先挥一下才会动手（挥空也算），隔着十来米、飞在头顶上的它都打得着：
        12-29 实机第六圈，隔空一刀，狐狸马上朝远处那只射过去；换成大锤那位去打天上的，她自己的那只够不着，三十秒一下都没打中。够不着的还放奇波技（Q，图标亮着才按）。
        只在带着奇波的时候：来路看清了没有特殊奇波；锁着的真认清过是谁、上面看够几眼没写 SPECIAL，旁边没有不该打的。
        飞得高、名牌在画面外面一眼没见过的也打：小地图一路看着没有特殊的，打错一只普通的不要紧，漏掉一只要紧（20261229_160449 第 16 场，三只都在坡上，锁着站了十五秒）。"""
        head = prey.head
        blind = (HASTE and self.scouted and t - prey.since >= BLIND_S and not self._wary()          # 名牌露着、字一直认不出来的也一样：上面看清几眼没写 SPECIAL 就行（同一圈第 10 场，锁了六秒，认不出名字，放过了）
                 and (head is None or not head.rare and head.clean >= GLANCES[1] and not head.out and not self.heads.extra(head)))
        no = next((why for why, on in (('不许挥', not self.free), ('刚冒出来', self._raw(prey, t)), ('没锁', not prey.held), ('丢过', prey.lost), ('解开中', prey.over), ('到跟前', prey.near), ('刚换', not self._plain(t)), ('没看过', not blind and not prey.looked), ('不够几眼', not blind and head is not None and head.clean < GLANCES[1]), ('旁边', not blind and (self._mixed(t) or self._unseen(t)))) if on), '')
        if no != self.sicno:
            self.sicno = no
            self._note(sicno=no)
        if (not ROUSE_S or not self.pet or not self.free or self.peace or self._raw(prey, t) or not prey.held or prey.lost or prey.over or prey.near or not self._plain(t)
                or not blind and (not prey.looked or head is None or head.rare or head.clean < GLANCES[1] or self._mixed(t) or self._unseen(t))):
            return
        if (far := self._guess(prey, t)) and far[1] > SIC_M or prey.beside and not self.scouted:          # 名牌说不准是不是它的，来路又没看清：不隔空打，走近了再认
            return
        if self._goad(t, prey.high or blind and prey.y < self._sky()) and self.sicced != prey.since:           # 奇波才开始打它：先前干等的不算
            self.sicced, self.sicced_at, prey.hung = prey.since, t, 0.

    def _escorted(self, sure=True):
        """在场的就是带着星云伊欧的那一位，它也在外面：人按一下左键它才打锁着的那只，不按就不动，三十米以内、头顶上都够得着。换了别人上来，跟着的就不是它了。
        sure 填假：刚按过召出、还没看见出来没有的也算（20261231_122121 第 22 场，召出来不到三秒就换走了）。"""
        return ESCORT and self.loyal and (bool(self.pet) or not sure and self.pet is None) and self.who > 0 and self.brain.active == self.who

    def _unnamed(self, prey, head, t):
        """来路看清了没有特殊奇波、名牌上面也看够几眼没写 SPECIAL 的：名字还没认完就动手，打错一只普通的不要紧。
        以前要等同一个名字认出两遍，人站在跟前白等一秒半，每一处都这样（20261229_185650，十三处里十一处第一刀在 2.3–2.7 秒）。"""
        return (SWIFT_AIM and HASTE and self.scouted and self.pet and self.free and not self.peace and prey.held and not prey.lost and not prey.over and head is not None and not self._raw(prey, t)
                and t - prey.since >= BLIND_S and not (head.rare or head.hinted or head.out or self.heads.vague(head)) and head.clean >= GLANCES[1] and not self._wary())

    def _sic_bar(self, foe, t):
        """顶着血条、还隔着几米的：一边走过去一边隔空挥，让自己的奇波接着打它。和 _sic 一样，只在来路看清了没有特殊奇波的时候。"""
        row = self.tally.bar(foe)
        if (ROUSE_S and self.pet and HASTE and (self.scouted or self._escorted() and self._legible(foe) and row is not None and row.clean >= self._enough_looks(row)) and self.free and not self.peace and row is not None and not (row.skip or row.rare) and foe.kind == "小怪"
                and not (t - row.born < SETTLE and self._late(row.born)) and not self._wary() and t - self.heads.jumped_at >= HOPPED_S and where(foe)[1] >= BADGE / (SIC_M + BOOM_M)):
            self._goad(t, self._up(foe) >= self._cap())

    def _goad(self, t, high):
        """隔空挥一下（够不着、奇波技又亮着的放奇波技），隔 ROUSE_S 秒一次。返回这一下按了没有。锁着的那只名字没读懂的，不让奇波去打。"""
        if self.prey is not None and self.prey.held and self.prey.row is None and self.heads.vague(self.prey.head):
            return False
        last = self.fingers.last
        blow = max(last.get("attack", -math.inf), last.get("command_kibo", -math.inf))
        what = "command_kibo" if self.kibo_lit and high and t - last.get("command_kibo", -math.inf) >= SIC_S else "attack"
        if t - blow < ROUSE_S:
            return False
        order = Intent(what, "让自己的奇波去打它")
        if self._trace:
            self._trace.order = order
        self.fingers.take(order, t)
        if self.fingers.next is None or self.fingers.next[1].action != what:
            return False
        self.struck_at, self.sic_at = self.struck_at or t, t
        return True

    def _beneath(self, prey, t):
        """它飞得太高：一下都不挥，跟着它走，等它降下来。停在它前面两到三米半，飞得更高的停远一点，别钻到底下，到了正下方它就出了画面。
        一直不降，就放过它。等着看有没有特殊奇波、等着认名字的时候，本来就不能挥，不算在里面。"""
        if (prey.head is None and prey.y < self._sky() and t - prey.since >= .5 and t - self.aloft_at[0] < 10. and _apart(self.heads.pan + _side(prey.x), self.aloft_at[1]) < 12
                and self._lock(t, "刚才等过、放过的就是它，不再等一遍")):
            self.freed_at, prey.over = t, True          # 看不到名牌，说不出是谁，可方向一样、又都在画面最上边。不算又放过了一只；它降下来、露出名牌以后照打
            self._go(None)
            return False
        guess = self._guess(prey, t)
        over = prey.y < self._sky() and (not prey.fars or t - prey.fars[-1][0] > .3)        # 名牌先出了画面：就在头顶上，刚才量的几米不作数了
        far = guess[1] if guess and not over else 0.
        prey.near = False
        prey.backed = (prey.backed or t) if far < STAND[0] else None
        way = "forward" if far > STAND[1] and prey.head.y > EAVES else "back" if prey.backed and t - prey.backed <= (BACK_S if self.arms and not prey.looked and self.arms.hopeful(self._able()) else YIELD) else None         # 就在头顶、名牌一眼没见过的，要打天上的就多退几步，先看清它是谁。名牌快出画面上边了，就不再往前：再近就看不到它降没降下来
        ahead = self.clear(_side(prey.x) if way == "forward" else 180., 3.) if way and self.clear is not None else True
        if self.arms and (self.arms.reach(self.brain.active) or math.inf) < (self._metres() or 0.):          # 她还差一点够得着：再往前，不管看不看得到它的名牌
            way, ahead = "forward", self.clear is None or self.clear(_side(prey.x), 3.)
        if not self.ready or ahead is False or way == "back" and not ahead:          # 说不准的照样跟着走，不往后退
            way = None
        if self.arms and not self._escorted(sure=False) and not (self.pet and (self.arms.reach(self.brain.active) != 0. or self.sicced == prey.since and t - max(self.sicced_at, self.tally.hurt_at) < PATIENT_S)):                       # 有够得着的，换她上来；在场的试过了够不着，还有没试过的，换上来试。带着奇波的先让它打：换了人，跟着的也换成那位的
            able = self._able()
            self._call(self.arms.best(able) or (self.arms.untried(able) if self.arms.reach(self.brain.active) == 0. else None), "它飞得太高，换个人试试", t)
        self._say("它飞得太高，等它降下来")
        self._because("飞得太高" if guess else "飞到画面上边去了")
        if HOVER < math.inf:                # 照钟走：旁边又冒出来一只、名字在重认，都照样数。只有放哨说像有特殊奇波、血量没看清的那一阵不算
            if self.ready and not self.peace:
                more = min(self.lapse, .125) * (SICCED if t - self.sic_at < 2. * ROUSE_S else 1.)            # 自己的奇波正在打它的，多等一阵。 慢电脑两眼隔得久，按看过几眼算：不然它刚要降下来就放下了，多漏百分之二三
                prey.hung, self.hung = prey.hung + more, self.hung + more
                patient = HOVER_SHORT if self.pet and HASTE and (self.scouted or self.loyal and self.brain.active == self.who) and not self._enough() and HOVER < HOVER_SHORT else 0.
                if prey.hung >= max(patient, HOVER_AGAIN if prey.head is not None and prey.head.again or t - self.glanced[0] < HANG + HOVER_AGAIN + REAR or self.lofty > 2 or self.hung > 3 * HOVER else HOVER):
                    return self._put_off(prey, t)
        elif self.free and not self.peace and not self._unsure(t):
            prey.hung, self.hung = prey.hung + self.lapse, self.hung + self.lapse
            if prey.hung >= HANG or self.hung >= 1.5 * HANG and prey.hung >= 2.:        # 镜头一转，同一只就像换了一只，又从头等：加起来也有个数。用完了，后面的每只还等两秒
                self._waive(prey.head)
                return self._spare(prey, t)
        self._go(way)
        return False

    def _put_off(self, prey, t):
        """到了跟前还是太高，等过了：先放下，去打别的，走以前再看它一眼（_once_more）。看过第二眼的、连名牌都没见过的，就放过它。"""
        head = prey.head
        if REAR and head is None and self.peeks < 2 and t - self.glanced[0] >= HANG + HOVER_AGAIN + REAR and self._lock(t, "它飞得太高，先放下，走以前再看一眼"):           # 名牌一眼没见过，只看得到星：一样记着方向，退两步就看得到了
            self._waive(None)
            self.freed_at, prey.over, self.peeks = t, True, self.peeks + 1
            self.later.append(self.aloft_at[1])
            self._go(None)
            return False
        if head is None or head.again or t - self.glanced[0] < HANG + HOVER_AGAIN + REAR:
            if head is None or not (head.waived or t - self.glanced[0] < HANG + HOVER_AGAIN + REAR):
                self._waive(head)
            return self._spare(prey, t)
        if self._lock(t, "它飞得太高，先放下，走以前再看一眼"):
            self._waive(head)
            self.freed_at, prey.over, head.again, head.wait, head.soared = t, True, True, math.inf, t
            self.aloft_at = t, self.heads.pan + _side(prey.x)            # 名牌常常出了画面、过几秒就忘了：记着方向，让锁定帮忙找的时候别又锁回它
            self.later.append(self.aloft_at[1])
            self._note(later=[round(prey.x), round(prey.y)])
            self.later = self.later[-1:] if self.lofty > 2 else self.later          # 镜头一转，同一只就像换了一只，又从头等：放下过三回，后面的都只等一小会儿，走以前也只再看最近的那一只
        self._go(None)
        return False

    def _once_more(self, t):
        """要走了，刚才嫌太高、先放下的，转过去再看一眼：降下来了就打。每一只只看这一回。返回转没转。"""
        if self.peace or self.chased():
            return False
        self.later = self.later or self._left_high()
        if not self.later:
            return False
        way = self.later.pop(min(range(len(self.later)), key=lambda k: _apart(self.later[k], self.heads.pan)))
        self.glanced, self.aloft_at, off = (t, self.tally.kills), (-math.inf, 0.), (way - self.heads.pan + 180) % 360 - 180
        for head in self.heads.all:
            head.wait = t if head.wait == math.inf and _apart(head.way, way) < 45. else head.wait
        if abs(off) > 8:
            self._turn(off)
        self.rear = (self.port.now(), self.port.now() + REAR)
        if self.search is not None:
            self.search.spun = self.rear[1]
        self._note(again=round(off))
        if self._trace:
            self._trace.mode = "high"
        return True

    def _left_high(self):
        """只数没够，高处又看清过、没倒下、也没放过的，最近看到的那只在哪个方向。一处只为这个再看两眼。
        血条说倒了几只、左边的掉落却没那么多，也算没够：往上飞出画面的，会当成倒了。"""
        got = self.purse.count - self.coins
        fake = 0 < got < self.tally.kills - self.even
        some = [head for head in self.skied if (fake or not head.fell) and not (head.waived or head.again or head.out or head.rare)]
        self.skied = []
        if not (REAR and some and self.count and (fake or not self._enough()) and self.peeks < 2):
            return []
        self.peeks += 1
        return [some[-1].way]

    def _rush(self, side, metres, t):
        """离得远，闪着跑过去：那边没有坎也没有水、旁边没有来历不明的，隔 RUSH_S 闪一下，留一格躲招。
        还要等着看有没有特殊奇波、照平常走过去也正好赶得上的，不闪：跑早了也是在跟前干等，离没看清的还更近。"""
        left, last = self.reader.hud.value("dodge"), self.fingers.last.get("dodge", -math.inf)
        wait = 0. if self.battling else SETTLE - self.lookout.clear_for(t)
        if (metres >= (DASH_ON if self.battling else DASH_M) and not (self.arms and self.arms.reach(self.brain.active)) and left is not None and left > SPARED and t - last >= RUSH_S and metres / RUN > wait and self.clear is not None
                and not self._strangers(t) and not self.chased() and self.clear(side, min(metres, DASH_TO))):
            self.fingers.take(Intent("dodge", "离得远，闪着跑过去"), t)

    def _onward(self, t):
        """刚打倒一只，正前方有没有另一只早就看清了的（名字认出来过，上面看够了几眼没有 SPECIAL）：有就先往前走，不站着等锁定换过去。只管走，挥不挥照旧等锁上、等看清。"""
        gone = self.heads.fallen, self.prey and self.prey.head
        return ONWARD and self.heads.free and not self.peace and any(
            self._vetted(head) and self.heads.mine(head) and head.size < NIGH and abs(_side(head.x)) < 20 and not any(head is one for one in gone) for head in self.heads.here(t)
        ) and self._open(0., 3., t)

    def _recall(self, t):
        """眼前没有了，刚才别的方向还看清过一只、没打：在哪个方向（往右转多少度）。没有是 None。人走动过，方向会差一些，转过去还是从那一面起一圈一圈地找。"""
        some = [head for head in self.heads.all if t - head.seen < RECALL_S and self._vetted(head) and self.heads.mine(head) and not head.out and not head.waived
                and not self.heads.extra(head) and t >= head.wait] if ONWARD and self.heads.free and not self.peace else ()
        ways = [(head.way - self.heads.pan + 180) % 360 - 180 for head in some]
        return min((way for way in ways if abs(way) > 30), key=abs, default=None)

    def _walk(self, prey, t):
        """朝它走。离得远、那边没有坎也没有水、旁边又没有来历不明的，闪着跑（_rush）：先闪一下再跑，一样是 1.6 秒，走得出 11.8 米，不闪只有 5.8 米，锁也不会断。"""
        self._say("正在走过去")
        guess = self._guess(prey, t)
        if prey.held and guess and self._askew(_side(prey.x), guess[1], t):
            return self._go(None)
        self._advance(_side(prey.x), guess[1] if guess else BLIND_M, t)
        if self.nearer[1] == t and t - self.rounding < 1.:         # 绕着走，剩下的路在变短：算在变近
            prey.grown = t
        if RUSH_S < math.inf:
            if guess and prey.held and not prey.high and not (prey.vague and guess[1] < DASH_M + UPCLOSE):               # 飞得高的不闪：一闪四米多，会闪到它底下去
                self._rush(_side(prey.x), guess[1], t)
        elif (guess and guess[1] >= DASH_M and prey.held and not prey.high and not prey.dashed and self.clear is not None and self.reader.hud.value("dodge") == 3
                and not self._strangers(t) and self.clear(_side(prey.x), min(guess[1], DASH_TO))):          # 飞得高的不闪：一闪四米多，会闪到它底下去
            self.fingers.take(Intent("dodge", "离得远，先闪一下再跑"), t)
            prey.dashed = self.fingers.next is not None and self.fingers.next[1].action == "dodge"

    def _short(self, prey, head, t):
        """它那块名牌还小，离得远，刀够不着：再走近些，别对着空气挥。走近过几回的也看（以前只有头一回看）。
        看不到名牌的、个子高的、名牌快出画面上边的、旁边有不该打的、前面走不过去的、已经为这个多走满了的，都不管，照旧挥。"""
        if not NIGH or head is None or t - head.seen > .5 or prey.tall >= TALL or prey.shoot or self._mixed(t):
            return False
        if head.size >= NIGH:
            prey.big_at = t
            return False
        if prey.near and t - prey.big_at < .4 or prey.crept >= NIGH_S or head.y < EAVES / 2 and not (UPCLOSE < math.inf and (guess := self._guess(prey, t)) and guess[1] > UPCLOSE):          # 名牌的大小是一档一档认的，在两档中间来回跳一眼不算它退开了
            return False
        return self.clear is None or self.clear(_side(prey.x), 1.5) is not False

    def _because(self, why):
        """到了跟前，挥没挥、为什么没挥，记一笔，以后照着改。一直是一个样的只记一次。"""
        prey, t = self.prey, self.seen_t
        if prey is None or prey.why == why:
            return
        prey.why, guess = why, self._guess(prey, t)
        self._note(who=prey.head and (prey.head.named or prey.head.name), reach=round(prey.gap), up=guess and round(guess[0], 1), ahead=guess and round(guess[1], 1), walked=prey.went and round(t - prey.went, 1),
                   rounds=prey.rounds, swing=not why, why=why)

    def _stalk(self, star, t, ready, head=None):
        """锁着一只没招惹过的。名字对得上才走过去；认不出就走近一点再认，还认不出、对不上就解开，不碰它。返回够不够得着。"""
        held, prey = head is None, self.prey
        mine = next((row for row in self.tally.rows if row.lone == t), None)        # 早就顶着血条的，血条高出了画面、被特效盖住了：只剩星，是谁早就知道
        locked = prey if prey is not None and prey.held else None          # 上一眼锁着的
        hole = prey is not None and held and prey.held and t - prey.seen > DIZZY and not prey.dark and self._struck(prey)
        # 头一回，或者锁到另一只身上去了。星没灭过、没跳走，就还是它：头上换了一块名牌，是旁边那只的挪了过来。照着名牌走、半路锁上的，那块名牌要正好离星最近才是它
        if (prey is None or hole or math.dist((prey.x, prey.y), star) > 160 + 900 * min(1., t - prey.seen)
                or held and (self.hop or prey.row is not None and prey.row is not mine if prey.held else next(iter(self.heads.under(star, t)), None) is not prey.head)):
            if hole:                        # 挥过一刀，中间有一阵没在看：那一阵里它可能倒了、换了一只，当成刚锁上的，名字从头认
                self.heads.again(t)
            if self.hop and prey and prey.head and prey.head.seen < self.heads.at:         # 原来那只的名牌已经不在了，别又当成新锁上的这只的
                self.heads.drop(prey.head, t)
            prey = self.prey = _Prey(*star, t, min((row.born for row in self.tally.rows if t - row.held_at <= .4), default=t), held, since=t)         # 血条有一眼没认出来的不是新来的
            prey.head, prey.near, prey.swings, prey.hopped = mine and mine.head, mine is not None and self.near, self.fingers.count, t - self.heads.jumped_at < 1.5
        elif held and not prey.held:        # 照名牌走着走着锁上了
            prey.held, prey.since = True, t
            self._note(lock=star, held=held)
        prey.row = prey.row or mine
        if held and self.heads.free and self.unlit > BLOTTED and (prey is locked or mine or hole):          # 灭了一阵、或者有一阵没看到，又在差不多的地方亮着：眼前的名牌都从头看、从头认，血条露出来的由那边从头看
            prey.lost, prey.sought, prey.backing, prey.puzzled, prey.puzzled_at = t, prey.sought or t, None, 0., t
            self.heads.again(t)
            for one in self.heads.fresh(t):
                one.clean = 0
            self._note(lost=[round(star[0]), round(star[1])], dark=round(self.unlit, 2))
        elif prey.lost and held and ANEW_S < math.inf and t - prey.lost >= ANEW_S and SWIFT_AIM and HASTE and self.scouted and self.free and not self.peace and not self._wary() and (self.pet or self._on_us(t)):
            old, prey = prey, _Prey(*star, t, t, held, since=t)
            prey.hung, prey.rounds, self.prey = old.hung, old.rounds, prey          # 来路看清了、旁边都是普通的：不管现在锁的是谁，当成刚锁上的一只接着打。以前要认回名字，看不到名牌就左右绕五秒、解开重找，山洞里对着墙站了二十秒（20261229_200547 第 7 场）
            prey.swings = self.fingers.count
            self._note(anew=[round(star[0]), round(star[1])])
        named = prey.head is not None and prey.head.ours and not prey.lost
        gone = named and held and prey.head.name in self.heads.high and prey.head.seen < self.heads.at         # 名字早认清了，自己的名牌高出了画面：这时候星上方的名牌都是别人的
        under = [head] if head else [] if gone else self.heads.under(star, t, unread=not named)
        if held and prey.head is None and prey.backing is not None and t - prey.backing <= BESIDE_S and not self.scouted:          # 往后退了才露出来的：旁边那只的别认到它头上
            under = [one for one in under if self._its_own(one, star)]
        head = under[0] if under else None
        flash = self.heads.flagged[0]
        if flash > prey.asked:              # 看到过一眼 SPECIAL，后来又说没有：可能就是这一只，让什么挡住了
            prey.looked, prey.asked = False, flash
        if prey.lost and head is not None and head.clean >= GLANCES[1] and (self.heads.names is None or head.read_at >= prey.lost):          # 又看到它的名牌了，上面看够了、名字也重新认过：从头一刀数起
            prey.lost = prey.sought = 0.
            prey.swings, prey.opened = self.fingers.count, math.inf
        prey.looked &= not prey.lost
        prey.looked |= not prey.lost and head is not None and (not self.heads.free or self.heads.names is None or (head.yes > 1 or head.tries >= 5 and (self.struck_at is None or prey.vouched is head and not head.hinted)) and head.read_at > flash and prey.odd is not head) or bool(self.heads.high) and not self.heads.free and any(abs(_middle(foe) - star[0]) <= 220 and 20 <= star[1] - foe.box[1] <= 480 for foe in self.foes or ())
        if prey.looked and self.struck_at is None and head is not None and head.yes <= 1 and head.tries >= 5:          # 动手以前就放行过的这一块，星灭过、重新看够几眼没有 SPECIAL 的，照旧放行
            prey.vouched = head
        if prey.blink and head is not None and prey.head is not None and self._struck(prey):         # 也可能它倒了，锁定自己挪到了旁边那只身上，镜头跟着转过去，星又停在老地方：名字从头认。名牌在画面外面的没法再认，星灭得不够久就还是它
            self.heads.again(t, *() if self._mixed(t) else (prey.head,))
        prey.left -= min(.5, t - prey.seen) * PACE * ({"forward": 1, "back": -1}.get(self.leg[0], 0) if self.leg else 0)
        prey.x, prey.y, prey.seen, prey.blink, prey.dark = *star, t, False, 0.
        if prey.over:
            if not self._freed() or t - self._pressed() > PRESS + .3:          # 说是解开的那一下，星过了这么久还亮着：其实是锁上了（本来谁都没锁着），再按才是解开。以前就这么一直站着等，一场白站一分多钟
                self._unlock(t, much=.5 if self.heads.extra(prey.head) else 1.)
            return False
        if HASTE and self.exact and held and head is None and prey.head is None and not mine and not self.peace and t - prey.since > SHY_S and self._enough() and not (self.scouted and self._looms(prey) or self._on_us(t)) and not self._sounds(prey, t) and self._lock(t, "只数够了，锁着的这只看不清是谁，不去追"):          # 12-29 实机第 7 场：早打够了，锁定自己跳到坡下一只身上，左右绕着看了二十三秒
            self.freed_at, prey.over = t, True
            self._go(None)
            return False
        if prey.sounded is not None and t < prey.sound_by + PRESS and head is None and self.scouted and not self.led and not prey.over:           # 站着隔空打它，不跟着走：跟过去的那回左右绕了二十三秒。到了时候还没放（有凭据说它正在打我们）的，照平常打，不在原地干站
            self.step, self.near, prey.near = None, False, False
            self._sic(prey, t)
            self._go(None)
            return False
        if head is not None:
            prey.head, prey.born, prey.capped, prey.beside = head, min(prey.born, head.born), t, not self._its_own(head, star)
            gap = self._gap(star, head)
            prey.back = (prey.back or t) if gap < .95 * min(prey.gap, self._reach(prey)) and self._mixed(t) and prey.left == math.inf else None
            if gap > 1.06 * prey.gap:
                prey.gap, prey.grown = gap, t
            elif prey.back and t - prey.back > .5:      # 它退开了，不是原地蹦了一下：旁边有不该打的，够不着就别挥，重新走过去
                prey.gap, prey.near, prey.went, prey.grown, prey.push, prey.back = gap, False, t, t, t + CLOSER, None
        if self._amiss(star, under, mine, t):
            if self._lock(t, "锁到别的身上去了，换回看得见名牌的那只", AMISS_S):
                self.amisses, self.freed_at, prey.over, self.hailed = self.amisses + 1, t, True, (-math.inf, None)
                self._note(amiss=[round(star[0]), round(star[1])])
            self._go(None)                  # 还按不了的，这一会儿也不挥：别把那只惹过来
            return False
        self.step, self.near = None, False
        extra = self.heads.extra(prey.head)             # 单子外的：小怪正好挡在跟前、一挥就到的，顺手打了；精英不碰
        out = prey.head is not None and (prey.head.out or extra and (prey.head.named in self.heads.names.big or not prey.near and prey.gap < self._reach(prey) and not self._handy(prey, t)))
        known = ready and held and not out and not self._strangers(t) and prey.gap < self._reach(prey) and (         # 旁边只有要打的，这一只又认清过（还没看到名牌的，是照着名牌走过来的）：镜头还在转、名字在重认，照样走着
            self.heads.free or prey.head.was if prey.head else self.leg is not None and self.leg[0] == "forward")
        if held and star[1] < self._sky() and t - self.freed_at < HANG / 2 and self._swap(prey, t):          # 刚换过，锁定又回到天上那只身上：不用再等一秒
            return False
        if held and not out and self._planted(star, t):
            self.near = True
            self._stand(t, _side(star[0]), prey.head is not None and t - prey.head.seen < .5 and prey.head.size < HUG and not prey.shoot)
            return True
        if self.led and held:               # 镜头还在转，头上是哪一块名牌说不准
            if SWIFT_AIM and HASTE and self.scouted and not self._amiss(star, under, mine, t):          # 来路看清了的：不管锁的是哪一只，都是普通的，先让自己的奇波打起来（20261229_182142 第 13 场，星亮了一秒多才挥第一刀）
                self._sic(prey, t)
            self._go("forward" if known and abs(_side(star[0])) < 25 and star[1] >= self._sky() else None)
            return False
        tall = prey.tall = max(self.tall.values(), default=0.) if mine and not prey.head and not self.heads.free else self.tall.get(prey.head.name if prey.head else "", 0.)
        hangs = HANGS * max(1., head.size if head is not None else 1.)
        if head is not None and held and tall < TALL and gap - hangs >= 15 and not (prey.fars and prey.fars[-1][0] >= head.seen):
            prey.fars.append((head.seen, _depth(self.tall.get(head.name, TYPICAL), gap - hangs, star[1], self.lean)))
        if head is not None and held and 0. < tall < TALL and gap < .85 * (hangs + 960 * tall / PLATE_M):          # 隔得这么近，它得在三十米外，名牌早看不到了：星在别的一只身上，那只的名牌挂得高、出了画面
            prey.odd, prey.looked = head, prey.looked and not self.heads.free         # 那它自己的名牌还没看过
        if tall >= TALL and (head is not None or mine):         # 头会低下去喝水，名牌跟着低，那不是走远了
            prey.left = min(prey.left, 960 * tall / max(1., star[1] - (head.y if head is not None else mine.y - 20)) - CLOSE_M)
        ours = self.heads.mine(prey.head) if prey.looked or not self.heads.free else None           # 不挑种类，也要先看过一眼名牌：上面写没写 SPECIAL、叫什么。打起来以后图标不显示，只剩这个
        if mine:
            ours = None if _murky(mine) or self._blind(mine) else not mine.skip
        ours = None if ours and prey.lost else ours
        if ours and not out:                # 放过了的，找的时候又锁到它，不算找到了：接着找完那一圈
            self.foe_at, self.search, self.empty = t, None, False
        prey.shoot = False
        told = held and tall < TALL and not out and (mine or prey.head and (ours or known or prey.lost) or self.heads.free and not prey.head)
        prey.vague = prey.vague if told else None           # 这一眼没量它高不高（半路认出是单子外的）：上一眼说的不作数，别还朝它走
        was, high = prey.high, told and self._aloft(prey, t)
        prey.soar = (prey.soar or t) if high and self._surely(prey, t) else None
        self.flown = bool(prey.soar and t - prey.soar >= .5) or self.flown and not (was and not high)
        if was and not high:                # 降下来了：重新走过去
            prey.near, prey.went, prey.rounds = False, None, 0
        if prey.soar and t - prey.soar >= SOARS and self._swap(prey, t):
            return False
        prey.alien = prey.alien + 1 if held and not mine and self._outside(prey, t) and not (prey.head is None and self._on_us(t)) else 0
        if prey.alien > 2:
            return self._shun(prey, t)
        if held and (guess := self._guess(prey, t)):
            self.last_far = t, min(15., max(1., guess[1])), _side(prey.x)
            self.fars.append((t, self.last_far[1], self.heads.pan + self.last_far[2]))
        if (ours or ours is None and self.scouted) and not (extra or out):          # 还没认清是谁的，_sic 里另有规矩
            self._sic(prey, t)
        if UPCLOSE < math.inf and held and not (high or mine or out) and self._barred(prey, t):
            return False
        if high and extra:                  # 单子外的又飞得高：不等它
            return self._spare(prey, t)
        if UPCLOSE < math.inf and held and prey.vague and not (high or mine or prey.shoot):         # 看着高、还没到跟前：走过去，一下都不挥
            prey.near, prey.went = False, prey.went or t
            if ready:
                self._walk(prey, t)
            else:
                self._go(None)
            return False
        if high and (prey.near or self._hard_by(prey, t)):
            if FAR_UP and not mine and self._from_afar(prey, t):
                return False
            return self._beneath(prey, t)
        if head is not None or any(_over(star, one.x, one.y) for one in (*([prey.head] if prey.head in self.heads.fresh(t) else ()), *(row for row in self.tally.rows if row.seen == t > row.lone and not row.skip))):
            prey.topped = t
        elif ours and 0. < tall < TALL and not self.heads.free:         # 矮的（查得到多高的）挨得再近，名牌、血条也就在它头上：看不到，是被什么盖住了，或者星早就在别人身上。等它露出来再打，两秒还不露就不认它了
            if (hidden := t - max(prey.since, prey.topped)) > PEEK:
                self.tally.away, self.prey = t, None
            self._go(self._peek(star, hidden) if ready and hidden > .6 else self.leg and self.leg[0])
            return False
        clash = next((one for one in under if not self.heads.mine(one)), None) if ours and not mine else None
        if ours and head is not None and 0. < tall < TALL and abs(head.x - star[0]) > 45:          # 矮的名牌正对着星（真记录里九成偏开不到三十像素）。偏得多、旁边又有别人的：可能是它的，它个子高，头伸在一边
            clash = clash or next((one for one in self.heads.fresh(t) if one.ours is False and abs(one.x - star[0]) <= 220 and 20 <= star[1] - one.y <= 480), None)
        clash = clash or (head if head is not None and prey.odd is head and self._strangers(t) else None)
        ours = None if clash else ours      # 两块名牌叠在一起，锁的是哪一只说不准
        # 字怎么都认不清，可照资料这附近只有要打的，也没认出过别的：和血条一样，算要打的。认出过「异」「闪」「彩」的多半是特殊奇波；后来又认清了是别的种类的，听后来的
        only = self.alone and prey.looked and not clash and not self.heads.lurking(t) and not any(one.ours is False for one in self.heads.fresh(t)) and not (prey.head and prey.head.hinted) and not self.heads.vague(prey.head)
        prey.let = only and (prey.let or ours is None and held and self._baffled(prey.head or prey))
        ours = True if ours is None and (prey.let or not clash and (self._unnamed(prey, head, t) or self._at_us(prey, head, mine, t))) else ours
        mixed = self._mixed(t)
        rival = any(foe.locked and self.tally.skipped(foe) for foe in self.reader.hud.foes or ())       # 一只不该打的也顶着血条在这颗星上方：锁的可能是它
        one = prey if prey.lost else prey.head or prey
        if prey.lost and t - prey.sought > PEEK and self._lock(t, "星灭过，看不到现在锁的是谁，解开重新找"):          # 多半是名牌让树枝挡着：绕着看过、退过了还看不到，不赖在这里，也不记它的仇
            self.freed_at, prey.over = t, True
            self._go(None)
            return False
        if ours is False or not ours and not prey.lost and self._baffled(one) or prey.rounds > (1 if self.beyond else ROUNDS) or out:
            return self._spare(prey, t)
        if not ours:
            self._say("正在认这是哪种奇波")
            if held and head is None and star[1] < self._sky() and prey.backing and t - prey.backing > BACK_S:         # 退了这么远还看不到名牌：飞在天上，反正也够不着
                return self._spare(prey, t)
            if head is None and not prey.lost and not mine and self._remote(prey, t):
                self._go("forward" if ready and (self.clear is None or self.clear(_side(star[0]), 3.) is not False) else None)
                return False
            above = ((self.scouted or KEEP_ON and self._looms(prey)) and not (mine and mine.hp < HURT_HP) and head is None and (self._looms(prey) or bool(self._on_us(t))) and (self.clear is None or self.clear(180., 3.) is not False)
                     or prey.lost and (tall >= TALL or mine and mine.y < EAVES))            # 个子高的、血条贴着画面上边的：看不到是因为站得太近
            if held and ready and (self.heads.high and not self.heads.free or star[1] < self._sky() or above) and (head is None or head.y < EAVES) and t - prey.since > .5 and t - (prey.backing or t) <= BACK_S:
                prey.stood = prey.stood or self.spot and self.spot()
                prey.backing, prey.near, prey.went = prey.backing or t, False, None         # 名牌可能在画面外面：锁着退几步，镜头照旧对着它，看得到的就多了。认清了再走回来
                self._go("back")
                return False
            if known and head is not None and not clash:         # 认清过、转了镜头从头再认的，名牌又看得到：接着走，等认清了才挥
                self._walk(prey, t)
                return False
            step = ready and self._closer(one, t)
            if ready and held and head is None and (not mine or prey.lost) and one.puzzled > .6:           # 只看得到一颗星。已经站在跟前的，往前顶没用，左右绕
                self._go(self._peek((star[0], UNDERFOOT + self.sunk + 1.) if prey.lost and prey.near else star, one.puzzled - .6))
            elif step and clash:            # 往旁边挪一步，近的那只（名牌高）在画面上挪得多，就错开了
                self._go("right" if (clash.x < prey.head.x) == (clash.y < prey.head.y) else "left")
            else:
                self._go("forward" if step and prey.gap < self._reach(prey) else None)
            return False
        risky = None if held else self._beside(head, t)
        missing = not held and head.seen < self.heads.at and t - head.seen > BLINK           # 照名牌打的，又看过一眼、名牌已经不在了：多半一下就倒了。没锁着谁，再挥就落到旁边最近的那只身上
        if missing and (prey.near or risky is not None):
            self.near = prey.near
            self._go(None)
            self._because("名牌不见了")
            return False
        prey.near &= not rival and (held or not mixed and risky is None)          # 没锁上、照名牌走的，旁边一来别的种类就别挥了
        if prey.near and self.peel > -math.inf and not (t < self.peel and self._veiled(t)):          # 往后退着看名牌，退完了：退了多久，再走回去多久，不能在这里空挥
            prey.near, prey.push, self.peel = False, t + min(SIDLE, max(0., t - self.peel + SIDLE)), -math.inf
        if (prey.near and self.fingers.count - prey.swings >= SWINGS * (2 if tall >= TALL or prey.shoot else 1)       # 挥了几下，星还在、血条也没冒出来：没够着。个子高的，血条冒出来也在画面外面，多挥两下再说
                and (mixed or not held or self.chased() or self._blinked(prey) or t - prey.opened >= SHOWS)):         # 打着了也要一秒左右才看得出来，那以前接着挥。旁边有不该打的（单子外的精英也算）、没看到锁着它的、星灭过的，照旧挥两下就走近
            prey.near, prey.push, prey.rounds, prey.crept = False, t + CLOSER, prey.rounds + 1, min(prey.crept, NIGH_S - 1.)
            if held and prey.rounds >= 2 and self.free and self._skirt(t, "没血条的老打不着"):
                return False
            prey.cap = CAP_SURE if (guess := self._guess(prey, t)) and guess[0] > CAP_SURE else prey.cap          # 在够不够得着说不准的高度上挥空了：它不降下来就不再挥
        if prey.near and ready and self._short(prey, head, t):          # 正打着，它退远了
            prey.near = False
        if not prey.near:
            if not ready:                   # 血量、小地图还没看清，先别过去。站着等的时候不算在走
                prey.went, prey.grown = prey.went and t, t
                self._go(None)
                return False
            if prey.went is None:           # 刚认清，正要走过去。先前退过几步的，隔开多少从现在量起
                prey.went, prey.gap = t, prey.gap if head is None else gap
            above = held and (mine or head is None and self.heads.high)         # 名牌已经到画面外面去了：认清以后一直锁着它，不用再认
            if t < prey.around:
                self._go("left" if prey.rounds % 2 else "right")
                return False
            still = t - max(prey.grown, prey.went)          # 多久没变近了。个子高的老低着头，算出来的还远，其实已经顶着它了；抬一次头要两三秒，等久一点
            far = prey.left > 0 and still <= 2.5 * DULL if prey.left < math.inf else still <= DULL and t - prey.went < WALK
            if t < prey.push or not prey.shoot and not prey.rounds and prey.gap < self._reach(prey) and far:
                self._walk(prey, t)
                return False
            if (UPCLOSE < math.inf and held and not mine and tall < TALL and not prey.shoot and (guess := self._guess(prey, t)) and guess[1] > UPCLOSE + 1. and not (self._escorted() and guess[1] <= SIC_M)
                    and self.clear is not None and self.clear(_side(prey.x), 3.) is False):          # 前面有坎、有水，走不动了，量着还隔四米半以上：挥了也是空的
                return self._put_off(prey, t)
            if risky is not None:           # 往离精英远的那边绕几步，再重新锁它一次：看得到锁着它，就不怕打到精英了
                return self._dodge(head, risky, t)
            if not held and mixed:          # 走近些再锁一次，要打的就成了最近的
                head.asked, prey.push, prey.rounds = 1, t + CLOSER, prey.rounds + 1
                self._go(None)
                return False
            if held and (mixed or self._hemmed(t)) and (rival or not above and prey.gap < self._reach(prey) * (1 if self._between(prey, t) else .8)):         # 还远着就走不动了，多半是不该打的那只挡在中间：横着绕几步，不能对着它挥
                prey.around, prey.push, prey.rounds = t + SIDLE, t + SIDLE + DULL, prey.rounds + 1
                return False
            if mixed and not prey.sure and not above:       # 旁边有不该打的：一路走来几块名牌可能认串了，出手前再认一遍
                prey.sure = True
                self.heads.again(t)
            if self._unsure(t) or self.foes is None and t - prey.since < SETTLE:         # 星刚换到它身上，又看不清跟前有没有血条：脚边可能是一只自己冲上来的
                on = LOOK_ON and not self.peace and self.foes is not None and head is not None and head.size < NIGH and abs(_side(star[0])) < 25 and self._open(_side(star[0]), 2., t)
                self._go("forward" if on else None)         # 旁边只有要打的、还隔得远：名字边走边认
                return False
            if high:
                return self._beneath(prey, t)
            if self._short(prey, head, t):
                prey.crept += self.lapse if self.free else 0.          # 还在看有没有特殊奇波的时候，本来就不能挥，走着不算多走
                self._walk(prey, t)
                return False
            prey.near, prey.swings, prey.opened, prey.why = True, self.fingers.count, math.inf, None
        self.near = True
        self._stand(t, _side(star[0]), head is not None and head.size < HUG and not prey.shoot)
        if prey.back or self._unsure(t):
            self._because("它退开了" if prey.back else "旁边还有名字没认清的")
            return False
        if missing:
            self._because("名牌不见了")
            return False
        return True

    def _amiss(self, star, under, mine, t):
        """按「锁定它」，游戏自己挑，偏得多的时候会挑到别的：星底下没有名牌（那只在十几米外，或者是蛙、花那样不在单子上的），单子上的名牌却好端端在画面别处。接连三眼都这样就是锁错了。
        以前跟着星走开，那只就漏了（20261229_171455 第 11 处、20261229_162557 第 12 处）。星贴着画面上边的不算：那是飞得高、名牌在画面外面。
        带着自己的奇波的不看这个：锁着谁都是隔空两下的事，打出血条来、圆标对不上了再换（_outsider）；先换来换去反倒慢（20261229_183808 第 5 场，换两回白花五秒）。"""
        prey = self.prey
        if not (HASTE and self.scouted) or self.pet or under or mine is not None or prey.over or not prey.held or prey.row is not None or star[1] < self._sky() or self.amisses >= AMISSES:
            return False
        if self.heads.at <= prey.amiss_at:
            return prey.amiss >= 3 and t - prey.since >= .3
        lone = [one for one in self.heads.all if one.seen >= self.heads.at and self.heads.mine(one) and not (one.out or one.waived or one.fell or one.rare) and abs(one.x - star[0]) > AMISS_PX]
        prey.amiss, prey.amiss_at = prey.amiss + 1 if lone else 0, self.heads.at
        if prey.amiss < 3 or t - prey.since < .3:
            return False
        for one in lone:
            one.amiss = True
        return True

    def _outsider(self, ours, heads, t):
        """锁着的这只血条露出来了、圆标一直对不上单子，单子上的名牌又好端端在眼前：解开，去打单子上的。返回换没换。"""
        foe = next((foe for foe in ours if foe.locked), None)
        if not (HASTE and self.scouted and self.pet) or foe is None or not self.tally.extra(foe) or self.amisses >= AMISSES or t - self._pressed() < AMISS_S:
            return False
        near = [head for head in heads if self.heads.mine(head) and head.seen >= self.heads.at and not (head.out or head.waived or head.fell or head.rare or self.heads.extra(head)) and abs(head.x - _middle(foe)) > AMISS_PX / 2]
        if not near or not self._lock(t, "锁着的这只不在单子上，先去打单子上的", AMISS_S):
            return False
        for one in near:
            one.amiss = True
        self.amisses, self.freed_at, self.hailed, self.near = self.amisses + 1, t, (-math.inf, None), False
        self._note(outsider=[round(_middle(foe)), round(foe.box[1])])
        self._go(None)
        return True

    def _beside(self, head, t):
        """没看到锁着谁、照名牌打的时候，刀由游戏自己挑一只近的。单子外的精英有没有比它还近的、差不多近又更靠正中的，或者正顶着血条追着人：有就返回它在画面上哪里横，没有是 None；不知道在哪边的，返回要打的这只在哪。
        名牌越近越高，八米上下差一米约十来个像素。可精英的名牌本来就挂得高，站在后面几米看着也比前面的高：先都换算成身子在哪一行，再比。"""
        level = lambda one: one.y + HANGS * max(1., one.size) + 960 * self.tall.get(one.named or one.name, TYPICAL) / NEAR_M
        for one in self.heads.all:
            if (one is not head and t - one.seen <= 2. and self.heads.extra(one) and one.named in self.heads.names.big
                    and ((off := level(one) - level(head)) < 0. or off <= ABREAST and abs(one.x - 960) <= abs(head.x - 960))):
                return one.x
        return max(self.tally.shunned(t), key=lambda row: row.seen).x if self.chased() and self.tally.shunned(t) else head.x if self.chased() else None

    def _dodge(self, head, x, t):
        """单子外的精英在 x 那一边，没锁着就挥会打到它：往另一边绕几步，刚认出过星的从头再锁一次（按两下，星还是认不出来就等于没锁），没有的走近些再看。绕了几回还不行，先放下，回头再来一次；再不行就不去了。"""
        head.dodged, self.near = head.dodged + 1, False
        self._go(None)
        if head.dodged <= DODGES:
            way = "left" if x > head.x or x == head.x and head.dodged % 2 else "right"
            self.sidle = t + SIDLE, way
            if t - self.mark[1] < RELOCK:       # 刚才认得出星（锁错了、解开过）：再锁一次有用。一直没认出过的，再按也不知道锁的是谁，只会让镜头转到精英那边去
                head.asked = 0
            elif self.prey is not None:
                self.prey.push = t + SIDLE + CLOSER
            return False
        head.dodged, head.asked, head.balked, self.balks, self.prey = 0, 0, head.balked + 1, self.balks + 1, None
        if head.balked > 1 or self.balks > BALKS:
            head.out, self.balked = True, self.balked + 1           # 不算「够不着」的：那个满三回，整处就不打了
        else:
            head.wait = t + PUT_OFF
        self._note(balked=[round(head.x), round(head.y)], out=head.out)
        return False

    def _blinked(self, prey):
        """头一刀以后星灭过没有，哪怕只有一眼：可能是刀光，也可能是它倒了、锁定换到了旁边一只身上。"""
        return self.lit_at >= prey.opened - .3

    def _handy(self, prey, t):
        """单子外的小怪，锁上了、就在跟前几米：顺手打掉。刚认出是谁、还没量过多远的，名牌不小就先当在跟前，再看一眼：以前当场解开，解开又锁回它，来回十几秒（12-29 实机第 3 场，三回）。"""
        if HANDY_M <= 0. or not prey.held:
            return False
        guess = self._guess(prey, t)
        return guess[1] <= HANDY_M if guess is not None else prey.head is not None and prey.head.size >= HANDY_SIZE

    def _planted(self, star, t):
        """已经站在跟前打着它了，它一蹦、人一扑，镜头跟着挪一两度：头一刀以后星一眼没灭过、没跳走，中间也没漏看，就还是它，接着打。以前当成「镜头在转、说不准是谁」，下一刀白等小半秒（真记录里两下隔 0.7 到 0.8 秒的多半是它）。
        只管头一刀以后看不看得出打着没有的那一会儿；挑种类的，挪得多了照旧停手重新认名字；旁边有来历不明的、有一块没看清的、单子外的精英在旁边的，照旧停：星可能在它身上。"""
        prey = self.prey
        row = prey.row
        if not (self.led and prey.near and 0. <= t - prey.opened < SHOWS) or self.dark or self._blinked(prey) or self.lapse > .3 or self.chased():
            return False
        if self.hop or prey.lost or prey.high or prey.back or star[1] < self._sky() or t - self._pressed() <= LIT:
            return False
        if row is None and self._short(prey, prey.head, t):
            return False
        known = (prey.looked or not self.heads.free) and self.heads.mine(prey.head) if row is None else not (row.skip or _murky(row) or self._blind(row))
        return bool(known) and (self.heads.free or self.swing <= 5) and not (self._mixed(t) or self.heads.unread(t) or self._hiding(t))

    def _between(self, prey, t):
        """有没有一只不该打的比它离人还近：血条已经够得着了，或者名牌更高（越近的越高）。"""
        return (any(where(foe)[1] >= .8 * NEAR and self.tally.skipped(foe) for foe in self.reader.hud.foes or ())
                or prey.head is not None and any(not head.ours and head.y < prey.head.y for head in self.heads.fresh(t)))

    def _spare(self, prey, t):
        """不是单子上的、认不出名字、怎么都够不着：解开，不再管它。"""
        ours, up = prey.head and prey.head.ours, prey.head.y if prey.head and prey.capped == prey.seen else prey.y - 300
        extra = self.heads.extra(prey.head)
        self._note(spare=[round(prey.x), round(prey.y)], ours=ours, rounds=prey.rounds, high=prey.high, **{"extra": prey.head.named} if extra else {})
        if not extra:
            self._leave("够不着" if ours else "名字", (prey.x - 100, up, prey.x + 100, prey.y), ours is not None)
        if prey.rounds > 1 and not extra:
            self.beyond, self.swung = self.beyond + 1, 0.
        if max(self.beyond, self.lofty - 3 * (HOVER < math.inf)) > 2:        # 镜头一转，同一只就像换了一只，又从头去够：三回还是够不着，就都算了
            self._conclude()
            return False
        if prey.head is not None and prey.head.ours is not False:           # 认成别的种类的不记：也许认错了，过一会儿还会再认
            prey.head.out = True
        self.turn_at, prey.over = t + .4, True
        self._go(None)
        if prey.held:
            self._unlock(t, much=.5 if extra else 1.)
        else:
            self.prey = None
        return False

    def _hopped(self, star, t):
        """刚挥过刀，白星到别处去了：锁着的倒了，锁定会自己换一只，十几米外的也换。锁着的时候镜头跟着它，同一只的星只会慢慢挪，扑过去打也不会灭着挪这么远。"""
        prey = self.prey
        if prey is None or prey.over or not prey.held or not self._struck(prey):
            return False
        prey.blank = (t, prey.x, prey.y) if self.dark > .25 else prey.blank
        prey.dark = max(prey.dark, self.dark)
        prey.dark = max(prey.dark, DIZZY * _leapt(star, (prey.x, prey.y), t - prey.seen, prey.dark))
        # 灭了好几眼才回来，隔得又不远：过一两眼看名牌。星底下换成了另一块，它自己那块从星灭了以后再没看到过，也是换了一只
        if prey.dark < DIZZY and t - prey.blank[0] < .6 and prey.head is not None and prey.head.seen < self.heads.out_at and any(
                head is not prey.head and head.seen >= self.heads.out_at for head in self.heads.under(star, t)[:1]):
            prey.dark, (_, prey.x, prey.y) = DIZZY, prey.blank
        return prey.dark >= DIZZY

    def _vanished(self, t, hopped=False):
        """盯着的那只星不见了，或者到别处去了（hopped）。刚打过它、又没冒出血条，就是一下倒了。返回要不要再等一眼。"""
        prey = self.prey
        if prey.over or prey.row is not None:
            self.prey = None
            return False
        near = lambda foe: self.dark < DIZZY and math.dist(foe.star or (_middle(foe), prey.y), (prey.x, prey.y)) < 160
        lit = any(foe.locked and near(foe) and not ((row := self.tally.bar(foe)) and row.head and prey.head and row.head is not prey.head) for foe in self.foes or ())        # 认得出是旁边另一只的，不是它
        turned = not prey.held and prey.head is not None and any(row.head is prey.head and row.seen == t for row in self.tally.rows)         # 照着名牌打的（星认不出来），名牌就在原地换成了血条：是它自己，满着血也没倒
        if turned or lit or any((row.head is prey.head if row.head and prey.head else math.dist((row.x, row.y), (prey.x, prey.y - prey.gap)) < 160) and row.hp < 95 for row in self.tally.rows):
            self.prey = None                    # 挨了打还站着，顶着血条了。满着血的多半是旁边刚被惊动的，镜头一转就到了它的位置；星没断过、还在老地方的才是它。以后由血条那边数
            return False
        prey.blink = True
        if prey.held and prey.tall < TALL and prey.y < self._sky() and self.out is not None and not hopped:         # 会飞的飞出了画面上边：锁着往后退几步，镜头照旧对着它，又看得到了。退了还看不到，就放过它
            if self.dark > .25 and self._swap(prey, t):             # 眼前有低的，就不等它了
                return True
            if t - prey.seen <= YIELD:
                self.near = False
                self._go("back" if self.ready and (self.clear is None or self.clear(180., 3.)) else None)
                return True
            if self._pelts(prey, t):
                return True
            if not (prey.shot and self._struck(prey)):          # 隔着远打过它、退开了还看不到星：倒了
                self._waive(prey.head)
                if REAR and self._lock(t, "它飞出了画面，锁还挂着，解开"):          # 不解开，镜头一直让它拽着转，往哪边走全是错的（12-28 实机第二圈第 2 场，来回转了八秒）
                    self.freed_at, prey.over = t, True
                    if self.peeks < 2 and t - self.glanced[0] >= HANG + HOVER_AGAIN + REAR:
                        self.peeks += 1
                        self.later.append(self.heads.pan + _side(prey.x))
        dim = (self.dark if prey.held and not hopped and self.out is not None else t - prey.seen) < DIZZY
        if dim or self.heads.at < prey.seen + .3 and t - prey.seen < 1.:         # 名牌看得慢，要等看过那以后的画面，才知道还在不在
            on = dim and not hopped and self.ready and self.leg is not None and self.leg[0] == "forward" and self.fingers.last.get("attack", -math.inf) < prey.since and not self._strangers(t)
            self._go("forward" if on or self._onward(t) else None)         # 走着走着星闪了一眼，还没对它挥过刀，不会是倒了：不停脚
            return True
        still = prey.held and prey.head is not None and prey.head.seen >= prey.seen + .3 and prey.capped >= prey.seen - .3 and abs(prey.head.x - prey.x) < 200 and not (hopped and self.heads.high)          # 隔出老远的，是镜头一转，认到旁边那块上去了
        if still and self._struck(prey) and not hopped and t - prey.seen < 1.:          # 名牌还在：是锁定断了，还是正要换到下一只身上去，再等等看星在哪里亮起来
            self._go(None)
            return True
        self.prey, self.near = None, False
        if still:                               # 名牌还在，只是锁定断了。个子高的，星上方那块可能是后面那只的，星到别处去了就不信它
            if self._struck(prey):
                prey.head.born = t              # 刚挥过刀，名牌却还在：也可能是倒了一只、原地又来一只。当新来的，先等两秒，名字也从头认
                self.heads.again(t, *() if self._mixed(t) else (prey.head,))
        elif self._struck(prey) and (prey.y >= self._sky() or prey.shot):              # 会飞的飞到头顶，星在画面上边没了：是出了画面，不是倒了。那么高，刀也够不着
            self.tally.rows = [row for row in self.tally.rows if row.skip or abs(row.x - prey.x) > 160 or row.seen >= prey.since]         # 它的血条早先就认不出来了：别过一会儿又数一遍
            guess = prey.head is None and not prey.near and t - self.sic_at < 2.          # 隔着二十来米让奇波打、名牌一眼没见过的：多半是让坡、让树挡住了。真倒了，左边的掉落会补上
            if not self.heads.extra(prey.head) and not guess:
                self.tally.kills += 1
                self.tally.gone.append((t, 100., prey.x, prey.y - prey.gap))        # 也可能只是被刀光盖住了：顶着掉过血的血条冒出来，就改回来
                self.tally.remember(prey.head)
            self.heads.drop(prey.head, t)       # 它的名牌不能留着：旁边那只一挪过来，就顶着它的名字了
            for row in self.tally.rows:
                if row.head is not None and row.head is prey.head:          # 刚才说了这一条不是它，那它的名字、什么时候露面的也不能跟着用
                    (row.head, row.skip), row.born = self._whose(row.x, row.y, t, row.kind, False), t
        return False

    def _pelts(self, prey, t):
        """它飞出了画面、锁还挂着：带着自己的奇波、来路看清了的，站着隔空打 TRY_S 秒再说放不放。返回还在不在打。奇波够得着头顶上三十米以内，人看不到它不要紧。
        20261230_071853、20261230_025029 解开的 7 回里，4 回解开以后一秒就数到倒下一只：那时候奇波正打着它；另有一回解开以后再没找到，漏了。"""
        if not (KEEP_ON and HASTE and self.scouted and self.pet and self.ready and self.free) or self.peace or self._wary() or self.chased():
            return False
        if prey.sounded is None:
            if self.tries >= TRIES:
                return False
            self.tries, prey.sounded, prey.coins = self.tries + 1, t, self.purse.count
            self._note(sounds=[round(prey.x), round(prey.y)], by="飞出画面，隔空打")
        if t - prey.sounded > TRY_S or self.purse.count > prey.coins:          # 左边多了一行掉落：打下来了
            return False
        self.near = prey.near = False
        self._sic(prey, t)
        self._go(None)
        return True

    def _struck(self, prey):
        """星不见以前，刚对着它挥过刀没有。锁上它以前挥的不算：它的血条忽闪一下认不出来，也会当成刚锁上的。"""
        seen = prey.seen if prey.held or prey.head is None else min(prey.seen, prey.head.seen)          # 照名牌打的，名牌没了还要过一会儿才算不见
        return self.fingers.last.get("attack", -math.inf) >= max(seen - 1., prey.since) and (self.fingers.count > prey.swings or not prey.near)

    def _toward(self, t, ready):
        """先往这一群的站位那边走：名牌只有十几米内看得到。返回还在走没有。到了、走不动了、认不出自己在哪，就从这里开始找。"""
        way = self.goals[0]()
        if way is not None and len(way) > 3 and way[3]:         # 网格说从这里走不到：一步都不走。隔着崖、隔着墙的，走过去也是顶着
            self._note(cut_off=round(way[0], 1), left=len(self.goals) - 1)
            self.goals.pop(0)
            self.way, self.heading, self.came_at = None, bool(self.goals), t
            self._go(None)
            if not self.goals and self.returned and self.pet and self.scouted and not self.peace and not self._enough() and self._nearest()[0] > CUT_NEAR_M:          # 追出去打完、回不去了，只数又没够：先走，等下骑着回来补。刚落地的照旧先在原地转一圈
                self._finish("stuck")
                return True
            return self.heading
        self.way = self.way if self.way and t - self.way[2] <= HOLE else [math.inf, t, t, 0]           # 中间去打了一阵，回来接着走的，重新算走没走动
        self.way[2] = t
        if way is not None and way[0] < self.way[0] - .5:
            self.way[:2] = way[0], t
        if way is not None and way[1] is None and way[0] > self.way[0] + AMISS_M:       # 朝哪边一直说不准，可越走越远：掉头
            way = way[0], 180.
        amiss = way is not None and way[1] is not None and abs(way[1]) > 90. and t >= self.turn_at and self.way[3] < 3          # 走着才知道走反了：不是让什么卡住了，也不是到了
        if way is not None and way[0] > HOME_M and t - self.way[1] > STUCK and self.detours and not amiss:         # 隔得还远、人却走不动：让石头、灌木卡住了。横着挪开再走，左右各一回
            side = self.detours.pop(0)
            if self.clear is None or self.clear(-90. if side == "left" else 90., 3.) is not False:
                self.sidle = t + (.8 if self.detours else 1.6), side
                self.way[1] = self.sidle[0]
                self._note(stuck=round(way[0], 1), aside=side)
            return True
        if way is not None and way[0] <= ARRIVED or t - self.way[1] > STUCK + (way is None) and not amiss:
            self._note(arrived=way and round(way[0], 1), left=len(self.goals) - 1)
            self.missed = self.goals[0] if way is None and self.missed is None else self.missed
            self.goals.pop(0)
            self.way, self.heading, self.came_at = None, False, t
            self._go(None)
            return False
        if not ready and not (HASTE and self.says != MAYBE and t - self.quiet_at < 1.) or way is None:           # 血、小地图只糊了一眼的，接着走
            self.way[1] = max(self.way[1], t - 1.) if not ready else self.way[1]        # 站着等看清的时候不算走不动
            self._go(None)
            if t - self.quiet_at > 1.5 and t >= self.turn_at:       # 小地图背后是一大片亮的天、墙就看不清：转开一点再看
                self._turn(60)
                self.turn_at = t + .7
            return True
        if way[1] is not None and abs(way[1]) > 15 and t >= self.turn_at:        # 头一步就转。说不准朝哪边的（空的），走起来就知道了
            if self._mixed(t) and self._stop():
                return True
            self._turn(way[1])
            self.turn_at = t + .7
            if abs(way[1]) >= 45. and self.way[3] < 3:         # 刚才是朝别处走的：走没走近，从头算。老在转的不算
                self.way[0], self.way[1], self.way[3] = way[0] if amiss else self.way[0], t, self.way[3] + 1
        self._say("正在往这一群那边走")
        self._go(None if self._unsettled(t) else "forward")
        if HASTE and RUSH_S < math.inf and ready and way[1] is not None and abs(way[1]) <= 15.:
            self._rush(way[1], way[2] if len(way) > 2 else way[0] - ARRIVED, t)          # 要绕几步的，只看到下一个拐弯还有几米
        return True

    def _nearest(self):
        """最近的站位：(还有几米, 第几个)。没有站位、认不出自己在哪的当零米。"""
        return min(((home[0], k) for k, post in enumerate(self.posts) if (home := getattr(post, "near", post)()) is not None), default=(0., 0))

    def _afar(self, way, far):
        """从人这里往镜头右边 way 度过去 far 米，那个地方离最近的刷新点几米。没给过、认不出自己在哪的当零。"""
        return min((math.sqrt(max(0., home[0] ** 2 + far ** 2 - 2 * home[0] * far * (1. if home[1] is None else math.cos(math.radians(home[1] - way)))))
                    for spot in self.homes if (home := spot()) is not None), default=0.)

    def _next_door(self):
        """刚打倒的这只，是挨着的那一群的：人站的地方离那边的刷新点比离自己的近。返回是 homes 里第几个，不是的返回 None。
        挨着的照打，可不能算进这一群的只数：在 236 打倒了 231 的两只，就当数够了走人，自己那只就飞在左边没打（20261229_160449）。"""
        if not 0 < self.mine < len(self.homes):
            return None
        far = [(home[0], k) for k, spot in enumerate(self.homes) if (home := spot()) is not None]
        own, other = (min((one for one in far if (one[1] < self.mine) == side), default=(math.inf, None)) for side in (True, False))
        return other[1] if other[0] < own[0] - NEARER_M else None

    def _enough(self):
        """这一群有几只，就打倒了、放过了几只。在别的群那边打倒的不算；放过的后来又打倒了，只算一只。
        够过一回的就记住：转到放过的那只那一面，它的名牌对不上号、被忘掉了，不能又变成没够。打倒的只数往回改了，才重新算。"""
        felled = self.tally.kills - self.foreign
        return self.count > 0 and (felled + self._waived() >= self.count or self.full_at is not None and felled + self.lofty >= self.count)

    def _waived(self):
        """飞得太高、放过了，还在那里的有几只。"""
        return self.nameless + sum(head.waived for head in self.heads.all)

    def _waive(self, head):
        """飞得太高，等过了，放过它。"""
        self.lofty += 1
        if self.prey is not None:
            self.lofts.append((self.seen_t, self.heads.pan + _side(self.prey.x)))
        if head is None:
            self.nameless += 1
            if self.prey is not None:
                self.aloft_at = self.seen_t, self.heads.pan + _side(self.prey.x)
        else:
            head.waived = True

    def _on_us(self, t):
        """有没有凭据说还有一只在打我们：返回是哪一样，没有是空的。只数是估的，刷新点旁边也常站着别处走过来的，打起来的都得打完（主人：「宁愿错杀也不要漏杀」）。
        2026-12-31 实机（20261231_022308、20261231_023439）：叶冠驼倒了一只就算打完，旁边那只一直在喷人，血条、名牌都高出了画面。
        技能栏少了一格的最准；带着奇波的一直五格，看自己掉没掉血、有没有伤着没倒的。说得准没在打的、是不该打的在追、飞得太高的、走不到放下了的，都不算。"""
        self.flown |= any(head.name and head.name not in self.heads.high for head in self.skied)          # 名牌在高处看清过、不是个子高的：多半就是它在上面打
        if not ON_US or self.peace or self.roused or self.struck_at is None or self.chased() or self.lofty or self.flown or self.beyond or self.forsaken or self.balked:
            self.vex_at = None
            return ""
        engaged, bitten = getattr(self.reader, "engaged", None), getattr(self.reader, "bitten_at", -math.inf)
        why = "" if engaged is False else "技能栏还是在打的样子" if engaged and t - self.fell_at >= LAGS else (
            "自己还在掉血" if t - bitten <= BITES and bitten > self.fell_at + .5 else "有一只伤着了没倒" if t - self.tally.owing <= BITES else "")
        if not why:
            self.vex_at = None
            return ""
        if self.vex_at is None:
            self.vex_at = t
            self._note(on_us=why)
        return why if t - self.vex_at <= VEXED else ""

    def _sounds(self, prey, t):
        """只数够了，锁着一只看不到名牌的：先别放，弄清楚了再说。只数是资料上写的、是估的，旁边常常还站着（20261231_091637：资料 1 只，真站着 3 只）。返回这一会儿还放不放得。
        带着自己的奇波、来路看清了没有特殊奇波的：站着隔空打 TRY_S 秒，掉了血就接着打，没动静的再放。
        来路没看清的只管个子高的：锁着往后退，名牌露出来就照名牌认，普通的打、特殊的照特殊的办；真退开了还没有名牌，那是远处的，放掉。一下都不挥。
        别的（来路没看清、个子又不高）照旧马上放。"""
        if not KEEP_ON or self._wary() or self.chased() or self.says != NONE:
            return False
        shoots = self.scouted and bool(self.pet)
        if prey.sounded is None:
            if self.tries >= TRIES or not (shoots or self._looms(prey)):
                return False
            self.tries, prey.sounded, prey.sound_by, prey.coins = self.tries + 1, t, t + (TRY_S if shoots else BACK_S), self.purse.count
            self._note(sounds=[round(prey.x), round(prey.y)], by="隔空打" if shoots else "往后退")
        if not shoots and prey.stood and not prey.drawn and self._drew_back(prey, t):
            prey.sound_by = min(prey.sound_by, t + .6)          # 退够了：名牌要露早露了，再看几眼就放
        return t < prey.sound_by

    def _looms(self, prey):
        """这一群个子高（TALL）、锁着的这只又一直看不到名牌：远处的站着就露名牌，看不到的多半就在跟前，高出了画面。"""
        return ON_US and getattr(self.reader, "tallest", 0.) > 0. and prey.held and prey.head is None and prey.y >= self._sky()

    def _at_us(self, prey, head, mine, t):
        """锁着的这只看不到名牌，又有一只正在打我们：招惹过的只有血条，血条高出了画面，那就是它。
        先锁着往后退（_drew_back）：站着没动的（可能是刚冒出来的，还没人看过它头上写没写 SPECIAL）一退开就露出名牌，还贴着的是在追我们。来的路上小地图一路看清了没有特殊奇波的才这么认，和隔空让奇波打（_sic）同一个道理。"""
        return (head is None and self.scouted and self.free and not self.peace and prey.held and not prey.lost and not prey.over and (mine and mine.hp < HURT_HP or self._drew_back(prey, t))
                and prey.y >= self._sky() and not self._wary() and not (prey.row and prey.row.skip) and not (prey.head and self.heads.vague(prey.head)) and bool(self._looms(prey) or self._on_us(t)))

    def _its_own(self, head, star):
        """锁着个子高的一只，认到它头上的这块名牌会不会真是它的。头伸在一边将近两米，偏开的不到名牌比星高出来的 ASIDE_TALL 倍；偏得更多的，多半是旁边那只的。
        特殊的十米外不显示名牌，十米以内个子高的又高出画面：锁着它往后退，先露出来的是旁边那只普通的，照它让星云伊欧打，打的是特殊的。低着头喝水的也会偏这么多：走近了照旧打，只是不隔空打。"""
        return head.name not in self.heads.high or abs(head.x - star[0]) <= max(75., ASIDE_TALL * (star[1] - head.y - HANGS * max(1., head.size)))

    def _drew_back(self, prey, t):
        """真的退开了没有：照人挪了几米算，不照按了几秒。锁着往后退，实机上一秒中位两米，六回里有一回背后顶着东西、几乎没动（12-27 到 12-31 的记录）。
        要退到站着没动的那只名牌一定露得出来：名牌高出身子几米，照离人几米露在画面里反推，贴着的算隔八成米。认不出自己在哪的说不准，不算。"""
        here = self.spot() if prey.stood and self.spot is not None else None
        prey.drawn |= here is not None and t - prey.backing >= YIELD and math.dist(here[:2], prey.stood[:2]) >= max(2., 2.25 * getattr(self.reader, "tallest", 0.) - 4.8)
        return prey.drawn               # 退开过一回就记住：走回去打它的时候又近了，不能再退一遍

    def _search(self, t, ready):
        """眼前没有：一次转七十二度，五面一圈，每一面都要真看清过有没有名牌、血条。五面都没有、只数又没够，才按一下锁定，让它帮忙找最近的：名牌十几米内才有，锁定到三十米。
        还是没有，去下一个站位；都看过了，才算没有。
        只数够了的也转完这一圈：资料里只有一只的地方，旁边常常还站着别处走过来的。只是不去别的站位、不走回去、不追。有不该打的在追着人的，也不转：活已经干完了，看一眼就走。
        够数、转完了都没有，也按一下锁定（主人 2026-12-25：「可以利用索敌」），整处只按这一下：亮了就照平常那样走过去认，没亮就收场。"""
        self.near, self.step = False, None
        if t < self.rear[1]:                # 走以前退几步，看高处的那只还在不在
            if self._trace:
                self._trace.mode = "back"
            self._go("back" if t >= self.rear[0] and self.ready and not self._mixed(t) and (self.clear is None or self.clear(180., 3.)) else None)
            return False
        enough = self._enough()
        self.settled = not enough or self.settled and (self.full_at is None or self.search is not None)
        if self.settled:                    # 头一圈里又多数出来的，是最后那只数了两遍，不是又找到的
            self.full_kills = self.tally.kills
        self.full_at = None if not enough else t if self.full_at is None else self.full_at
        if LEAVE_FULL and enough and self._all_down(t):
            self._note(left_full=self.tally.kills, coins=self.purse.count, after=round(t - self.fell_at, 2))
            self._conclude()
            return False
        pressed = self.count > 0 and self.tally.kills > 0 and self._on_us(t)         # 还有一只在打我们，够没够数都一样：每一面都按一下锁定找它
        full = enough and not pressed and (t - self.full_at >= EXTRA_S or self.chased())          # 找得够久了，或者有谁在追：看一眼没有就走
        hides = enough and not (pressed or full) and self._hides()
        last = self.late_until + LATE_MORE_S
        waits = not enough and not self.peace and t < last and not self.chased() and self.nipped <= self.fell_at          # 后面几只还没重生：没找到的不当成漏了，这一处不收场。有不该打的在追、看不到是谁却一直在挨咬的不等：站着只会一直掉血
        last = last if waits or t >= last else -math.inf
        if self._trace:
            self._trace.search(t, pressed, waits, enough)
        if waits:
            self.lulled(t - self.lull_at if 0. < t - self.lull_at < BLIND else 0.)
            self.lull_at = t
        idle = 0. if waits else t - max(self.fell_at, self.fit_at, last) if self.tally.kills and not enough and not self.peace and QUIT_S < math.inf else 0.          # 打倒过、没够数，这么久没看到够得着的了
        if self.search is None and self.heading and self.goals and (not enough or self.homing) and t >= self.again_at and self._toward(t, ready):
            if self._trace:
                corner = self.goals and self.goals[0] is self._trace.corner
                self._trace.mode = "corner" if corner else "return" if self.returned else "post"
            return False
        stale = min(idle, t - self.came_at) > QUIT_S and self.round_at > self.fell_at         # 正往下一个站位走着的，让它走到、看一圈；最后一只倒下以后还没转过一圈的，也先转完
        self.chase, self.chased_at = self.chase if t - self.chased_at < BLIND else None, t         # 找到过又丢了的，下回照样从头找一圈
        if self.search is None and self.chase is not None and self._after(t, ready):
            if self._trace:
                self._trace.mode = "chase"
            return False
        if self._stop() and self._mixed(t) or t < max(self.turn_at, self.again_at) or self._passing():
            return False
        self._say("正在找眼前的奇波")
        if self.search is None and self.glanced[1] == self.tally.kills and t - self.glanced[0] < HANG + HOVER_AGAIN + REAR:          # 走以前的那一眼看过了，还是太高：别又从头转一圈
            if not self._once_more(t):
                self._conclude()
            return False
        if self.search is None:
            way = None if enough else self._recall(t)
            way = self._hunch() if way is None and not enough else way
            self.search, self.sought, self.dim = _Round(t, self._towards(), max((turn[1] for turn in self.heads.turns), default=self.began), base=self.heads.pan), self.sought + 1, 0
            if way is not None:                 # 先转到刚才看清过一只的那一面，从那里数起
                self._turn(way)
                self.search.spun, self.search.base = self.port.now(), self.heads.pan
                return False
        now, weary = self.search, not waits and (self.sought > SOUGHT or stale and not pressed)          # 镜头一转，同一只就像换了一只：找到又丢、丢了又找，来回这么多次都没打着，当转完了
        now.bitten |= self.reader.hurt and not self.chased() and t - now.began > 2         # 头两秒的是最后那只临死前打的；不该打的就在旁边，是它在咬
        self.nipped = t if now.bitten else self.nipped
        if now.turns and self.slip_at > now.spun:
            return self._gripped(t)
        if t <= self.doubt and t - now.spun < GLANCE:           # 像是没转过去，再看一眼才说得准
            return False
        if self.heads.at > now.spun + .06 and t - now.spun >= (.1 if HASTE and enough else .2):           # 转停以后又看过一张
            if self._skewed(now) and now.short < 2 and now.fixes < FACES:             # 只转过去一半：这一面没看到，补转
                turns, came, short = now.turns, now.came, now.short + 1
                self._spin(now.face)
                now.turns, now.came, now.short, now.fixes = turns, came, short, now.fixes + 1          # 还是同一面，不多算一回
                return False
            if not self._skewed(now) or now.fixes >= FACES or now.turns >= 2 * FACES:         # 补了两回还是偏的：先看别的面，最后再回来
                now.seen.add(now.face)
        elif t - now.spun < GLANCE:
            return False
        left = [face for face in range(FACES) if face not in now.seen]      # 等了那么久也没看成的那一面，转完别的再回来看
        once = self.struck_at or self.peace or self.count         # 人走到跟前点的「打眼前这一群」：头一圈没有，再转一圈，每一面都让锁定找一下，再说没有。知道该有几只的只按一下：五趟记录里后面那四下从没找到过
        late = self.chase is not None and t - self.chase > AFTER_S
        if left and not (hides or weary or late or full and now.seen or now.turns >= (FACES if enough else 3 * FACES)):
            self._spin(min(left, key=lambda face: (face - now.face - 1) % FACES))
        elif not self.roused and now.asked < (1 if once and not (pressed or hides or self._sweeps()) else FACES) and self.spares < SPARES and not self.shunned and not (weary or late or enough and not (pressed or hides) and (full or not self._may_probe(t))):
            if now.asked or now.face:
                self._spin(now.face + 1 if now.asked else 0)        # 先转回开始那一面：落地就是对着它们转的，远处的多半也在那边
            now.asked += 1
            self.swept = self.tally.kills if now.asked >= FACES else self.swept
            if (any((self.heads.extra(head) or enough and self.heads.mine(head) is False) and t - head.seen < 20. and _apart(head.way, self.heads.pan) < 45 for head in self.heads.all)         # 那一面站着单子外的：锁定只会挑到它
                    or t - self.aloft_at[0] < 20. and _apart(self.aloft_at[1], self.heads.pan) < 45):           # 刚放过的那只飞在那一面：按了多半又锁回它
                self.turn_at = t + .1
                return False
            if self._lock(t, "让锁定帮忙找最近的", LIT):        # 上一面按过、星没亮，就是那一面没有
                self.probed |= enough
            self.turn_at = self.port.now() + (PROBE_S if enough and not hides else LIT + .1)
            if self._trace and not pressed:
                self._trace.mode = "probe"
        else:
            self.round_at = t
            if pressed and not weary and self.vexes < VEXES:          # 转完了、按过了还没找到：多半贴得太近，它把镜头都挡住了。退几步从头再找
                self.vexes, self.search, self.rear = self.vexes + 1, None, (t, t + REAR)
                self._note(vexed=self.vexes, why=pressed)
                return False
            looked, self.sought = weary or not left, 0         # 有没有名牌都看不出来的，不能说成没有
            while self.goals and idle and (stale or (way := self.goals[0]()) is not None and way[0] < NEXT_M):
                self.goals.pop(0)
            if waits and not self.goals:
                self.search, self.again_at = None, min(t + LATE_LOOK_S, last)
                return False
            if (enough or not self.goals) and self._corner():
                return False
            if self.goals and not enough:
                self.heading, self.search = True, None
            elif self.missed and not (enough or weary or self.peace):           # 那一处其实没走到（12-27 第 2 场：半群没看见就走了）
                self.goals, self.heading, self.search, self.missed = [self.missed], True, None, False
            elif self.peace:
                self.unread = any(head.ours is None and self._baffled(head) for head in self.heads.all)         # 有名牌、字认不出来的，更不能说成没有
                off, self.recalled = not self.recalled and self._nearest()[0] > HOME_M, True         # 刚落地朝反了走、越走越远的：不是没有，也不用站着等，马上走回去（只补一回）
                self.empty, self.search, self.again_at = looked and not self.unread and not off, None, t + AGAIN_S * (not off)
                if self.empty:                  # 真转满一圈没有：以后露面的都是新冒出来的，来路看清了不算数
                    self.scouted = self.brawl = False
                self.goals, self.heading = list(self.posts), len(self.posts) > 1 or off
            elif BACK_M < math.inf and not (HASTE and enough and self.exact or weary or self.returned or self.chased() or self.roused) and (home := self._nearest())[0] > BACK_M:          # 追着打，离开这一群太远了：原地剩下的那只，名牌在这里看不到。走回去再转一圈才算完
                self.returned = self.pursued = self.homing = True
                self.goals, self.heading, self.search = [self.posts[home[1]]], True, None
                self._note(back=round(home[0], 1))
            elif not (enough or weary or self.returned or self.tally.kills and QUIT_S < math.inf) and (home := self._nearest())[0] > HOME_M:          # 打着打着走远了：走回去看一圈，只补这一回，也就不用再追
                self.returned = self.pursued = True
                self.goals, self.heading, self.search = [self.posts[home[1]]], True, None
                self._note(back=round(home[0], 1))
            elif not (enough or weary or self.pursued or now.bitten or self.roused) and self._astray() and t - self.glimpse[0] <= STRAY_S:
                self.chase, self.pursued, self.search = t, True, None
                self._note(chase=round((self.glimpse[1] - self.heads.pan + 180) % 360 - 180), left=self.many - self.tally.kills)
            elif self._once_more(t):
                return False
            else:
                self._conclude(now.bitten and not enough, astray=not (enough or self.roused) and self._astray())          # 够数了的，转圈时挨了一下也是打完了：谁还在追，由流程去跑开
        return False

    def _skirt(self, t, why):
        """锁着、到了跟前、挥了一秒多，它的血一点没掉：多半有棵树、有块石头挡在中间，刀都砍在树上了（主人 12-29：「有时候目标奇波会被可被攻击的树挡住」）。横着绕开一步再打，左右换着来，走不过去的那边不去。"""
        if self.spot is None or not HASTE or self.skirts >= SKIRTS or t < self.skirt_at:
            return False
        sides = [side for side, turn in (("left", -90.), ("right", 90.)) if self.clear is None or self.clear(turn, 2.) is not False]
        if not sides:
            return False
        self.skirts += 1
        self.skirt_at, self.bide = t + 2.2, (t + .7, sides[self.skirts % len(sides)], t)
        self._note(skirt=self.bide[1], why=why)
        self._go(self.bide[1])
        return True

    def _fell_where(self, here, t):
        """刚打倒的那只大概在哪（世界米）：人站的地方，朝锁着它的那边过去几米。"""
        wait = DIZZY if self.tally.gone and self.tally.gone[-1][1] >= 95 else GONE          # 是这么久以前不见的：血条没了一秒多才数，锁定早跳到下一只身上了，不能拿现在锁着的那只在哪来算
        one = next((one for one in reversed(self.fars) if wait <= t - one[0] < wait + 2.), None)
        if self.north is None or one is None:
            return here
        a = math.radians(self.north + one[2])
        return here[0] + one[1] * math.sin(a), here[1] + one[1] * math.cos(a)

    def _hunch(self):
        """眼前没有、只数没够：还没打过、没看过的刷新点在哪边，直接转过去，不从眼前这一面起一面一面地转。说不准朝哪边的、就在眼前的是 None。"""
        if not (SWIFT_AIM and HASTE and self.exact and self.scouted) or self.unseen is None or self.peace:
            return None
        goal = self.unseen(tuple(self.stood_at), tuple(self.felled_at), NEXT_BY_M)
        way = goal and goal()
        return way[1] if way and way[1] is not None and abs(way[1]) > 30. else None

    def _corners(self):
        """走以前要不要一个个核对刷新点。"""
        return HASTE and self.exact and self.scouted and self.unseen is not None and self.spot is not None and not (self.peace or self.roused) and self.rechecks < RECHECKS and (self.scattered or not (self._enough() or self.cut))

    def _corner(self):
        """要走以前核对每个刷新点：在旁边打倒过，或者站近了、中间没东西挡着转过一圈，才算看过。没看过的走过去再转一圈。返回去没去。
        只数是估的，会多数：洞里那一处四个刷新点散在二十多米里、中间立着石柱，数够四只就走了，角落里那只没看见（主人 12-29：「刚刚洞里角落漏了一只」，20261229_182142 第 5 场）。"""
        if not self._corners():
            return False
        if (here := self.spot()) is not None:
            self.stood_at.append(here)
        goal = self.unseen(tuple(self.stood_at), tuple(self.felled_at))
        if goal is None:
            return False
        self.rechecks += 1
        self.goals, self.heading, self.homing, self.search, self.way = [goal], True, True, None, None
        way = goal()
        self._note(corner=way and round(way[0], 1))
        if self._trace:
            self._trace.mode, self._trace.corner = "corner", goal
        return True

    def _gripped(self, t):
        """转着找的时候镜头推不动：这一面没转成，不算看过。头一回再推一下；还不动，就是锁定暗中抓着谁、画面里却没有星（多半是刚打倒一只、换了人，它自己跳到了身后那只），
        _legs 头上那一条（_yoked）会按一下解开，这一面重新转。"""
        now, self.slip_at = self.search, -math.inf
        now.seen.discard(now.face)
        now.face, now.spun = now.came, self.port.now()          # 转了几回照数：一直推不动的，到了上限就收场，不在原地推到超时
        return False

    def _all_down(self, t):
        """够数以后，凭据齐了没有：齐了马上走，不转那一圈（LEAVE_FULL）。只数是估的，有一样说不准就照旧转满一圈；转着的时候还一眼一眼地问，半路齐了也走。
        不许马上走的：个子高的一群（名牌高出画面，资料也常写少，叶冠驼写 1 真站 3）；技能栏还是在打的样子、自己刚掉过血、有伤着没倒的、有不该打的在追；飞得太高、够不着、放下过的；
        放哨说像有特殊的、看不清；看到过一只没倒的，就在近处；散得开的一群还有没看过的角落；左边的掉落和数出来的只数对不上，或者看不清；刚倒下，掉落还来不及冒出来。"""
        if not self.exact or self.peace or self.roused or max((self.tall.get(name, 0.) for name in (getattr(self.heads.names, "first", None) or getattr(self.heads.names, "wanted", ()))), default=0.) >= TALL:
            return False
        if self.chased() or getattr(self.reader, "engaged", None) or max(getattr(self.reader, "bitten_at", -math.inf), self.riled_at) >= self.fell_at or self.vex_at is not None or t - self.tally.owing <= BITES or self.lofty or self.beyond or self.forsaken or self.balked or self.later:
            return False
        if self.says != NONE or self._wary():           # 特殊奇波的图标要看满一秒才说「有」：这一秒里走了，就当打完了，把它丢在那里
            return False
        rows = self.purse.count - self.coins
        return rows >= self.count and rows == self.tally.kills - self.even and self.purse.sees(t, 1.5) and t - self.fell_at >= DROPS_S and not self._still_there() and not self._nook()

    def _nook(self):
        """刷新点散得开的（山洞）：还有没看过的角落，照旧转满一圈、走过去看（_corner）。认不出自己在哪的，说不准，也算有。打倒了谁、转完了一圈才会变，不一眼一眼地重新算路。"""
        if not self._corners():
            return False
        looked = len(self.stood_at), len(self.felled_at)
        if self.nooks[0] != looked and self.spot() is not None:
            self.nooks = looked, self.unseen(tuple(self.stood_at), tuple(self.felled_at)) is not None
        return self.nooks[0] != looked or self.nooks[1]

    def _still_there(self):
        """看到过、还没倒，就在近处的：同一眼里看到的加上那时候倒下的，比现在倒下的多；最后一只倒下以后又看到的；还顶着血条的。单子外的、不该打的不算。
        只比同一眼里看到的：镜头一转，记着的同一只会变成两只，照记着的数，倒光了也走不了。"""
        return self.crowd > self.tally.kills or any(not row.skip and not row.extra for row in self.tally.rows) or any(
            head.seen > self.fell_at and self.heads.mine(head) is not False and not (self.heads.extra(head) or head.out or head.waived) and head.size >= STAYS_SIZE for head in self.heads.all)

    def _may_probe(self, t):
        """够数以后还能不能按那一下锁定。放过了飞得高的、够不着的，按了多半又锁回它；不该打的刚露过面，多半挑到它；星刚灭，锁也许还在，再按是解开。"""
        return not (HASTE and self.exact or self.probed or self.lofty or self.beyond) and t - self.company_at >= SHADY and t - self.mark[1] >= 2 * DIZZY

    def _astray(self):
        """没打完，是它们跑开了：照同一张画面上数的还差两只以上；只差一只的，要最后一只倒下以后还看到过它，不然多半是倒了没数上。"""
        left = self.many - self.tally.kills - self.cut - max(self._waived(), self.lofty) - self.beyond - self.shunned - self.balked
        return left > 1 or left > 0 and self.glimpse[0] > self.fell_at + .5

    def _after(self, t, ready):
        """朝最近一回看到它们的那边走几步，再找一圈。返回还在走没有。那边有坎、有水，或者离这一群太远了，就在原地再找。"""
        way = (self.glimpse[1] - self.heads.pan + 180) % 360 - 180
        if t - self.chase > AFTER_WALK or self.clear is not None and not self.clear(way, 3.):
            self._go(None)
            return False
        if abs(way) > 15 and t >= self.turn_at:
            self._turn(way)
            self.turn_at = t + .4
        self._say("还有几只跑开了，追过去找")
        self._go("forward" if ready and abs(way) <= 15 else None)
        return True

    def _sweeps(self):
        """只数没够、眼前一块名牌也看不到：每一面都按一下锁定。名牌十几米外就不显示了，锁定够得着三十米，自己的奇波也打得着；山洞里的蝙蝠飞得散，常常就这么漏一只（20261229_210147）。
        打倒一只以前只这么找一遍：一遍要四秒。以前只按一下，是因为那时候只有近战，锁到了也走不到。"""
        return SWEEP_LOCK and SWIFT_AIM and HASTE and self.scouted and bool(self.pet) and self.exact and not self.peace and not self.goals and not self._enough() and self.swept != self.tally.kills

    def _hides(self):
        """这一群个子高（TALL）、刷新点有几个就是几只：够数了，转一圈光看也不算看过，每一面都要按一下锁定。
        叶冠驼的名牌挂得比身子高四米，离人十米以内就在画面上边外面，好端端站在眼前也读不到（20261231_091637 第 94.3 秒，画面右边站着一只，软件说没有）。一圈多花四秒上下，只有个子高的才这样。
        来路看清了的不这么找：那时候看不到名牌的也打（_looms、_at_us），模拟里本来就一只不漏，多按只会多锁到一只刚冒出来、没看清的。"""
        return KEEP_ON and self.exact and HASTE and not (self.peace or self.scouted) and getattr(self.reader, "tallest", 0.) > 0.

    def _spin(self, face):
        """转过去看第几面，抄近的那边转。"""
        now = self.search
        now.came = now.face
        self._turn(self._off(now, face) if self._measured() else now.side * 360 / FACES * ((face - now.face + FACES // 2) % FACES - FACES // 2))
        now.face, now.turns, now.spun, now.short = face % FACES, now.turns + 1, self.port.now(), 0

    def _off(self, now, face):
        """第 face 面离现在正对着的差几度，往右是正的。"""
        return (now.base + now.side * 360 / FACES * face - self.heads.pan + 180) % 360 - 180

    def _measured(self):
        """镜头朝哪边是量出来的，不是照自己转了多少算的。"""
        return SKEW_DEG < math.inf and self.north is not None and self.port.now() - self.gazed[0] < GAZE_S

    def _skewed(self, now):
        """转停以后量到过了，离该看的那一面还差着一大截（12-29 实机：叫它转七十二度，有两下只转了三十来度，照转了几下算，当成一圈看完了，身后那只就这么漏了）。"""
        return self._measured() and self.gazed[0] > now.spun and self.doubt < self.gazed[0] and abs(self._off(now, now.face)) > SKEW_DEG

    def _towards(self):
        """先往哪边找：记着的名牌里，最近看到的那块在哪边。1 是右，-1 是左；一块也没有就往右。人走动过，在几度早不准了，只看左右。"""
        head = max((head for head in self.heads.all if head.ours is not False and not head.out), key=lambda head: head.seen, default=None)
        return -1 if head is not None and (head.way - self.heads.pan + 180) % 360 < 180 else 1

    def _conclude(self, hidden=False, astray=False):
        """都看过了，眼前没有还能打的。hidden：看不到是谁，却一直在挨打。astray：还有几只跑开了，追过去也没找到。一只都没倒的，不能说打完了。"""
        murky = self.dim or not self.heads.free and self.shied
        if self.cut and not self._enough() and (self.alive_at <= self.cut_from or self.seen_t - self.alive_at > ALIVE_S):          # 照掉落改少了，又找了一圈还是没有：多半是掉落漏认了一行，改回来。最后一只倒下以前看到的「还剩三成血」就是倒了的那几只，不算：以前也算，打得快的一场回回改不回来，圈末白跑一趟
            self.tally.kills, self.cut = self.tally.kills + self.cut, 0
        if hidden:
            self._finish("hidden")
        elif astray and self.tally.kills:
            self._finish("fled")
        elif self.tally.kills and self.count and (self._on_us(self.seen_t) or self.vex_at is not None):
            self._finish(*("won", "这一群该有的都打倒了，可还有一只在打我们，转了几圈没找到。") if self._enough() else ("fled", "没打完，还有一只在打我们，转了几圈没找到。"))
        elif self.tally.kills:
            self._finish("won", "够得着的都打完了，还有够不着的，没有管它。" if self.beyond or self._waived() or self.lofty > 0 and self.tally.kills < self.count else "别的都打完了，还有旁边站着精英的，怕打到精英，没敢打。" if self.balked else f"认得准的都打完了，{f'至少还有 {self.dim} 只' if self.dim else '还有'}认不准的，没敢打。" if murky else "")
        else:
            gone = "打倒的是旁边别种的，单子上的没看到。" if self.tally.others else "动过手，可是没看到有哪只倒下，它就不见了。" if self.struck_at else f"看到过 {self.most} 只，还没打着就不见了。" if self.most else ""
            self._finish("high" if self.lofty else "miss" if self.beyond else "mixed" if self.balked else "unread" if murky else "none", "" if self.lofty or self.beyond or self.balked or murky else gone)

    def _snagged(self, t, foes):
        """按着走、位置却一秒半没变：顶着石头了，不管正朝着谁、照哪一套走的，都从这里出来。返回这一眼是不是已经在处理。
        锁着谁的：头一回站在那里让自己的奇波去打它几秒，打不着就放下它、往后退；没锁着的往旁边让。
        以前各处走法各数各的钟，锁着一只名牌看不到的，隔着石头朝它顶了三十多秒（20261229_175359 第 1 场；主人：「我看到老是被卡住」）。"""
        if self.spot is None or not HASTE or self.roused:
            return False
        until, way, since = self.bide
        held = self.star is not None or any(foe.locked for foe in foes or ())
        if t < until:
            if way and not self.ready:          # 像有特殊奇波、看不清：站住
                self._go(None)
                return True
            if not way:
                if not held or not (self.free and not self.peace and not self._wary() and self._plain(t)) or not self.scouted and not self._read_bar():
                    self.bide = -math.inf, "", since
                    return False
                self._goad(t, False)
                if self.tally.hurt_at > t - 1.2 and t - since < BIDE_MOST_S:
                    self.bide = max(until, t + 1.), way, since
            self._go(way or None)
            return True
        here = self.spot()
        if self.leg is None and t - self.trod_at > .4 or self.near or here is None:
            self.anchor = None
            return False
        self.trod_at = t if self.leg is not None else self.trod_at
        if self.anchor is None or math.dist(here, self.anchor) >= MOVED_M:
            self.anchor, self.anchor_at = here, t
            return False
        if t - self.anchor_at < SNAG_S:
            return False
        self.snags = self.snags + 1 if t - self.snag_at < 12. else 1
        self.snag_at, self.anchor = t, None
        self._note(snag=self.snags, at=[round(v, 1) for v in here], held=held)
        if self.snags == 1:          # 先跳一下，接着往前：网格算上得去的一米来高的坎，不跳就是上不去（20261229_213239 第 2 场，在坎底下顶了一分钟）
            self.fingers.take(Intent("jump", "顶住了，跳一下", hold_s=JUMP_S), t)
            self.anchor, self.anchor_at = here, t - SNAG_S + .8          # 跳过去要不了一秒：还在原地就换别的办法
            return False
        if self.snags > (2 if self._nearest()[0] > HOME_M else 3) and not held and self.pet and self.scouted and not self.peace:          # 离刷新点老远、往回走又一直顶着：多半是冲刺那一刀冲下了坎，走不上去（20261229_194224 第 17 场，在崖底下来回顶了四十秒）。先走，等下骑着回来补。离得近的多试一回（20261229_204450 第 10 场，隔着岩壁只差九米，顶了一分多钟）
            self._finish("stuck")
            return True
        back = "back" if self.clear is None or self.clear(180., 3.) is not False else ""          # 背后是崖、是水的不退
        if held and self.pet and self.scouted and self.snags == 2:
            self.bide = t + BIDE_S, "", t
        elif held and self._lock(t, "顶着石头走不动，放下它"):
            if (prey := self.prey) is not None:
                prey.over = True
                if prey.head is not None:
                    prey.head.wait = t + PUT_OFF
            self.freed_at, self.bide = t, (t + .9, back, t)
        elif not held and not self.scouted and self._escorted() and (near := self._foe_here()) is not None and self._perch(near, t):          # 来路没看清、带着星云伊欧：顶着沟走不过去，几米外的那只还在咬人，锁定它站着打，别左右来回顶
            self.bide = t + BIDE_S, "", t
        else:
            sides = [side for side, turn in (("left", -90.), ("right", 90.)) if self.clear is None or self.clear(turn, 2.) is not False] or [back]
            self.bide = t + .8, sides[self.snags % len(sides)], t
        self._go(self.bide[1] or None)
        return True

    def _read_bar(self):
        """锁着的那条血条，头上那一行在看得清的远近、看够几眼了、没写 SPECIAL。来路没看清的，隔空打以前都要这样。"""
        foe = next((foe for foe in self.foes or () if foe.locked), None)
        row = foe and self.tally.bar(foe)
        return bool(row) and self._legible(foe) and row.clean >= self._enough_looks(row) and not (row.skip or row.rare)

    def _foe_here(self):
        """顶着血条、能打、头上那一行看得清的里面最近的一条。"""
        some = [foe for foe in self.foes or () if foe.kind == "小怪" and self._legible(foe) and not self.tally.skipped(foe) and self.tally.bar(foe) not in self.forsaken]
        return max(some, key=lambda foe: where(foe)[1], default=None)

    def _fold(self):
        if self.wing:
            self.port.up(self.wing)
            self.wing = ""

    def _road(self, side, metres, t):
        """走到镜头右边 side 度、metres 米外，对着碰撞网格该怎么走。隔 ROAD_S 问一回，它挪开了、人转了马上再问。没有网格、认不出自己在哪是 None。"""
        if self.path is None or not HASTE:
            return None
        if self.road is None or t - self.road[0] > ROAD_S or abs(side - self.road[1]) > 12. or abs(metres - self.road[2]) > 3. or self.spun_at[0] > self.road[0]:
            self.road = t, side, metres, self.path(side, max(1., metres))
        return self.road[3]

    def _advance(self, side, metres, t):
        """朝镜头右边 side 度、metres 米外的那只走：前面直着过得去就往前；有石头、水、坎的照碰撞网格绕，镜头照旧对着它，人斜着、横着走。
        网格上已经走到头了的照旧往前试一步：花丛、树根有的其实过得去，真顶住了由走没走近来说（_dead_end 只是少等一会儿）。返回在走没有。"""
        way = self._road(side, metres, t)
        if way is None:
            return self._go("forward")
        turn, _, left, short, *off = way
        if off and off[0]:                  # 再往前就进了首领的圈：不跟过去，让自己的奇波去打
            self.nearer = math.inf, self.nearer[1], self.nearer[2]
            self._go(None)
            return False
        if turn is None:
            self.nearer = math.inf, self.nearer[1], self.nearer[2]
            return self._go("forward")
        sector = round(turn / 45.) % 8
        if left < self.nearer[0] - .4 or t - self.nearer[2] > ROAD_LOST_S:
            self.nearer = left, t, t
        self.nearer = self.nearer[0], self.nearer[1], t
        if sector == 0 or abs(turn - side) < 15.:
            return self._go("forward")
        keys = {1: ("forward", "right"), 2: ("right", ""), 3: ("back", "right"), 4: ("back", ""), 5: ("back", "left"), 6: ("left", ""), 7: ("forward", "left")}[sector]
        self.rounding = t
        return self._go(*keys)

    def _dead_end(self, t):
        """刚问过：照碰撞网格已经走到离它最近的地方了。"""
        return self.road is not None and t - self.road[0] <= 2 * ROAD_S and self.road[3] is not None and self.road[3][0] is None

    def _perch(self, one, t):
        """有血条、可是走不到它跟前（网格上没有路，或者顶住了）：锁定它，站在这里让自己的奇波去打；锁过几回还不行的，先不管这一只，接着打别的。返回照这样办了没有。
        以前卡住一回整处就不打了，四只都在也传送走，来回白花一分多钟（20261229_165959 第 5 场）。"""
        if not (HASTE and (self.scouted or self._escorted())):
            return False
        row = self.tally.bar(one)
        if self.pet and one.locked and (t - self.tally.hurt_at < PATIENT_S or self.prey is not None and t - self.prey.since < BIDE_MOST_S):          # 锁上没多久、刚掉过血：站着让奇波接着打，别才打一两秒就放下
            pass
        elif self.pet and self.perches < PERCHES and not one.locked:          # 已经锁着的不能再按：那是解开
            self.perches += self._lock(t, "走不到它跟前，锁定它，让自己的奇波去打")
        elif row is None:
            return False
        elif not one.locked or self._lock(t, "走不到、奇波也打不着，放下它"):
            self.freed_at = t if one.locked else self.freed_at
            self.forsaken.append(row)
            self._note(forsaken=len(self.forsaken))
        self.step, self.toward, self.near = None, t, False
        self._go(None)
        return True

    def _go(self, way, lean=""):
        """按住一个方向走，None 是站住。lean：斜着走的，一起按着的那个横键。返回是不是在走（两步之间松开的那一下也算）。"""
        now = self.port.now()
        if self.leg and (self.leg[0] != way or now - self.leg[1] > STRIDE):
            self.port.up(self.leg[0])
            self._fold()
            self.leg, self.rested = None, now + .08         # 马上又按，游戏那一帧看不出松过，照样算一直按着
            self._note(go="停")
        if way and now < self.rested:
            return True
        down = way and self.port.down(way)          # 每次都叫：别的线程起了疑心会自己松手，放开以后要接着按
        if down and self.leg is None:
            self.leg = way, now
            self._note(go=KEYS[way][1])
        if self.wing and self.wing != lean:
            self._fold()
        if down and lean and lean != way and not self.wing and self.port.down(lean):
            self.wing = lean
            self._note(lean=KEYS[lean][1])
        self.strode_at = (self.strode_at or now) if down and way == "forward" and not self.wing else None
        if down and self.wing:              # 斜着走，人脸朝着旁边
            self.bent_at = now
        elif down and way == "forward":
            self.forth_at = now
            self.square_at = now if now - self.strode_at > SQUARED_S else self.square_at
        elif down:
            self.bent_at = now
        return bool(down)

    def askance(self):
        """往后退、横着走、转大弯以后，还没往前走满一会儿：人脸朝着别处，小地图箭头不是镜头的方向。"""
        return self.bent_at > self.square_at

    def strode(self):
        """往前走了几秒没停、没转过弯：走起来，人才转到镜头那边，小地图箭头才作数。"""
        return 0. if self.strode_at is None else self.port.now() - self.strode_at

    def straight(self):
        """从什么时候起只往前走过：没横着走、没往后退、没转过大弯（人要跟过去半秒）。这以后人挪到哪边，镜头就朝哪边。中间站住一下不要紧：认不出位置的那几眼都会站住。没在往前走的是 None。"""
        return self.bent_at if self.port.now() - self.forth_at <= STROLL else None

    def _stop(self):
        """旁边有不该打的，要转镜头以前先站住，下一眼再转：一边走一边转，远的近的挪得各不一样，谁是谁就对不上了。返回刚才是不是还在走。"""
        walking = self.leg is not None
        self._go(None)
        return walking

    def _turn(self, degrees):
        if self.mark[1] == self.seen_t > -math.inf:         # 正锁着谁：鼠标转不动镜头，推了还会把朝向记错
            return
        self.fingers.lift("attack")         # 转个大弯要零点二秒，左键跟着按满四分之一秒就成了重击
        self.heads.turning(self.port.now())
        self.port.turn(degrees)
        self.heads.turned(degrees, self.port.now())
        self.spun_at = self.port.now(), degrees
        self.nudge = self.port.now(), degrees + (self.nudge[1] if self.nudge else 0.), self.nudge[2] if self.nudge else [(head.x, head.y) for head in self.heads.all if head.seen == self.heads.at]
        self.tally.turned(degrees)
        self.bent_at = self.port.now() if abs(degrees) >= 45. else self.bent_at
        if self.strode_at is not None:      # 边走边转：人要跟过去，转得多的要多半秒
            self.strode_at = self.port.now() + .5 * (abs(degrees) >= 45.)
        self._note(turn=round(degrees))

    # ---- 别的 ----

    def _words(self, frame, t):
        """在别的线程里认敌人几级。开打以后隔久一点再认。认的是最显眼的那条血条：它不是要打的，几级都不算数。"""
        if self.struck_at and not self.reader.words_due(t) or any(self.tally.skipped(foe) for foe in (self.reader.hud and self.reader.hud.foes or ())[:1]):
            return
        seen = self.reader.words(frame, t, self.port.read).get("foe_level")
        if seen is not None and seen.value and seen.sure >= TRUST:
            self.levels.append(seen.value)

    def _say(self, text):
        if text != self.said:
            self.said = text
            self.port.say(text)

    def _note(self, **row):
        if self.diary:
            at = round(self.port.now() - self.began, 3)
            if self._trace:
                self._trace.flush()
                if self._trace.at is None and ("fell" in row or "hp" in row):
                    self._trace.at = at
            self.diary.row(t=at, **row)
