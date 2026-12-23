"""可选的 PC 菜单同帧读屏。输入与输出均由工作线程独占，原全图始终优先。"""
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from copy import copy
from threading import Lock, local
import time

import cv2
import numpy as np

from src.kibo.game_launcher import resource_prompt
from src.kibo.mesh_station import _world_actions, _world_image, _world_text, world
from src.kibo.patrol_mesh.apc_flight import finite, require


def _compile(engine, *, threads=6):
    import openvino as ov
    require(type(threads) is int and threads in (4, 6)
            and not engine.use_angle_cls and not engine.args.save_crop_res and engine.drop_score == .5
            and engine.text_recognizer.rec_batch_num == 6, "读屏引擎参数不符")
    core, models = ov.Core(), []
    for part in (engine.text_detector, engine.text_recognizer):
        require(part.is_openvino and not part.is_npu and not part.force_shape, "需要动态 CPU 模型")
        net = core.read_model(part.model_dir)
        net.reshape({net.inputs[0].any_name: [-1, 3, -1, -1]})
        model = core.compile_model(net, "CPU", dict(
            INFERENCE_NUM_THREADS=threads, NUM_STREAMS=1, CPU_RUNTIME_CACHE_CAPACITY=16,
            ENABLE_CPU_PINNING=False, ENABLE_HYPER_THREADING=False, SCHEDULING_CORE_TYPE="PCORE_ONLY",
            PERFORMANCE_HINT="LATENCY", INFERENCE_PRECISION_HINT="f32"))
        require(model.get_property("INFERENCE_PRECISION_HINT") == ov.Type.f32
                and model.get_property("INFERENCE_NUM_THREADS") == threads and model.get_property("NUM_STREAMS") == 1
                and str(model.get_property("SCHEDULING_CORE_TYPE")).endswith("PCORE_ONLY")
                and len(model.inputs) == len(model.outputs) == 1
                and model.inputs[0].any_name == part.session.inputs[0].any_name, "CPU 引擎配置不符")
        models.append(model)
    return models


def _normalize(op):
    require(type(op).__name__ == "NormalizeImage" and op.mean.shape == op.std.shape == (1, 1, 3),
            "读屏预处理变化")
    pixels = np.arange(256, dtype=np.uint8)[None, :, None].repeat(3, 2)
    table = op({"image": pixels})["image"]
    require(table.shape == pixels.shape and table.dtype == np.float32 and np.isfinite(table).all(),
            "归一化格式变化")
    table.setflags(write=False)
    probe = np.stack([np.roll(pixels[0, :, 0], i) for i in (0, 11, 101)], axis=1).reshape(16, 16, 3)
    require(cv2.LUT(probe, table).tobytes() == op({"image": probe})["image"].tobytes(), "归一化结果不一致")

    def apply(data):
        x = data["image"]
        require(x.dtype == np.uint8 and x.ndim == 3 and x.shape[2] == 3, "读屏图像格式变化")
        data["image"] = cv2.LUT(x, table)
        return data
    return apply


def _worker(engine, models):
    lane = copy(engine)
    for key, model in zip(("text_detector", "text_recognizer"), models, strict=True):
        part = copy(getattr(engine, key))
        require(callable(getattr(part, "_run_openvino_async", None)), "读屏后端变化")

        def infer(feed, request=model.create_infer_request()):
            x, = feed.values()
            require(x.dtype == np.float32 and x.flags.c_contiguous, "读屏张量条件不符")
            return [request.infer(feed, share_inputs=False, share_outputs=False)[0]]

        part._run_openvino_async = infer
        setattr(lane, key, part)
    ops = lane.text_detector.preprocess_op = list(lane.text_detector.preprocess_op)
    ops[1] = _normalize(ops[1])
    return lane


def _labels(rows):
    require(isinstance(rows, (list, tuple)), "识字结果缺失")
    labels = []
    for _, (text, score) in rows:
        require(type(text) is str and isinstance(score, (float, int, np.floating))
                and type(score) is not bool and 0 <= score <= 1, "识字分数无效")
        labels.append((text, score))
    return labels


