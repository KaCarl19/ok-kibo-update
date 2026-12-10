# 宣传片工具

在项目根目录运行。使用本机 Python、项目现有 Python 包、微软雅黑和 PATH 中的 FFmpeg / FFprobe。需要本机 `maps/cache/`、`maps/poi/` 和 `samples/hud_topleft_2560.png`。

```powershell
$promoWork = Join-Path $env:TEMP 'apbettermap-promo'
New-Item -ItemType Directory -Force $promoWork
python tools/video/bgm.py --out "$promoWork/bgm.wav"
python tools/video/cards.py --out "$promoWork/cards" --banner
python tools/video/demo_record.py --out "$promoWork/demo"
python tools/video/calib_card.py --out "$promoWork/calibration.mp4"
Copy-Item tools/video/config.json "$promoWork/config.json"
```

录制窗口保持无激活，优先在离屏位置抓取。若驱动无法返回完整客户区，会尝试放到主屏右侧和其他窗口下方。也可使用 `--position X Y` 指定另一块屏幕的坐标。录制只抓取地图客户区，截图写入 `docs/`。

审阅游戏原片后填写临时配置。路径可用绝对路径，也可相对于配置文件。将 `game` 设为 2560×1440 游戏原片，`demo_dir` 设为 `demo`，`calibration` 设为 `calibration.mp4`。可将 `bgm` 设为 `bgm.wav`，留空时合成器会自动生成配乐。

把占位选段替换成已确认只出现游戏和地图的时间范围，合计约 18 秒。逐段查看首尾，避开切屏、桌面、通知以及露出其他个人信息的画面。合成器会遮挡每个游戏选段的左下角 HUD。可在合适的短选段上添加 `"zoom": true`，放大右侧地图。游戏选段之间直接切换，标题、游戏段落、界面演示、校准和片尾之间使用 0.4 秒淡化。

```powershell
python tools/video/compose.py --config "$promoWork/config.json" --out "$promoWork/promo.mp4"
```

默认更新 `docs/demo.gif`，也可用 `--gif` 把预览写到临时目录。成片与原始录制均保存在临时工作目录。
