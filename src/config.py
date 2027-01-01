import os

# 识字引擎每见到一种大小的图就现编一批代码，底下的算子库默认攒着 1024 份，读上几十种大小就占掉将近 1 GB。
# 减到 256 份，常看的那些画面照样装得下，不用重编；认出来的字一个不变。约定见 docs/spec/memory.md。
os.environ.setdefault("ONEDNN_PRIMITIVE_CACHE_CAPACITY", "256")

# 识字引擎 OpenVINO 自带一个统计，每次打开软件都往谷歌发一条，没问过用户。当它没装，引擎自己会换成空的，识字不受影响。
import sys
sys.modules.setdefault("openvino_telemetry", None)

# 1.0.0 安装包实测：部分电脑的 Windows 根证书不全，检查更新访问 GitHub 报 CERTIFICATE_VERIFY_FAILED。
# 补上 certifi 的根证书（Windows 系统证书仍会一并加载）；玩家自己设了 SSL_CERT_FILE 时不覆盖。
try:
    import certifi
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
except ImportError:
    pass

import numpy as np
from ok import ConfigOption

from src.kibo.game_locale import GAME_EXES, game_exe
from src.ui import ok_patches

ok_patches.apply()

def dev_tasks(user_data=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'user_data')):
    """「三维路线预检」只对开发有用：要的地形资料别人电脑上没有，点了只会报缺文件，里面的话也不是写给用户看的。有那份资料才摆进任务列表。"""
    return [["src.tasks.MeshPlanTask", "MeshPlanTask"]] if os.path.isdir(os.path.join(user_data, 'terrain_local')) else []

def launcher_for(path):
    """游戏 exe → 官方启动器；找不到启动器、玩的是外服、认不出是哪个服的，不自动启动（返回 None，ok 会提示手动打开游戏）。"""
    from pathlib import Path
    from src.kibo import game_version
    from src.kibo.game_launcher import launcher_path, refusal
    from src.kibo.servers import of_game
    if not path or not game_exe(Path(path).name):
        return path
    if refusal(of_game(path), game_version.chosen()):
        return None
    found = launcher_path(path)
    return str(found) if found else None


version = "v1.3.0"
#不需要修改version, Github Action打包会自动修改

gui_config = {
    'type': 'qt',
    'window_size': {
        'width': 1200,
        'height': 800,
        'min_width': 600,
        'min_height': 450,
    },
}
key_config_option = ConfigOption('Game Hotkey Config', { #全局配置示例
    'Echo Key': 'q',
    'Liberation Key': 'r',
    'Resonance Key': 'e',
    'Tool Key': 't',
}, description='In Game Hotkey for Skills')


def make_bottom_right_black(frame): #可选. 某些游戏截图时遮挡UID使用
    """
    Changes a portion of the frame's pixels at the bottom right to black.

    Args:
        frame: The input frame (NumPy array) from OpenCV.

    Returns:
        The modified frame with the bottom-right corner blackened.  Returns the original frame
        if there's an error (e.g., invalid frame).
    """
    try:
        height, width = frame.shape[:2]  # Get height and width

        # Calculate the size of the black rectangle
        black_width = int(0.13 * width)
        black_height = int(0.025 * height)

        # Calculate the starting coordinates of the rectangle
        start_x = width - black_width
        start_y = height - black_height

        # Create a black rectangle (NumPy array of zeros)
        black_rect = np.zeros((black_height, black_width, frame.shape[2]), dtype=frame.dtype)  # Ensure same dtype

        # Replace the bottom-right portion of the frame with the black rectangle
        frame[start_y:height, start_x:width] = black_rect

        return frame
    except Exception as e:
        print(f"Error processing frame: {e}")
        return frame

