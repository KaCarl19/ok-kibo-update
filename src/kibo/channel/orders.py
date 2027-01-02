"""AI 交代的事：听懂它填的，开始了怎么说，没开始怎么说。

真软件的门（src/ui/ai_door.py）和练习场（practice.py）都从 Orders 接过来，说的话只有这一份，两边一定一样。
这里不截图、不按键，真正去做的几下由两边自己给，见 Orders 的说明。约定见 docs/spec/channel.md。
"""
from __future__ import annotations

import re
from difflib import get_close_matches

from src.kibo import kicked
from src.kibo.game_launcher import ASKS
from src.ui.texts import t

BOTH = "两图都跑"
MAPS = {"新芽山谷": "新芽山谷", "弗利斯城邦": "弗利斯城邦", "新芽": "新芽山谷", "弗利斯": "弗利斯城邦", "两图都跑": BOTH, "两张图": BOTH}
WHY = {"risk": "用户还没有勾选键鼠风险，不能开始。只能由用户自己在软件里勾。", "soon": "刚刚点过开始，等几秒再说。",
       "hotkey": "用户自己的桌面上跑图要先有能用的停止键，请用户在软件里设一个。", "owner": "别的程序正占着软件。", "none": "软件还没准备好，过几秒再试。",
       "guard11": t("guard11.phone"), "guard11_pause": t("guard11.phone_pause"),
       "admin": "游戏是用管理员身份开的，软件不是，动不了它。请用户用管理员身份重开软件。",
       "update": "软件正在下载新版本，好了会自己重开。重开以后再试。",
       "abroad": "用户玩的是外服，AI 在那边只能看，不能动手。要做什么，请用户自己在软件里点；已经换回国服的，也请他先自己开始一次。",
       "first": "这件事第一次要用户自己点头：要用户先在软件里点一下同意，再用同样的参数调一次。你不能替他点。"}
# 「去看一遍」能看的 → (作业名, 看完接着用哪个工具)
LOOK_OVER = {"家园": ("home_read", "plan_home"), "角色和背包": ("roster_read", "suggest_team"), "奇波仓库": ("warehouse_read", "list_warehouse"),
             "世界等级": ("difficulty_read", "")}
ACTIONS = ("follow_route", "go_to", "pick_egg", "hunt_species", "hunt_answer", "look_over", "set_difficulty", "stop")        # 接上了的动作
EGG_MIN = 1.25          # 捡一个蛋大约几分钟：2026-12-22 实机 16 个用了 20 分钟
SEE = "过程用 get_state 和 recent_events 看，要停用 stop。"
# 打群落问的那几句，除了照原样填，每一项还能怎么说。整句对得上才算；差一个要紧的字都再问一遍：选错了，软件当场就跑开去换等级，那只可能就没了
SAYS = {"抓到了": "我?(已经|刚)*抓到它?了", "没抓到": "我?没抓到它?", "先不管它": "我?先?不管它?了?",
        "看过了，没有": "(我?(刚|刚才)?去?看过?了?[，, ]+)?((那[里边](什么都|啥都|一只都)?|什么都|啥都|一只都)没有(特殊的?)?(奇波)?|(是?(你|软件))?看错了)|我?(刚|刚才)?去?看过?了?[，, ]+没有(特殊的?)?(奇波)?", "还在": "它?(现在)?还在呢?", "不见了": "它?(已经)?不见了",
        "我看着，你来切": "你来?切", "我自己切好了": "我?(自己)?(已经)?切好了", "不切，就在这一档处理": "先?不切了?", "先不调，我自己处理": "我?先?不调了?",
        "调回去": "((请?帮|给)我)?(把它)?调回去", "先去抓": "我?先?去抓", "照样开始": "(直接)?开始", "先不了": "先?不了?", "先停下": "先?停下?",
        "先去扫图": "先?去?扫图", "去扫图": "先?去?扫图", "不扫了，直接刷": "先?不扫了?", "接着刷": "继续刷", "知道了，接着刷": "继续刷"}
