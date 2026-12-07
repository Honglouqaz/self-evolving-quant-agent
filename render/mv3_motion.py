#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mv3_motion.py —— 镜头运动导演层（L1 动态化）

为什么要有它（用户 2026-12-06：「不单单是幻灯片一样的读内容和截图，加入视频的动态渲染」）：
- 原来所有镜头都用同一个「中心缓慢推近 1.00→1.10」，看两分钟就腻，而且方向与画面内容无关；
- 真正的剪辑语言是：**靠内容决定运镜**——人/特写推进、数据缓冲出、风景横移、标题上浮。
所以这里做三件事：
  1. 按画面语义选运镜（不是随机，也不是全片一个）；
  2. 同一种运镜也带缓动（线性移动在镜头上像机器在滑动，要 ease-out）；
  3. 提供"入场"微动效（前 8% 时长轻微加速落定），让每个镜头起手有重量。

ffmpeg 实现要点（踩过的坑写在代码里）：
- 必须 `d=1` + 输入 `-loop 1`，否则 zoompan 会把每一输入帧再展开 d 帧（实测成片只到一半）；
- 预放大 1.14× 再 zoompan，避免边缘露黑；
- 用 `on`（输出帧序号）而不是 `t` 做进度，zoompan 里 `t` 不可靠；
- 缓动用 `on/(N)` 的平方根近似 ease-out，纯线性像机器滑动。

用法（内部 API）：
    from mv3_motion import pick_motion, motion_filter
    kind = pick_motion(text, idx)
    vf   = motion_filter(kind, dur, W, H, fps=25)
"""
from __future__ import annotations

import hashlib
import re

# 运镜种类
ZOOM_IN = "zoom_in"        # 中心推进：适合人物、图表特写、重点结论
ZOOM_OUT = "zoom_out"      # 中心拉远：适合开场、全景、数据总览
PAN_LR = "pan_lr"          # 左→右横移：适合长图、表格、列表
PAN_RL = "pan_rl"          # 右→左横移：适合与上一镜反向，制造节奏
DIAG_TL = "diag_tl"        # 左上漂移：适合风景/背景类
TILT_DOWN = "tilt_down"    # 上→下纵移：适合长截图、时间线

ALL = (ZOOM_IN, ZOOM_OUT, PAN_LR, PAN_RL, DIAG_TL, TILT_DOWN)

# 语义 → 运镜。关键词命中优先，保证"运镜跟内容走"
_RULES = (
    (("数据", "统计", "涨幅", "跌幅", "占比", "亿", "万", "%", "倍", "图表", "曲线", "K线", "成交"),
     (ZOOM_OUT, ZOOM_IN)),
    (("第一", "第二", "第三", "首先", "其次", "最后", "步骤", "流程", "清单", "列表"),
     (TILT_DOWN, PAN_LR)),
    (("他", "她", "我", "你", "我们", "大家", "人", "团队"),
     (ZOOM_IN, DIAG_TL)),
    (("风景", "城市", "天空", "海", "山", "街", "路", "全景"),
     (PAN_LR, DIAG_TL)),
    (("新闻", "消息", "报道", "截图", "来源"),
     (PAN_RL, TILT_DOWN)),
)
_DEFAULT = (ZOOM_IN, PAN_LR, DIAG_TL, ZOOM_OUT)


def pick_motion(text: str, idx: int = 0) -> str:
    """按画面文字语义挑运镜；同语义内用 idx 轮换，避免相邻两镜完全同款。"""
    t = text or ""
    for keys, kinds in _RULES:
        for k in keys:
            if k in t:
                return kinds[idx % len(kinds)]
    return _DEFAULT[idx % len(_DEFAULT)]


def _ease(expr: str) -> str:
    """ease-out：progress^0.72，起手快、收尾稳（线性在镜头上像机器平移）。"""
    return f"pow({expr},0.72)"


def motion_filter(kind: str, dur: float, W: int, H: int, fps: int = 25,
                  strength: float = 0.10) -> str:
    """返回 ffmpeg 滤镜链（不含输入/输出参数）。dur 为该镜头时长（秒）。

    strength = 位移/缩放幅度（0.10 ≈ 10%，basic 档；pro 档可给 0.14）
    """
    frames = max(30, int(dur * fps))
    n = frames
    # 预放大，给位移留余量，避免边缘露黑
    pre = 1.0 + strength * 2.0
    scale = f"scale={int(W * pre)}:{int(H * pre)}"
    p = _ease(f"on/{n}")                      # 0→1 缓动进度
    inv = _ease(f"(1-on/{n})")                # 1→0（用于拉远/反向横移）

    if kind == ZOOM_IN:
        z = f"1+{strength:.3f}*{p}"
        x, y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif kind == ZOOM_OUT:
        # 从大往小：用 zoompan 的 z 递减
        z = f"{1.0 + strength:.3f}-{strength:.3f}*{p}"
        x, y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif kind == PAN_LR:
        z = f"{1.0 + strength / 2:.3f}"
        x, y = f"(iw-iw/zoom)*{p}", "ih/2-(ih/zoom/2)"
    elif kind == PAN_RL:
        z = f"{1.0 + strength / 2:.3f}"
        x, y = f"(iw-iw/zoom)*{inv}", "ih/2-(ih/zoom/2)"
    elif kind == DIAG_TL:
        z = f"1+{strength / 2:.3f}*{p}"
        x, y = f"(iw-iw/zoom)*{p}", f"(ih-ih/zoom)*{p}"
    elif kind == TILT_DOWN:
        z = f"{1.0 + strength / 2:.3f}"
        x, y = "iw/2-(iw/zoom/2)", f"(ih-ih/zoom)*{p}"
    else:
        z = f"1+{strength:.3f}*{p}"
        x, y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"

    return (f"{scale},zoompan=z='{z}':x='{x}':y='{y}'"
            f":d=1:s={W}x{H}:fps={fps},setsar=1")


def plan_signature(texts, level: str = "basic") -> str:
    """给一批镜头算指纹，写进成片元信息，便于回查「这版用的是哪套运镜」。"""
    h = hashlib.sha1()
    for i, t in enumerate(texts):
        h.update(f"{pick_motion(t, i)}|{t[:20]}".encode("utf-8"))
    h.update(level.encode())
    return h.hexdigest()[:12]


if __name__ == "__main__":
    tests = ["这组数据里最值钱的一行是 27%", "第一，先把问题定义清楚", "他后来才明白这件事",
             "远处的城市和海面一起亮起来", "截图来自官方公告"]
    for i, t in enumerate(tests):
        print(f"  {pick_motion(t, i):10s} ← {t}")
    print(motion_filter(ZOOM_IN, 5.0, 1080, 1920)[:120] + " …")