config = {
    'custom_tasks':True, # enable creating and editing custom tasks
    'debug': False,  # Optional, default: False
    'gui': gui_config,
    'config_folder': 'configs', #最好不要修改
    'global_configs': [key_config_option],
    'gui_icon': 'icons/icon.png', #窗口图标, 最好不需要修改文件名
    'wait_until_before_delay': 0,
    'wait_until_check_delay': 0,
    'wait_until_settle_time': 0, #调用 wait_until时候, 在第一次满足条件的时候, 会等待再次检测, 以避免某些滑动动画没到预定位置就在动画路径中被检测到
    'ocr': { #可选, 使用的OCR库
        'lib': 'onnxocr',
        'auto_simplify': True, #自动繁体转简体, 需要ppocrv5等可以识别繁体的库
        'params': {
            'use_openvino': True,
        }
    },
    'windows': {  # Windows游戏请填写此设置
        'exe': GAME_EXES,  # 蓝色星原：旅谣 国服 / 日服
        # optional, if set, will search the exe only
        'hwnd_class': 'UnityWndClass',
        'interaction': ['Pynput', 'PostMessage', 'Genshin', 'PyDirect','ForegroundPostMessage'], # Genshin:某些操作可以后台, 部分游戏支持 PostMessage:可后台点击, 极少游戏支持 ForegroundPostMessage:前台使用PostMessage Pynput/PyDirect:仅支持前台使用
        'capture_method': ['WGC', 'BitBlt_RenderFull', 'BitBlt'],  # Windows版本支持的话, 优先使用WGC, 否则使用BitBlt_Full. 支持的capture有 BitBlt, WGC, BitBlt_RenderFull, DXGI
        'require_bg': False, # 跑图需要前台输入
        # 游戏必须从官方启动器启动（直接运行 exe 会被拒绝）：ok 自动开游戏时改为打开同目录的启动器。Claude 2026-12-10
        'calculate_pc_exe_path': launcher_for,
    },
    # 子会话：游戏在本机嵌套远程桌面会话里跑，截图和键鼠都在子会话内完成，不占用主人的鼠标键盘。
    # 截图方式选 ChildSession 才生效；登录密码由玩家自己在「子会话」页输入（存 Windows 凭据管理器）。
    'child_session': {'resolution': (1920, 1080)},
    # 游戏只有 PC 版，不配置 adb，ok 就不扫描模拟器/手机（1.0.0 安装包实测：装了 MuMu 的电脑首次启动会默认选成模拟器）。
    # 'browser': {  # 浏览器游戏请填写此设置；windows、adb、browser 至少配置一个，也可以同时配置多个
    #     'url': 'https://example.com/game',
    #     'nick': 'Browser',
    #     'resolution': (1280, 720),
    # },
    'start_timeout': 120,  # default 60
    'supported_resolution': {
        'ratio': '16:9', #支持的游戏分辨率
        'min_size': (1280, 720), #支持的最低游戏分辨率
        'resize_to': [(1920, 1080), (2560, 1440), (1600, 900), (1280, 720)], #可选, 如果非16:9自动缩放为 resize_to。先挑测过的那个大小（docs/spec/tested.md）
    },
    'links': { # 关于里显示的链接；交流群待主人提供后再加。赞助走 GitHub Sponsors（主人 2026-12-10 开通）
            'default': {
                'github': 'https://github.com/KaCarl19/ok-kibo',
                'share': '下载 ok-kibo：https://github.com/KaCarl19/ok-kibo',
                'faq': 'https://github.com/KaCarl19/ok-kibo',
                'sponsor': 'https://github.com/sponsors/KaCarl19',
            },
            'zh_CN': {  # 简体中文界面：赞助走爱发电（微信/支付宝），其他语言走 GitHub Sponsors
                'github': 'https://github.com/KaCarl19/ok-kibo',
                'share': '下载 ok-kibo：https://github.com/KaCarl19/ok-kibo',
                'faq': 'https://github.com/KaCarl19/ok-kibo',
                'sponsor': 'https://ifdian.net/a/kacarl',
            },
        },
    # 「关于」页正文（ok 显示在「免责声明」一栏，支持简单 HTML）。赞助内容主人 2026-12-10 要求放进软件。
    'about': (
        '<p><b>ok-kibo 完全免费，代码公开。</b>地图只看游戏画面。自动跑图、捡蛋、反复打奇波、让 AI 操作会替你按键盘、动鼠标，有封号风险，'
        '要你自己勾选「我已了解键鼠模拟的封号风险」才会开始。默认不碰任何花钱的画面。</p>'
        '<p><b>支持作者</b>：如果 ok-kibo 帮到了你，欢迎赞助支持后续开发——'
        '国内 <a href="https://ifdian.net/a/kacarl">爱发电</a>，'
        '海外 <a href="https://github.com/sponsors/KaCarl19">GitHub Sponsors</a>。'
        '赞助者每月可参与新功能投票，决定下一个做什么。赞助不购买任何功能，软件对所有人免费。</p>'
        '<p>本软件基于 <a href="https://github.com/ok-oldking/ok-script">ok-script</a> 开发；'
        '按 ok-kibo 使用许可发布：免费使用，不能改成别的软件再发布，不能出售。</p>'
    ),
    'screenshots_folder': "screenshots", #截图存放目录, 每次重新启动会清空目录
    'gui_title': 'ok-kibo',  #窗口名
    'kibo_start_page': True,
    'template_matching': { # 可选, 如使用OpenCV的模板匹配
        'coco_feature_json': os.path.join('assets', 'coco_annotations.json'), #coco格式标记, 需要png图片, 在debug模式运行后, 会对进行切图仅保留被标记部分以减少图片大小
        'default_horizontal_variance': 0.002, #默认x偏移, 查找不传box的时候, 会根据coco坐标, match偏移box内的
        'default_vertical_variance': 0.002, #默认y偏移
        'default_threshold': 0.8, #默认threshold
    },
    'mirrorchyan_rid': 'ok-kibo', # Mirror酱 的项目编号。现在用的框架（3.0.19）还没有人读它，新框架的「关于」页靠它给出填 CDK 的地方
    'version': version, #版本
    'my_app': ['src.globals', 'Globals'], #可选. 全局单例对象, 可以存放加载的模型, 使用og.my_app调用
    # 2026-12-23 从界面上拿掉的五页：早期的查询和演算工具，要用的地形资料只在开发的电脑上，别人打开是空的，新界面也都接过去了。
    #   DailyPatrolTab 奇波栖息地 → 大地图「搜索与图层」加「去这里」；HabitatCycleTab 定点蹲守 → 反复打奇波；
    #   EggsTab 捡蛋点 → 大地图「去捡蛋」；GatherTab 野外材料，只查不采，没有接到别处；RoutePlanTab 自定义路线 → 大地图「画路线」（存、改名、删、飞都在那里）。
    # 代码、登记表里的编号、存过的摆法都留着。想加回哪一页，在下面写回那一行就行，别处不用动：
    #   ['src.ui.PatrolFeatureTabs', 'DailyPatrolTab'], ['src.ui.PatrolFeatureTabs', 'HabitatCycleTab'],
    #   ['src.ui.PatrolFeatureTabs', 'EggsTab'], ['src.ui.PatrolFeatureTabs', 'RoutePlanTab'], ['src.ui.PatrolFeatureTabs', 'GatherTab'],
    'custom_tabs': [['src.ui.HomeTab', 'HomeTab'],
                    ['src.ui.MapTab', 'MapTab'],
                    ['src.ui.AgentPanel', 'AgentPanel'],
                    ['src.ui.ChildAppsTab', 'ChildAppsTab']],
    'onetime_tasks': [  # 用户点击触发的任务
        ["src.tasks.KiboRouteTask", "KiboRouteTask"],  # 任务页一打开就选中第一个
        *dev_tasks(),
        ["src.tasks.AIControlTask", "AIControlTask"],
        ["src.tasks.RecordRouteTask", "RecordRouteTask"],
        ["ok", "DiagnosisTask"],
    ],
}