WHOLE = ("看过了，没有",)       # 不许只填半句的：只说「没有」，多半是没抓到；只说「看过了」，看到了什么还不知道
FACTS = ("抓到了", "没抓到", *WHOLE, "还在", "不见了", "我自己切好了")      # 说的是已经怎么样了：带个「吧」是在猜，「那就切好了」是叫软件去切，都再问一遍
OWN_PAUSE = ("已经暂停", "你按了暂停")        # 流程停在原地时留的话是这样开头的，就是用户自己按的，没有在等什么
KEEP = "keep"           # 收尾时那一问：有一只特殊的还没处理，等级调不调回去（hunt_loop._p_clean）
CLOSING = "正在停下"       # 叫停了，任务还没退干净
WAITING = "等着用户动手"
DONE = re.compile(r"(?:不想?[刷打玩]了?[，, ]*)?(?:收尾|结束|收尾结束)[吧了]?|不想?[刷打玩]了?")      # 「收尾结束」「不刷了」「不打了，收尾吧」


def _no(text, status):
    from src.kibo.channel.knowledge import reply
    return reply(False, text, {"status": status})


def _begun(text):
    from src.kibo.channel.knowledge import reply
    return reply(True, text, {"status": "started"})


def _choice(said, options):
    """用户的话是哪一项：照原样填的、只填半句的、SAYS 里的说法，前面应一声、后面带「吧」「呀」的也算。说不准的是空串，再问一遍，不能替用户选错：
    「没抓呢」是还在抓，「我自己切吧」是正要去切，「刚刚还在」多半是不见了，「我调回去」是他自己去调。"""
    def fits(one):
        ways = "|".join((*map(re.escape, (one, *(() if one in WHOLE else one.split("，")))), SAYS.get(one, "(?!)")))
        so, please = ("", "") if one in FACTS else ("|那就?", "吧")
        return re.fullmatch(rf"((好的?|嗯+|行|对{so})[，,！! ]*)?([这那]只)?({ways})[啊呀啦哦{please}]*[^\w？?]*", said)
    hits = [one for one in options if fits(one)]
    return hits[0] if len(hits) == 1 else ""


def winding(loop):
    """已经在收尾了：脱战、把世界等级调回去。这时再叫一次停就是马上放手，等级留在低档。收到一半又暂停着的也算。"""
    return loop.phase in ("clean", "done") or loop.held and not loop.waiting or bool(loop.question and loop.question.key == KEEP)


def _left_at(loop):
    """叫停一趟打群落以后，世界等级停在哪。没动过的是空串。正在换的那几十秒里停的，点没点下去说不准（和 HuntLoop._drop 一样算）。"""
    from src.kibo.channel.scenes import TIER_NAMES
    was, now = loop.original, None if getattr(getattr(loop, "_doing", None), "name", "") == "set_tier" else loop.tier
    if not was or was == now:
        return ""
    return (f"打之前世界等级是「{TIER_NAMES[was - 1]}」，" + (f"现在停在「{TIER_NAMES[now - 1]}」" if now else "现在是第几档说不准")
            + "，不会自己调回去。告诉用户一声，他要调回去就用 set_difficulty。")