class MenuOCR:
    """在独占阶段、静止采样之前建立并预热。关闭由外层 ExitStack 保证。"""
    def __init__(self, engine, *, deadline=None, dedicated=False):
        require(type(dedicated) is bool and (deadline is None or finite(deadline)), "现场读屏参数无效")
        self.deadline = deadline
        self.engine, self.models = engine, _compile(engine)
        self.local, self.lock = local(), Lock()
        self.pending, self.workers = (), []
        self.full_pool = None
        if dedicated:
            # 单独绑定模型和工作线程。局部两次推理仍各读原图，不跨帧复用任何结果。
            crops = _compile(engine, threads=4)
            self.pool = ThreadPoolExecutor(1, thread_name_prefix="menu_bar",
                                           initializer=self._bind, initargs=(crops,))
            self.full_pool = ThreadPoolExecutor(1, thread_name_prefix="menu_full",
                                                initializer=self._bind, initargs=(self.models,))
        else:
            self.pool = ThreadPoolExecutor(2, thread_name_prefix="menu_ocr")

    def _bind(self, models):
        self.local.models = models

    def close(self):
        try:
            self.pool.shutdown(wait=True, cancel_futures=True)
        finally:
            if self.full_pool is not None:
                self.full_pool.shutdown(wait=True, cancel_futures=True)
        self.workers.clear()
        self.pending = ()

    def _read(self, image, end):
        require(time.perf_counter() <= end, "开菜单识字前已过期")
        if not hasattr(self.local, "lane"):
            models = self.models if self.full_pool is None else self.local.models
            self.local.lane = _worker(self.engine, models)
            self.workers.append(self.local.lane)
        result = _labels(self.local.lane.ocr(image, cls=False)[0])
        require(time.perf_counter() <= end, "开菜单识字已过期")
        return result

    def _three(self, frame, end, *, during=None):
        require(self.lock.acquire(False), "开菜单识字占用中")
        jobs = []
        try:
            require(all(j.done() for j in self.pending), "上一组识字未结束")
            h, w = frame.shape[:2]
            require(frame.dtype == np.uint8 and frame.shape == (h, w, 3) and h >= 720 and w*9 == h*16,
                    "动作栏画幅不符")
            bar = frame[round(h*.45):round(h*.82), -round(h*.45):]
            double = cv2.resize(bar, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            double.setflags(write=False)
            for image in (frame, double, bar):
                pool = self.full_pool if image is frame and self.full_pool is not None else self.pool
                jobs.append(pool.submit(self._read, image, end))
            if during is not None:
                during()
            done, pending = wait(jobs, timeout=max(0., end-time.perf_counter()), return_when=FIRST_EXCEPTION)
            for f in done:
                f.result()
            require(not pending and time.perf_counter() <= end, "开菜单识字未按时完成")
            return jobs[0].result(), ((bar, jobs[2].result()), (double, jobs[1].result()))
        finally:
            for f in jobs:
                f.cancel()
            if jobs:
                self.pending = tuple(f for f in jobs if not f.done())
            self.lock.release()

    def warm(self, window, remaining):
        # 不读取用户画面。预热结果从不进入定位、动作判断或证明。
        _, w, h = window
        require(finite(remaining) and remaining > 0, "预热已过期")
        end = time.perf_counter() + remaining
        image = np.full((h, w, 3), 55, np.uint8)
        for i in range(6):
            cv2.putText(image, "Menu 100", (w-round(.32*h), round((.49+.055*i)*h)),
                        cv2.FONT_HERSHEY_SIMPLEX, h/1350, (255, 255, 255), 2, cv2.LINE_AA)
        image.setflags(write=False)
        self._three(image, end)

    def check(self, frame, frames, fresh, stamp, start):
        """从取帧前的三钟起点复核全程与相邻间隔，不从 OCR 开始重新计时。"""
        require(finite(*start) and start[0] <= fresh.frame and start[1] <= stamp
                and frame.shape[1::-1] == frames.window[1:], "取帧时间或尺寸变化")
        budget = .65 if self.deadline is None else min(.65, self.deadline-start[1])
        end = start[2]+budget
        snapshot = frame.copy()
        snapshot.setflags(write=False)
        binding = frames.session, frames.source, frames.window
        previous = start

        def current():
            nonlocal previous
            require(binding == (frames.session, frames.source, frames.window)
                    and type(frames.generation) is int and frames.generation == fresh.generation,
                    "开菜单期间原生绑定变化")
            require(np.array_equal(frame, snapshot), "开菜单前画面已变化")
            wall, clock, now = frames.wall(), frames.clock(), time.perf_counter()
            require(finite(wall, clock, now, end, stamp) and fresh.received <= wall <= fresh.frame+.65
                    and stamp <= clock <= stamp+.65 and now <= end
                    and (self.deadline is None or clock < self.deadline), "开菜单前新定位已过期")
            for base in (start, previous):
                spans = [a-b for a, b in zip((wall, clock, now), base)]
                require(min(spans) >= 0 and max(spans)-min(spans) <= .025, "开菜单期间时钟变化")
            previous = wall, clock, now
            return wall

        current()
        flight_keys = None

        def inspect():
            nonlocal flight_keys
            flight_keys = _world_image(snapshot)

        if self.full_pool is None:
            full, crops = self._three(snapshot, end)
        else:
            full, crops = self._three(snapshot, end, during=inspect)
            require(type(flight_keys) is bool, "同帧动作核对未完成")
        visible = [text for text, score in full if score >= .50]
        require(visible and not resource_prompt(visible), "全图文字缺失或游戏资源未更新")
        remaining = iter(crops)

        def labels(image):
            item = next(remaining, None)
            require(item is not None and np.array_equal(image, item[0]), "动作栏画面或顺序变化")
            return item[1]

        # 不合并三路文字。全图缺少星结时，只有原 world 能向这两个精确图块索取补证。
        text = "".join(visible)
        if self.full_pool is None:
            world(snapshot, text, recognize=labels)
        else:
            _world_actions(snapshot, _world_text(text), flight_keys, labels)
        current()
        return current
