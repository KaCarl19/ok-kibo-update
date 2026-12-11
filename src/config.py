import os

# 1.0.0 安装包实测：部分电脑的 Windows 根证书不全，检查更新访问 GitHub 报 CERTIFICATE_VERIFY_FAILED。
# 补上 certifi 的根证书（Windows 系统证书仍会一并加载）；玩家自己设了 SSL_CERT_FILE 时不覆盖。
try:
    import certifi
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
except ImportError:
    pass

import numpy as np
from ok import ConfigOption

from src.ui import ok_patches

ok_patches.apply()

def launcher_for(path):
    """游戏 exe → 官方启动器；找不到启动器就不自动启动（返回 None，ok 会提示手动打开游戏）。"""
    from pathlib import Path
    from src.kibo.game_launcher import GAME_NAMES, launcher_path
    if not path or Path(path).name.lower() not in GAME_NAMES:
        return path
    found = launcher_path(path)
    return str(found) if found else None


version = "v1.0.7"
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
        'exe': ['AzurPromilia.exe', 'AzurPromiliaJP.exe'],  # 蓝色星原：旅谣 国服 / 日服
        # optional, if set, will search the exe only
        'hwnd_class': 'UnityWndClass',
        'interaction': ['Pynput', 'PostMessage', 'Genshin', 'PyDirect','ForegroundPostMessage'], # Genshin:某些操作可以后台, 部分游戏支持 PostMessage:可后台点击, 极少游戏支持 ForegroundPostMessage:前台使用PostMessage Pynput/PyDirect:仅支持前台使用
        'capture_method': ['WGC', 'BitBlt_RenderFull', 'BitBlt'],  # Windows版本支持的话, 优先使用WGC, 否则使用BitBlt_Full. 支持的capture有 BitBlt, WGC, BitBlt_RenderFull, DXGI
        'check_hdr': False, #当用户开启AutoHDR时候提示用户, 但不禁止使用
        'force_no_hdr': False, #True=当用户开启AutoHDR时候禁止使用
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
        'resize_to': [(2560, 1440), (1920, 1080), (1600, 900), (1280, 720)], #可选, 如果非16:9自动缩放为 resize_to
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
        '<p><b>ok-kibo 完全免费、开源。</b>地图功能只读取屏幕截图；跑图功能使用键鼠模拟，'
        '需自行勾选「我已了解键鼠模拟的封号风险」后才会运行，风险自负。本软件不触碰任何付费内容。</p>'
        '<p><b>支持作者</b>：如果 ok-kibo 帮到了你，欢迎赞助支持后续开发——'
        '国内 <a href="https://ifdian.net/a/kacarl">爱发电</a>，'
        '海外 <a href="https://github.com/sponsors/KaCarl19">GitHub Sponsors</a>。'
        '赞助者每月可参与新功能投票，决定下一个做什么。赞助不购买任何功能，软件对所有人免费。</p>'
        '<p>本软件基于 <a href="https://github.com/ok-oldking/ok-script">ok-script</a> 开发；'
        '以 Apache-2.0 + Commons Clause 发布，禁止出售本软件。</p>'
    ),
    'screenshots_folder': "screenshots", #截图存放目录, 每次重新启动会清空目录
    'gui_title': 'ok-kibo',  #窗口名
    'template_matching': { # 可选, 如使用OpenCV的模板匹配
        'coco_feature_json': os.path.join('assets', 'coco_annotations.json'), #coco格式标记, 需要png图片, 在debug模式运行后, 会对进行切图仅保留被标记部分以减少图片大小
        'default_horizontal_variance': 0.002, #默认x偏移, 查找不传box的时候, 会根据coco坐标, match偏移box内的
        'default_vertical_variance': 0.002, #默认y偏移
        'default_threshold': 0.8, #默认threshold
    },
    'version': version, #版本
    'my_app': ['src.globals', 'Globals'], #可选. 全局单例对象, 可以存放加载的模型, 使用og.my_app调用
    'custom_tabs': [['src.ui.GuideTab', 'GuideTab'], ['src.ui.MapTab', 'MapTab'], ['src.ui.ChildAppsTab', 'ChildAppsTab']],
    'onetime_tasks': [  # 用户点击触发的任务
        ["src.tasks.KiboRouteTask", "KiboRouteTask"],
        ["src.tasks.RecordRouteTask", "RecordRouteTask"],
        ["src.tasks.AIControlTask", "AIControlTask"],
        ["ok", "DiagnosisTask"],
    ],
}