class Orders:
    """八样动作，参数和 tools.py 的表一样。两边自己给的：

    _place() 人在哪 (图, 底图 x, y) 或 None；_goal(话) 要去的一处 goto.Goal；_nests(图) 知道有几处有蛋；_book(图) 群落资料 hunt_plan.Book；
    _launch(actions.py 里的函数名, …) 开一趟，_errand_go(作业名, …) 交代作业，都返回空串或者没开始的缘故（WHY 里的编号）；
    _allowed() 风险勾都在不在；job() 手上在做什么 state.Job 或 None；
    _hunting() 正在打的那一趟的流程（hunt_loop.HuntLoop）或 None，_brewing() 要打、流程还没建起来（在开游戏、排单子）；
    _hold(停不停) 暂停、继续，_paused() 任务暂停着没有：流程手上那一步没走完，它自己还不知道；_halt() 马上停下，返回本来在不在做事。
    """
    packs = None            # 资料包在哪，空的是本机装的那份

    def _set_off(self, what, *given, **order):
        """开一趟。开始了返回 None，没开始返回怎么回话。"""
        try:
            why = self._launch(what, *given, **order)
        except ValueError as error:                             # 单子写得不对
            return _no(f"{str(error).rstrip('。')}。", "bad_params")
        return self._not_begun(why) if why else None

    def _not_begun(self, why):
        """没开始的回话。手上有别的事时要说清是哪一件：只说「已经在跑了」，听着像已经出发去做这一件了。"""
        if why == "held":
            return _no(f"没有开始。{kicked.why()}这个开始只能由用户自己在软件里点，你不能替他点。", why)
        if why != "busy":
            return _no(WHY.get(why, "现在不能开始。"), why)
        job = self.job()
        going = job is not None and job.state in ("running", "paused", "asking")
        if going and job.detail == CLOSING:
            return _no("刚叫停，还在收拾，这件事还没有开始。过几秒用同样的参数再调一次。", "soon")
        doing = f"正在{job.name}" if going else "手上正有事"
        end = "hunt_answer 填「收尾结束」收好尾" if going and job.name == "打群落" else "stop 停下它"        # 直接停的话等级留在低档
        return _no(f"这件事没有开始：软件{doing}，要等它做完。做到哪了用 get_state 看；用户不想等，才用 {end}再来。", why)

    def follow_route(self, route="", part=1, **_):
        name, part = MAPS.get(str(route).strip().removesuffix("整图").strip()), max(1, int(part or 1))
        if name is None:
            return _no(f"没有「{route}」这条路线。能跑的是：新芽山谷、弗利斯城邦、两图都跑。", "not_found")
        if part > 1 and name == BOTH:
            return _no("段号只管一张图：要接着跑，route 就写停下的那张；两张都从头跑，就别填 part。", "bad_params")
        if no := self._set_off("fly_map", name, part):
            return no
        return _begun((f"从第 {part} 段接着跑「{name}」了，整张跑完大约半小时。" if part > 1 else
                       f"开始跑「{name}」了，大约{'一小时' if name == BOTH else '半小时'}。") + SEE)

    def go_to(self, place="", **_):
        from src.kibo import goto
        try:
            goal = self._goal(place)
        except ValueError as error:
            return _no(str(error), "not_found")
        return self._set_off("go_to", goal) or _begun(f"出发去{goto.called(goal)}了{f'，会{goal.note}' if goal.note else ''}。到没到用 get_state 看，要停用 stop。")

    def pick_egg(self, region="", **_):
        from src.kibo import goto
        name = MAPS.get(str(region or BOTH).strip())
        if name is None:
            return _no(f"没有「{region}」这张图。能捡的是：新芽山谷、弗利斯城邦、两图都跑。", "not_found")
        known = sum(self._nests(code) for code, one in goto.REGIONS.items() if name in (one, BOTH))
        if not known:                                           # 一个都不知道，去了也是白开一趟游戏
            return _no(f"还不知道{'' if name == BOTH else name}哪里有蛋：先跑一趟图，路过时会认出来。「地图」上要是画着蛋，那几个是软件去不了的，要用户自己去捡。", "no_data")
        return self._set_off("fetch_eggs", name) or _begun(
            f"开始捡蛋了，{'两张图' if name == BOTH else name}知道有蛋的有 {known} 处，大约 {max(1, round(known * EGG_MIN))} 分钟。{SEE}")

    def hunt_species(self, name="", region="", minutes=60, who=0, **_):
        if not 0 < minutes <= 24 * 60:
            return _no("最多刷多久，要在 1 分钟到 24 小时之间。", "bad_params")
        if who not in (0, 1, 2, 3):
            return _no("who 只能填 1、2、3，是队伍里的几号位；用户没说谁打就别填。", "bad_params")
        try:
            order = self.prey(str(name).strip(), str(region or "").strip())
        except ValueError as error:
            return _no(str(error), "not_found")
        order |= {"who": int(who)} if who else {}
        return self._set_off("hunt", **order, hours=minutes / 60) or _begun(
            f"开始在{order['region']}打「{name}」了，{f'{who:g} 号位上场，' if who else ''}最多 {minutes:g} 分钟。{self._locked(order)}{self._how_long(name)}它会先把世界等级调低，也会停下来问用户：用户再问起时，先用 get_state 看它在不在等回话。"
            "不刷了用 hunt_answer 填「收尾结束」。")

    def _locked(self, order):
        """这几种只在做完主线以后才有的，要当面说：没做完的话白跑一趟，三处扑空它就自己停了。"""
        from src.kibo import goto, hunt_plan
        code = next((code for code, name in goto.REGIONS.items() if name == order["region"]), "")
        book = self._book(code) if code else None
        if book is None or not hunt_plan.past(book.spots, hunt_plan.pick(order["kinds"], False), order["sites"]):
            return ""
        return f"要告诉用户：它们要做完主线「{hunt_plan.LOCKED[code]}」才会出现，没做完的话那里是空的。"

    def _how_long(self, name):
        """要打多少只才出一只特殊的。小模型只复述最后一个工具说的话（12-23 考 gpt-6-luna，三回都漏了），所以开始的那句话里也带上。"""
        from src.kibo import odds
        try:
            again = odds.special_odds(name, root=self.packs)["data"]["respawn"]["one_in"]
            what = "轮" if re.fullmatch(r"群落 ?\d+", name) else "只"
            return f"要告诉用户：打掉重生的，平均 {again:.0f} {what}才出一只特殊的，多半要刷很多个小时。"
        except (LookupError, TypeError, ValueError, OSError):
            return ""

    def prey(self, name, region):
        """「水灵仔」「群落12」→ 单子上的 kinds、region、sites。没说哪张图，先看人在的那张有没有。认不出抛 ValueError，写着能怎么说。"""
        from src.kibo import goto
        from src.kibo.lineage import attackable
        from src.kibo.species_index import SPECIES
        if region and MAPS.get(region) not in goto.REGIONS.values():
            raise ValueError(f"「{region}」不能刷，只能是{'、'.join(goto.REGIONS.values())}。")
        here = self._place()
        books = {code: self._book(code) for code in sorted(goto.REGIONS, key=lambda code: not here or code != here[0])}
        if not any(books.values()):
            raise ValueError("这台电脑上没有群落资料，不知道去哪打。")
        site = re.fullmatch(r"群落 ?(\d+)", name)
        word = re.sub(r"异色|闪光|星彩|特殊|奇波|的", "", name).strip()
        wanted = {code for code, row in SPECIES.items() if row[0] in (name, word)}
        if not site and not wanted:
            near = get_close_matches(word, {row[0] for code, row in SPECIES.items() if attackable(code)}, 3, .5)
            raise ValueError(f"不认识「{name}」这种奇波。" + (f"名字相近的有：{'、'.join(near)}。" if near else "要写奇波的名字，或者群落编号，如 群落12。"))
        found = {}
        for code, book in books.items():
            for spot in book.spots if book else ():
                members = {kind for kind, _ in spot.members if attackable(kind)}
                if spot.kind == "群落" and (spot.site == f"群落{site[1]}" if site else members & wanted):
                    found.setdefault(goto.REGIONS[code], set()).update(members if site else members & wanted)
        where = MAPS[region] if region else next(iter(found), "")
        if not found.get(where):
            raise ValueError(f"{where or '两张图'}上没有能打的「{name}」" + (f"，{'、'.join(found)}有。" if found else "。"))
        return dict(kinds=sorted(found[where]), region=where, sites=(f"群落{site[1]}",) if site else ())

    def hunt_answer(self, answer="", **_):
        """用户的回话交给正在打的那一趟。没在问的时候认三句：暂停、继续、收尾结束。"""
        said, loop = str(answer).strip(" 「」『』“”\"'。"), self._hunting()
        if loop is None and not self._brewing():
            return _no("现在没有在打群落，没有话要回。", "not_found")
        if not self._allowed():
            return _no(WHY["risk"], "risk")
        if loop is None:
            if not DONE.fullmatch(said):
                return _no("还没开打：在开游戏、排单子，没有在问，也暂停不了。用户要先停一下，或者不想打了，就用 stop：世界等级还没有动过，停了不亏。", "bad_params")
            self._halt()
            return _begun("还没开打，已经停下了，世界等级没有动过。")
        question, closing, paused = loop.question, winding(loop), loop.waiting or self._paused()
        picked = _choice(said, question.options) if question else ""
        if not picked and DONE.fullmatch(said) and not (closing and question):
            if closing:
                if paused:
                    self._hold(False)
                return _begun(f"{'刚才收尾收到一半暂停着，现在接着收' if paused else '已经在收尾了'}，过一会儿用 get_state 看。")
            rare, job = (getattr(loop, "run", None) or {}).get("special"), self.job()
            loop.stop("用户说不刷了")
            if paused:                                          # 不解开的话，流程走到那里就停住，等级一直留在低档
                self._hold(False)
            if job is not None and job.detail == WAITING:       # 掉线重进，正等着他登录、看剧情
                return _begun(f"记下了，可它这会儿正等着用户：{job.more}。进了游戏才能把世界等级调回去再结束。用户不想等就用 stop，等级会留在现在这一档。")
            return _begun(f"在收尾了：停手，把世界等级调回去再结束，一两分钟。{'那只特殊奇波还没处理，它可能会再问一次等级调不调回去。' if rare else ''}好了没有用 get_state 看。")
        if question:
            asks = f"它问的是：{question.text}只能回：{'、'.join(f'「{one}」' for one in question.options)}。用户已经说明白了的，把那一句照原样填；还没弄完、说不准的，先问他，别替他选。"
            if picked and loop.reply(picked, question.key):
                if paused:                                      # 暂停着的流程一步都不走，光回话没有动静
                    self._hold(False)
                return _begun(f"告诉它了：{picked}。{'刚才暂停着，现在也接着做了。' if paused else ''}接下来怎么样用 get_state 看。")
            if said == "继续" and paused:
                self._hold(False)
                return _begun(f"不暂停了，可它还在等回话。{asks}")
            return _no(asks, "bad_params")
        if said in ("暂停", "继续"):
            self._hold(said == "暂停")
            doing, enough = ("收尾", "不想让它收了就用 stop，世界等级留在现在这一档") if closing else ("打", "不打了就填「收尾结束」")
            then = "世界等级不会调回去" if closing else "先把世界等级调回去再停"
            return _begun(f"暂停了，角色停在原地。要接着{doing}就填「继续」。放着不管 30 分钟会自己停下，那时{then}；{enough}。"
                          if said == "暂停" else f"接着{doing}了。")
        return _no("它现在没有在问。能填的只有：暂停、继续、收尾结束。", "bad_params")

    def look_over(self, what="", region="", **_):
        name, then = LOOK_OVER[what]
        return self._chore(name, then, region if name == "difficulty_read" else None)

    def set_difficulty(self, tier="", region="", **_):
        from src.kibo.channel import scenes
        from src.kibo.channel.tier import level_of
        if (level := level_of(tier)) is None:
            return _no(f"没听懂「{tier}」是第几档，请说清楚要第几档。一共 7 档：{'、'.join(f'{x.level} {x.name}' for x in scenes.TIERS)}。", "bad_params")
        return self._chore("difficulty_set", "", region, doing=f"把{{}}世界等级换成第 {level} 档「{scenes.TIER_NAMES[level - 1]}」", level=level)

    def _chore(self, name, then, region=None, doing="", **options):
        """交代一件作业。region 是 None 的跟哪张图无关，空的是现在所在的那张；then 是做完接着用哪个工具；doing 是回话里怎么说，{} 填哪张图。"""
        from src.kibo.channel import work
        from src.kibo.channel.knowledge import MAPS as SCENES, find_map
        if region is not None:
            scene = find_map(region) if region else None
            if region and scene is None:
                return _no(f"没有「{region}」这张图。能看的是：{'、'.join(n for _, n in SCENES.values())}。", "bad_params")
            options["region"] = SCENES[scene][1] if scene else ""
        if why := self._errand_go(name, **options):
            return self._not_begun(why)
        where = f"{options['region']}的" if options.get("region") else ""
        return _begun(f"开始{doing.format(where) or work.KINDS[name].title}了，大约 {work.KINDS[name].minutes} 分钟。做到哪了用 get_state 看"
                      + (f"，看完再用 {then}。" if then else "，结果也在那里。"))

    def stop(self, **_):
        from src.kibo.channel.knowledge import reply
        left = _left_at(loop) if (loop := self._hunting()) else ""             # 停下以后流程就没了，先记着
        stopped = self._halt()
        return reply(True, "停下了，按键都松开了。" + left if stopped else "本来就没有在做什么。", {"status": "stopped"})


def said_after(text):
    """停下来时的原话是写给界面看的，请他「再点继续」。告诉 AI 的时候这一趟已经结束了，没有「继续」可点。"""
    return text.replace("再点继续", "再重新开始")


def waiting_job(name, asks):
    """还没进大世界，停在登录、剧情那里等用户动手。asks 是请他做什么（game_launcher.ASKS 里的一句）。"""
    from src.kibo.channel.state import Job
    return Job(name, WAITING, more=asks)


def errand_job(title, said, report):
    """交代下去的一件作业，说成 state.Job。report 是 None 就是还在做。"""
    from src.kibo.channel.state import Job
    if report is not None:
        return Job(title, "", "done" if report.ok else "failed", result=report.text)
    return waiting_job(title, said) if said in ASKS else Job(title, said)


def booting(step="", doing=""):
    """还没起飞的时候在做哪一步：(一句, 细的)。doing 是任务自己写的「正在做」，如「核对游戏设置：正在看设置里的「图像」」；step 是界面认出来的（ui_state.Facts.step）。
    游戏早开着的，别说成正在打开游戏：AI 照着念给用户，听着像卡住了。"""
    if doing:
        what, _, more = doing.partition("：")
        return what, more
    return {"locate": "正在准备起飞", "world": "正在进到大世界"}.get(step, "正在打开游戏"), ""


def trip_job(name, phase, progress="", loop=None, ended=None, asks="", boot=booting()):
    """捡蛋、打群落、去某个地方这三种趟，说成 state.Job。phase 是 boot 还没起飞、run、pause、stopping；loop 是打群落的流程；
    ended 是完了以后的 (成没成, 怎么说的)；asks 见 waiting_job，没在等是空的；boot 见 booting。"""
    from src.kibo.channel.state import Job
    if ended is not None:
        return Job(name, "", "done" if ended[0] else "failed", result=ended[1].removeprefix("跑完了："))          # 前面还要写「上次结果：」
    if phase == "stopping":
        return Job(name, CLOSING)
    if loop and loop.phase == "paused" and not loop.message.startswith(OWN_PAUSE):      # 血量低、有个窗口不敢点：它自己停下来等人的，要让用户知道等什么
        return Job(name, "", "asking", ask=f"能回的是「继续」「收尾结束」。它停下来等用户：{loop.message}")
    if question := loop and loop.question:
        rare = (getattr(loop, "run", None) or {}).get("special")            # 有的问题只说「调高以后它还在不在」，没说「它」是什么
        lead = f"{'碰到今天早先标过的那只' if rare.get('old') else '出了一只'}{rare['kind']}奇波，已经停手。" if rare and f"{rare['kind']}奇波" not in question.text else ""
        still = "现在还暂停着，回了话就接着做。" if phase == "pause" else ""
        return Job(name, "", "asking", ask=f"能回的是「{'」「'.join(question.options)}」。{still}它问：{lead}{question.text}")          # 字数不够时先删后面：能回哪几句不能丢
    if asks:
        return waiting_job(name, asks)
    state = "paused" if phase == "pause" else "running"
    if phase == "boot":
        return Job(name, boot[0], state, more=boot[1])
    first, _, more = progress.partition("，")
    where, _, egg = first.partition(" ")
    if name in ("捡蛋", "捡宝箱") and egg:                                  # 「新芽山谷 第 3/14 个蛋」
        return Job(name, egg, state, more=f"在{where}")
    return Job(name, first.removeprefix("去"), state, more=more)
